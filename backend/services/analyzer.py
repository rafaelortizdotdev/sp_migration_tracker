"""
SQL Object Analyzer — classifies and extracts metadata from Snowflake DDL
using sqlglot for AST-based parsing (procedures, views, tables).
"""
import hashlib
import logging
import re
from typing import Dict, List, Optional, Set, Tuple

import sqlglot
from sqlglot import exp

from backend.services import js_sql


DIALECT = "snowflake"

# Unsupported statements (CALL, EXECUTE IMMEDIATE) are expected and handled by the
# regex fallback; keep sqlglot's per-statement warnings off the console.
logging.getLogger("sqlglot").setLevel(logging.ERROR)
logger = logging.getLogger(__name__)



def _n(count: int, singular: str, plural: str = "") -> str:
    """'1 operación', '3 operaciones' (Spanish agreement for explanation texts)."""
    return f"{count} {singular if count == 1 else (plural or singular + 's')}"


class SQLAnalyzer:
    """Analyzes Snowflake DDL using sqlglot AST parsing with regex fallback."""

    # -------------------------------------------------------------------
    # Parsing helpers
    # -------------------------------------------------------------------

    # Statements that write the first table they name (COPY INTO <table> loads it)
    _WRITE_TYPES = (exp.Insert, exp.Merge, exp.Update, exp.Delete, exp.Drop, exp.TruncateTable, exp.Copy)

    # BEGIN that opens a block (not BEGIN TRANSACTION / BEGIN WORK / BEGIN;)
    _BLOCK_BEGIN = re.compile(r"\bBEGIN\b(?!\s*;|\s+(?:TRANSACTION|WORK|NAME)\b)", re.IGNORECASE)
    # Snowflake Scripting variable targets: SELECT a, b INTO :x, :y FROM ...
    _INTO_VARIABLES = re.compile(r"\bINTO\s+:\w+(?:\s*,\s*:\w+)*", re.IGNORECASE)

    @staticmethod
    def _safe_parse(ddl: str) -> List[exp.Expression]:
        """Parse DDL tolerantly — returns whatever sqlglot can handle.
        A Snowflake Scripting block's BEGIN is ended on its own, otherwise sqlglot reads
        'BEGIN <first statement>' as a transaction and the first statement is lost."""
        ddl = SQLAnalyzer._BLOCK_BEGIN.sub("BEGIN;", ddl)
        ddl = SQLAnalyzer._INTO_VARIABLES.sub(" ", ddl)  # SELECT ... INTO :var assigns, writes no table
        try:
            return sqlglot.parse(ddl, dialect=DIALECT, error_level=sqlglot.ErrorLevel.IGNORE)
        except Exception:
            return []

    @classmethod
    def detect_language(cls, ddl: str) -> str:
        """Detect procedure language: 'sql', 'javascript', or 'snowflake_scripting'."""
        if re.search(r'\bLANGUAGE\s+JAVASCRIPT\b', ddl, re.IGNORECASE):
            return "javascript"
        body = cls._extract_body_sql(ddl)
        scripting_keywords = (
            r'\bEXECUTE\s+IMMEDIATE\b',
            r'\bRESULTSET\b',
            r'\bLET\s+\w+',
        )
        has_declare = bool(re.search(r'\bDECLARE\b', body, re.IGNORECASE))
        has_begin = bool(re.search(r'\bBEGIN\b', body, re.IGNORECASE))
        has_scripting_kw = any(re.search(p, body, re.IGNORECASE) for p in scripting_keywords)
        if (has_declare and has_begin) or has_scripting_kw:
            return "snowflake_scripting"
        return "sql"

    @staticmethod
    def _extract_body_sql(ddl: str) -> str:
        """Extract the procedure body from AS $$ ... $$ or AS '...' blocks."""
        match = re.search(r"AS\s*\$\$(.+?)\$\$", ddl, re.DOTALL | re.IGNORECASE)
        if match:
            return match.group(1).strip()
        match = re.search(r"AS\s*'((?:[^']|'')*)'", ddl, re.DOTALL | re.IGNORECASE)
        if match:
            return match.group(1).replace("''", "'").strip()
        return ddl

    # A string literal is matched first and kept, so comment markers inside quotes
    # ('a--b', "http://x") survive while real comments are removed.
    _SQL_COMMENT = re.compile(r"('(?:[^']|'')*')|--[^\n]*|/\*.*?\*/", re.DOTALL)
    _SQL_STRING = re.compile(r"'(?:[^']|'')*'")

    @classmethod
    def _strip_comments(cls, sql: str) -> str:
        """Remove SQL comments (-- and /* */), leaving string literals intact.
        Does NOT strip // — that is JS only."""
        return cls._SQL_COMMENT.sub(lambda m: m.group(1) or "", sql)

    @classmethod
    def _strip_js_comments(cls, js: str) -> str:
        """Remove JavaScript comments (// and /* */), leaving string and regex
        literals intact."""
        return js_sql.strip_comments(js)

    @staticmethod
    def _extract_js_sql_strings(body: str) -> List[str]:
        """Extract SQL from JavaScript procedure bodies (sqlText: values)."""
        sqls: List[str] = []
        for m in re.finditer(r'sqlText\s*:\s*"((?:[^"\\]|\\.)*)"', body, re.DOTALL):
            sqls.append(m.group(1))
        for m in re.finditer(r"sqlText\s*:\s*'((?:[^'\\]|\\.)*)'", body, re.DOTALL):
            sqls.append(m.group(1))
        for m in re.finditer(r'sqlText\s*:\s*`((?:[^`\\]|\\.)*)`', body, re.DOTALL):
            sqls.append(m.group(1))
        return sqls

    # ---- JS: SQL passed to sqlText (resolution lives in js_sql) --------
    _JS_PH = js_sql.PH
    _JS_DYN = js_sql.DYN

    @classmethod
    def _js_variable_sql(cls, body: str) -> List[str]:
        """Every statement the JS body may pass to sqlText (see js_sql.resolve)."""
        return js_sql.resolve(body)

    @classmethod
    def _js_variable_tables(cls, sql: str) -> Tuple[Set[str], Set[str], bool]:
        """Reads and writes of one resolved statement. Any table whose name touches
        the placeholder is dropped. Returns (reads, writes, used_regex)."""
        sql = cls._strip_comments(sql.replace(cls._JS_DYN, ""))
        ph = cls._JS_PH

        def keep(table: exp.Table) -> Optional[str]:
            if ph in table.sql().upper():
                return None
            return cls._normalize_table(table)

        stmts = [s for s in cls._safe_parse(sql) if s is not None]
        cte_names = cls._collect_cte_names(stmts)
        reads: Set[str] = set()
        writes: Set[str] = set()
        seen_any = False
        for stmt in stmts:
            for table in stmt.find_all(exp.Table):
                seen_any = True
                n = keep(table)
                if n and n.split(".")[-1] not in cte_names:
                    reads.add(n)
            for node in stmt.find_all(*cls._WRITE_TYPES):
                tgt = node.find(exp.Table)
                n = keep(tgt) if tgt else None
                if n:
                    writes.add(n)
            for cmd in stmt.find_all(exp.Command):
                if cmd.this and cmd.this.upper() == "TRUNCATE":
                    tgt = cmd.find(exp.Table)
                    n = keep(tgt) if tgt else None
                    if n:
                        writes.add(n)
            for create in stmt.find_all(exp.Create):
                if str(create.args.get("kind") or "").upper() == "TABLE":
                    tgt = create.find(exp.Table)
                    n = keep(tgt) if tgt else None
                    if n:
                        writes.add(n)

        if seen_any or not sql.replace(ph, "").strip(" \t\r\n;"):
            return reads, writes, False  # parsed, or nothing but placeholders
        no_ph = lambda names: {t for t in names if ph not in t}
        reads, writes = (no_ph(cls._regex_extract_dependencies(sql)),
                         no_ph(cls._regex_extract_targets(sql)))
        return reads, writes, bool(reads or writes)

    @staticmethod
    def _collect_cte_names(stmts: List[exp.Expression]) -> Set[str]:
        """Collect all CTE alias names so they can be excluded from table lists."""
        names: Set[str] = set()
        for stmt in stmts:
            if stmt is None:
                continue
            for cte in stmt.find_all(exp.CTE):
                if cte.alias:
                    names.add(cte.alias.upper())
        return names

    # -------------------------------------------------------------------
    # Table / view reference extraction (AST-based)
    # -------------------------------------------------------------------

    @classmethod
    def extract_read_tables(cls, ddl: str) -> List[str]:
        """Extract tables/views read (FROM/JOIN), excluding write targets and CTEs."""
        body = cls._strip_comments(cls._extract_body_sql(ddl))
        stmts = cls._safe_parse(body)

        all_tables: Set[str] = set()
        cte_names = cls._collect_cte_names(stmts)

        for stmt in stmts:
            if stmt is None:
                continue
            for table in stmt.find_all(exp.Table):
                name = cls._normalize_table(table)
                if name and name.split(".")[-1] not in cte_names:
                    all_tables.add(name)

        if not all_tables:
            all_tables = cls._regex_extract_dependencies(cls._strip_comments(ddl))

        write_targets = set(cls.extract_write_tables(ddl))
        read_only = all_tables - write_targets
        return sorted(read_only)

    @classmethod
    def extract_write_tables(cls, ddl: str) -> List[str]:
        """Extract tables written to (INSERT, UPDATE, DELETE, MERGE, TRUNCATE).
        Traverses the full AST tree so nested statements inside BEGIN/IF are found."""
        tables: Set[str] = set()
        body = cls._strip_comments(cls._extract_body_sql(ddl))
        stmts = cls._safe_parse(body)

        write_types = cls._WRITE_TYPES

        for stmt in stmts:
            if stmt is None:
                continue
            for node in stmt.find_all(*write_types):
                tgt = node.find(exp.Table)
                if tgt:
                    name = cls._normalize_table(tgt)
                    if name:
                        tables.add(name)
            for create in stmt.find_all(exp.Create):
                if str(create.args.get("kind") or "").upper() == "TABLE":
                    tgt = create.this.find(exp.Table) if isinstance(create.this, exp.Expression) else None
                    name = cls._normalize_table(tgt) if tgt else None
                    if name:
                        tables.add(name)
            for cmd in stmt.find_all(exp.Command):
                if cmd.this and cmd.this.upper() == "TRUNCATE":
                    tgt = cmd.find(exp.Table)
                    if tgt:
                        name = cls._normalize_table(tgt)
                        if name:
                            tables.add(name)

        if not tables:
            tables = cls._regex_extract_targets(cls._strip_comments(ddl))
        return sorted(tables)

    @staticmethod
    def _normalize_table(table: exp.Table) -> Optional[str]:
        """Return SCHEMA.TABLE or just TABLE, uppercased."""
        parts = []
        if table.args.get("db"):
            parts.append(table.args["db"].name.upper())
        parts.append(table.name.upper())
        result = ".".join(parts)
        skip = {"DUAL", "VALUES", "RESULT_SCAN", "TABLE", "INFORMATION_SCHEMA", "SET", ""}
        if result in skip or result.startswith(("$", "@")):
            return None
        if not all(parts):
            return None  # e.g. DW.INNER: the keyword is lost and only "DW." remains
        return result

    # -------------------------------------------------------------------
    # CALL extraction (procedures only)
    # -------------------------------------------------------------------

    _MAX_CALL_PARSE = 200_000  # characters; beyond this, CALLs come from the regex pass only
    _CALL_WORD = re.compile(r"\bCALL\b", re.IGNORECASE)  # not CALLER (EXECUTE AS CALLER)

    @classmethod
    def _mask_non_call_strings(cls, sql: str) -> str:
        """Blank SQL string literals unless the string is itself a CALL statement."""
        return cls._SQL_STRING.sub(
            lambda s: s.group(0) if re.match(r"'\s*CALL\b", s.group(0), re.IGNORECASE)
            else "'" + " " * (len(s.group(0)) - 2) + "'", sql)

    @classmethod
    def is_call_line(cls, line: str) -> bool:
        """Whether one source line performs a CALL: in code, or in a string that is a
        CALL statement (EXECUTE IMMEDIATE 'CALL ...'); not in a message or comment."""
        code = cls._strip_comments(line)
        return bool(cls._CALL_WORD.search(cls._mask_non_call_strings(code)))

    @classmethod
    def extract_calls(cls, ddl: str, known_names, from_schema: str = "") -> List[str]:
        """Extract CALL references, resolved against the known inventory: a list of
        procedure names or a NameResolver (schema-aware). Exact matches only."""
        raw: Set[str] = set()
        body = cls._extract_body_sql(ddl)
        is_js = cls.detect_language(ddl) == "javascript"
        if is_js:
            body = cls._strip_js_comments(body)  # a commented-out CALL is not a call
        body = cls._strip_comments(body)
        if not is_js:
            # A CALL inside a SQL string counts only when the string is itself a
            # CALL statement (EXECUTE IMMEDIATE 'CALL ...'); one mentioned in the
            # middle of a message ('step 3: CALL X failed') is text.
            body = cls._mask_non_call_strings(body)
        parsed = cls._safe_parse(body) if len(body) <= cls._MAX_CALL_PARSE else []
        for stmt in parsed:
            if stmt is None:
                continue
            for cmd in stmt.find_all(exp.Command):
                if cmd.this and cmd.this.upper() == "CALL":
                    if cmd.expression:
                        raw.add(cmd.expression.name.upper() if hasattr(cmd.expression, 'name') else str(cmd.expression).split('(')[0].strip().upper())
        # Regex fallback on comment-stripped body
        for m in re.finditer(r'\bCALL\s+([A-Za-z0-9_."]+)', body, re.IGNORECASE):
            raw.add(m.group(1))  # qualified as written: the schema picks the procedure

        from backend.services.names import NameResolver
        resolver = known_names if isinstance(known_names, NameResolver) else NameResolver.from_names(known_names)
        resolved = {resolver.resolve(r, from_schema) for r in raw}
        return sorted(n for n in resolved if n)

    # -------------------------------------------------------------------
    # View-specific: extract source query dependencies
    # -------------------------------------------------------------------

    @classmethod
    def extract_view_sources(cls, ddl: str) -> List[str]:
        """For CREATE VIEW, extract all tables/views the view selects from."""
        tables: Set[str] = set()
        stmts = cls._safe_parse(ddl)
        cte_names = cls._collect_cte_names(stmts)

        for stmt in stmts:
            if stmt is None:
                continue
            if isinstance(stmt, exp.Create):
                query = stmt.expression
                if query:
                    for table in query.find_all(exp.Table):
                        name = cls._normalize_table(table)
                        if name and name.split(".")[-1] not in cte_names:
                            tables.add(name)
        if not tables:
            tables = cls._regex_extract_dependencies(ddl)
        return sorted(tables)

    # -------------------------------------------------------------------
    # Classification
    # -------------------------------------------------------------------

    CATEGORIES = [
        "Scheduler", "Orchestrator", "Transformation", "Hybrid",
        "Utility", "ETL Control", "Unknown",
    ]

    VIEW_CATEGORIES = [
        "Simple View", "Aggregation View", "Join View", "Nested View",
        "Materialized", "Unknown",
    ]

    LEGACY_PATTERNS = [
        (r'(?<![a-zA-Z0-9])DEV(?![a-zA-Z0-9])', "referencia a esquema DEV"),
        (r'(?<![a-zA-Z0-9])BAK(?![a-zA-Z0-9])', "referencia a esquema BAK"),
        (r'(?<![a-zA-Z0-9])JUNK(?![a-zA-Z0-9])', "referencia a esquema JUNK"),
    ]

    @classmethod
    def check_legacy(cls, name: str, schema_name: str) -> Tuple[bool, str]:
        """Check if an object is legacy based on its name and schema."""
        text = f"{name} {schema_name or ''}"
        reasons = []
        for pattern, label in cls.LEGACY_PATTERNS:
            if re.search(pattern, text, re.IGNORECASE):
                reasons.append(label)
        if reasons:
            return True, "; ".join(reasons)
        return False, ""

    @classmethod
    def classify_procedure(
        cls,
        name: str,
        ddl: str,
        call_count: int,
        called_by_count: int,
        moves_data: bool = False,
    ) -> Tuple[str, str]:
        """Classify a stored procedure into one of 7 categories.

        ``moves_data``: the procedure reads tables and writes tables (a loader).
        Such a procedure is never a Utility, however many callers it has; a
        helper only logs, checks or computes (writes without reading, or reads
        without writing)."""
        body = cls._strip_comments(cls._extract_body_sql(ddl))
        sql_ops = cls._count_sql_ops(body)

        has_control = bool(re.search(
            r'\bCONTROL\b|\bETL_(?!(?:CREATED|UPDATED|LOADED|INSERTED|MODIFIED)_(?:AT|TS|DATE)\b)|\bBATCH_ID|\bJOB_ID',
            body, re.IGNORECASE))
        has_scheduler_kw = bool(re.search(r'REFRESH|BATCH|DAILY|SYNC|LOAD_ALL|SCHEDULER', name, re.IGNORECASE))

        is_root = call_count > 0 and called_by_count == 0
        is_utility = called_by_count >= 2 and call_count == 0 and not moves_data

        if has_control and (has_scheduler_kw or is_root):
            return "ETL Control", "Gestiona el estado de los procesos, identificadores de lote o la planificación"
        if is_root and has_scheduler_kw:
            return "Scheduler", f"Punto de entrada (llama a {_n(call_count, 'procedimiento')}, nadie lo llama)"
        if is_utility:
            return "Utility", f"Auxiliar (lo llaman {_n(called_by_count, 'procedimiento')})"
        if call_count > 0 and sql_ops == 0:
            return "Orchestrator", f"Llama a {_n(call_count, 'procedimiento')} sin SQL propio"
        if call_count == 0 and sql_ops > 0:
            return "Transformation", f"Solo SQL ({_n(sql_ops, 'operación', 'operaciones')}, candidato a dbt)"
        if call_count > 0 and sql_ops > 0:
            ratio = sql_ops / (call_count + sql_ops)
            if ratio > 0.7:
                return "Hybrid", f"Principalmente transformación ({_n(sql_ops, 'operación', 'operaciones')} SQL), pero llama a {_n(call_count, 'procedimiento')}"
            return "Hybrid", f"Principalmente orquestación ({_n(call_count, 'llamada')}) con {_n(sql_ops, 'operación', 'operaciones')} SQL"
        return "Unknown", "No se pudo determinar la categoría"

    @classmethod
    def classify_view(cls, name: str, ddl: str, dep_count: int) -> Tuple[str, str]:
        """Classify a view based on its query structure."""
        is_mat = bool(re.search(r'\bMATERIALIZED\b', ddl, re.IGNORECASE))

        if is_mat:
            return "Materialized", "Vista materializada"

        stmts = cls._safe_parse(ddl)
        create = next((s for s in stmts if s and isinstance(s, exp.Create)), None)
        if not create or not create.expression:
            return "Unknown", "No se pudo analizar la definición de la vista"

        query = create.expression
        has_join = bool(query.find(exp.Join))
        has_agg = bool(query.find(exp.AggFunc))
        has_subquery = bool(query.find(exp.Subquery))
        has_cte = bool(query.find(exp.CTE))

        if has_subquery or has_cte:
            return "Nested View", f"Contiene subconsultas o CTE ({_n(dep_count, 'dependencia')})"
        if has_join and has_agg:
            return "Aggregation View", f"Combinaciones y agregaciones ({_n(dep_count, 'dependencia')})"
        if has_join:
            return "Join View", f"Combinación de varias tablas ({_n(dep_count, 'dependencia')})"
        if has_agg:
            return "Aggregation View", f"Agregación sobre {_n(dep_count, 'fuente')}"
        return "Simple View", f"Selección directa ({_n(dep_count, 'dependencia')})"

    @classmethod
    def classify_table(cls, name: str, ddl: str) -> Tuple[str, str]:
        """Classify a table as a dependency node — always 'Table'."""
        return "Table", "Tabla de datos (nodo de dependencia)"

    # -------------------------------------------------------------------
    # Full analysis entry points
    # -------------------------------------------------------------------

    @classmethod
    def analyze_procedure(
        cls,
        name: str,
        ddl: str,
        all_names: List[str],
        called_by_count: int = 0,
        schema_name: str = "",
    ) -> Dict:
        language = cls.detect_language(ddl)
        has_dynamic_sql = bool(re.search(r'\bEXECUTE\s+IMMEDIATE\b', ddl, re.IGNORECASE))

        if language == "javascript":
            body_raw = cls._extract_body_sql(ddl)
            try:
                statements = cls._js_variable_sql(body_raw)
            except Exception:  # never let one odd procedure break an import
                logger.warning("JS variable resolution failed for %s", name, exc_info=True)
                statements = None

            if statements is not None:
                read_tables: Set[str] = set()
                write_tables: Set[str] = set()
                parse_method = "js_tokenizer"
                for stmt_sql in statements:
                    reads, writes, used_regex = cls._js_variable_tables(stmt_sql)
                    read_tables |= reads
                    write_tables |= writes
                    if used_regex:
                        parse_method = "regex"
                    cleaned = cls._strip_comments(stmt_sql)
                    if cls._JS_PH in cleaned or cls._JS_DYN in cleaned:
                        has_dynamic_sql = True
            else:
                # Fallback: inline sqlText literals only (the pre-resolver analysis)
                body_clean = cls._strip_js_comments(body_raw)
                body_clean = re.sub(r'--[^\n]*', '', body_clean)
                sql_strings = cls._extract_js_sql_strings(body_clean)
                effective_sql = ";\n".join(sql_strings)

                stmts = cls._safe_parse(effective_sql)
                cte_names = cls._collect_cte_names(stmts)
                read_tables: Set[str] = set()
                write_tables: Set[str] = set()

                for stmt in stmts:
                    if stmt is None:
                        continue
                    for table in stmt.find_all(exp.Table):
                        n = cls._normalize_table(table)
                        if n and n.split(".")[-1] not in cte_names:
                            read_tables.add(n)
                    for node in stmt.find_all(*cls._WRITE_TYPES):
                        tgt = node.find(exp.Table)
                        if tgt:
                            n = cls._normalize_table(tgt)
                            if n:
                                write_tables.add(n)
                    for cmd in stmt.find_all(exp.Command):
                        if cmd.this and cmd.this.upper() == "TRUNCATE":
                            tgt = cmd.find(exp.Table)
                            if tgt:
                                n = cls._normalize_table(tgt)
                                if n:
                                    write_tables.add(n)

                parse_method = "js_tokenizer"
                if not read_tables and not write_tables and effective_sql.strip():
                    write_tables = cls._regex_extract_targets(effective_sql)
                    read_tables = cls._regex_extract_dependencies(effective_sql)
                    parse_method = "regex"
                if re.search(r'sqlText\s*:\s*[a-zA-Z_]', body_clean):
                    has_dynamic_sql = True

            target_tables = sorted(write_tables)
            dependencies = sorted(read_tables - write_tables)
        else:
            target_tables = cls.extract_write_tables(ddl)
            dependencies = cls.extract_read_tables(ddl)
            body = cls._strip_comments(cls._extract_body_sql(ddl))
            stmts = cls._safe_parse(body)
            parse_method = "ast" if any(s is not None for s in stmts) else "regex"

        calls = cls.extract_calls(ddl, all_names, schema_name)
        category, reason = cls.classify_procedure(
            name, ddl, len(calls), called_by_count,
            moves_data=bool(target_tables and dependencies))
        is_legacy, legacy_reason = cls.check_legacy(name, schema_name)

        return {
            "name": name,
            "object_type": "procedure",
            "schema_name": schema_name,
            "ddl": ddl,
            "category": category,
            "reason": reason,
            "loc": cls._count_loc(ddl),
            "calls": calls,
            "called_by": called_by_count,
            "target_tables": target_tables,
            "dependencies": dependencies,
            "source_hash": cls._hash(ddl),
            "language": language,
            "has_dynamic_sql": has_dynamic_sql,
            "parse_method": parse_method,
            "is_legacy": is_legacy,
            "legacy_reason": legacy_reason,
            "references_legacy": False,
        }

    @classmethod
    def analyze_view(
        cls,
        name: str,
        ddl: str,
        schema_name: str = "",
    ) -> Dict:
        deps = cls.extract_view_sources(ddl)
        category, reason = cls.classify_view(name, ddl, len(deps))
        is_legacy, legacy_reason = cls.check_legacy(name, schema_name)
        return {
            "name": name,
            "object_type": "view",
            "schema_name": schema_name,
            "ddl": ddl,
            "category": category,
            "reason": reason,
            "loc": cls._count_loc(ddl),
            "calls": [],
            "called_by": 0,
            "target_tables": [],
            "dependencies": deps,
            "source_hash": cls._hash(ddl),
            "language": "sql",
            "has_dynamic_sql": False,
            "parse_method": "ast",
            "is_legacy": is_legacy,
            "legacy_reason": legacy_reason,
            "references_legacy": False,
        }

    @classmethod
    def analyze_table(
        cls,
        name: str,
        ddl: str = "",
        schema_name: str = "",
    ) -> Dict:
        category, reason = cls.classify_table(name, ddl)
        is_legacy, legacy_reason = cls.check_legacy(name, schema_name)
        return {
            "name": name,
            "object_type": "table",
            "schema_name": schema_name,
            "ddl": ddl,
            "category": category,
            "reason": reason,
            "loc": cls._count_loc(ddl) if ddl else 0,
            "calls": [],
            "called_by": 0,
            "target_tables": [],
            "dependencies": [],
            "source_hash": cls._hash(ddl) if ddl else "",
            "language": None,
            "has_dynamic_sql": False,
            "parse_method": None,
            "is_legacy": is_legacy,
            "legacy_reason": legacy_reason,
            "references_legacy": False,
        }

    # -------------------------------------------------------------------
    # Regex fallbacks (when AST parsing fails)
    # -------------------------------------------------------------------

    @staticmethod
    def _regex_extract_targets(ddl: str) -> Set[str]:
        patterns = [
            r'INSERT\s+(?:OVERWRITE\s+)?INTO\s+([a-zA-Z0-9_."]+)',
            r'COPY\s+INTO\s+([a-zA-Z0-9_."]+)',
            r'MERGE\s+INTO\s+([a-zA-Z0-9_."]+)',
            r'UPDATE\s+([a-zA-Z0-9_."]+)\s+SET\b',
            r'DELETE\s+FROM\s+([a-zA-Z0-9_."]+)',
            r'TRUNCATE\s+(?:TABLE\s+)?([a-zA-Z0-9_."]+)',
        ]
        targets: Set[str] = set()
        for p in patterns:
            for m in re.findall(p, ddl, re.IGNORECASE):
                clean = m.strip().strip('"').upper()
                parts = clean.split(".")
                if not clean.startswith("$") and "(" not in clean and all(parts):
                    targets.add(".".join(parts[-2:]) if len(parts) >= 2 else parts[-1])
        return targets

    @staticmethod
    def _regex_extract_dependencies(ddl: str) -> Set[str]:
        skip = {"SELECT", "WHERE", "GROUP", "ORDER", "HAVING", "LIMIT",
                "TABLE", "VALUES", "SET", "LATERAL", ""}
        tables = re.findall(r'(?:FROM|JOIN)\s+([a-zA-Z0-9_."]+)', ddl, re.IGNORECASE)
        names = {t.strip().strip('"').upper() for t in tables}
        return {t for t in names if t not in skip and all(t.split("."))}

    # -------------------------------------------------------------------
    # Utility
    # -------------------------------------------------------------------

    @staticmethod
    def _count_loc(ddl: str) -> int:
        return len([line for line in ddl.split("\n") if line.strip()])

    @staticmethod
    def _hash(ddl: str) -> str:
        return hashlib.sha256(ddl.encode("utf-8")).hexdigest()

    @staticmethod
    def _count_sql_ops(body: str) -> int:
        """Count SQL write operations.  MERGE blocks are removed before counting
        INSERT/UPDATE/DELETE so the clauses inside MERGE are not double-counted."""
        count = len(re.findall(r'\bMERGE\s+INTO\b', body, re.IGNORECASE))
        body_no_merge = re.sub(r'\bMERGE\s+INTO\b.*?;', '', body, flags=re.IGNORECASE | re.DOTALL)
        for op in [r"\bINSERT\s+(?:OVERWRITE\s+)?INTO\b", r"\bCOPY\s+INTO\s+(?!@)",
                   r"\bUPDATE\s+(?!SET\b)\w", r"\bDELETE\s+FROM\b",
                    r"\bTRUNCATE\b", r"\bCREATE\s+(?:OR\s+REPLACE\s+)?TABLE\b"]:
            count += len(re.findall(op, body_no_merge, re.IGNORECASE))
        return count
