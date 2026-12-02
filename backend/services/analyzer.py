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


DIALECT = "snowflake"

# Unsupported statements (CALL, EXECUTE IMMEDIATE) are expected and handled by the
# regex fallback; keep sqlglot's per-statement warnings off the console.
logging.getLogger("sqlglot").setLevel(logging.ERROR)
logger = logging.getLogger(__name__)


class SQLAnalyzer:
    """Analyzes Snowflake DDL using sqlglot AST parsing with regex fallback."""

    # -------------------------------------------------------------------
    # Parsing helpers
    # -------------------------------------------------------------------

    @staticmethod
    def _safe_parse(ddl: str) -> List[exp.Expression]:
        """Parse DDL tolerantly — returns whatever sqlglot can handle."""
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
    _JS_COMMENT = re.compile(
        r"""("(?:[^"\\\n]|\\.)*"|'(?:[^'\\\n]|\\.)*'|`(?:[^`\\]|\\.)*`)|//[^\n]*|/\*.*?\*/""", re.DOTALL)

    @classmethod
    def _strip_comments(cls, sql: str) -> str:
        """Remove SQL comments (-- and /* */), leaving string literals intact.
        Does NOT strip // — that is JS only."""
        return cls._SQL_COMMENT.sub(lambda m: m.group(1) or "", sql)

    @classmethod
    def _strip_js_comments(cls, js: str) -> str:
        """Remove JavaScript comments (// and /* */), leaving string literals intact."""
        return cls._JS_COMMENT.sub(lambda m: m.group(1) or "", js)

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

    # ---- JS: SQL held in variables -------------------------------------
    # Stands in for any value only known at runtime (${...}, a non-literal operand,
    # an unresolvable expression). Identifier characters only, so it fuses with the
    # name it is glued to (DW.AUDIT_ + x -> DW.AUDIT___JSVAR__) and such names can be
    # dropped whole instead of truncated.
    _JS_PH = "__JSVAR__"
    _JS_IDENT = r"[A-Za-z_$][\w$]*"
    _JS_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f", "v": "\v", "0": "\0"}
    _JS_HEX_ESCAPE = re.compile(r"x([0-9A-Fa-f]{2})|u([0-9A-Fa-f]{4})|u\{([0-9A-Fa-f]{1,6})\}")
    _JS_WS = re.compile(r"\s*")
    _JS_MAX_BODY = 2_000_000  # characters; larger bodies are not resolved (flagged dynamic)

    @classmethod
    def _js_read_string(cls, s: str, i: int) -> Tuple[str, int, bool]:
        """Read the JS string literal starting at s[i] (a quote or backtick).
        Returns (value, index after the literal, whether it was closed). Escapes are decoded; in
        template literals each ${...} becomes the placeholder. A '...' or "..."
        string cannot span lines, so an unterminated one stops at the newline."""
        q, out, i, n = s[i], [], i + 1, len(s)
        while i < n:
            c = s[i]
            if c == "\\" and i + 1 < n:
                hx = cls._JS_HEX_ESCAPE.match(s, i + 1)
                if hx:
                    code = int(next(g for g in hx.groups() if g), 16)
                    out.append(chr(code) if code <= 0x10FFFF else "")
                    i = hx.end()
                elif s[i + 1] == "\n":
                    i += 2  # line continuation
                elif s.startswith("\r\n", i + 1):
                    i += 3
                else:
                    out.append(cls._JS_ESCAPES.get(s[i + 1], s[i + 1]))
                    i += 2
            elif c == q:
                return "".join(out), i + 1, True
            elif c == "\n" and q != "`":
                return "".join(out), i, False
            elif q == "`" and s.startswith("${", i):
                depth, i = 1, i + 2
                while i < n and depth:
                    if s[i] in "\"'`":
                        _, i, _ = cls._js_read_string(s, i)
                        continue
                    depth += {"{": 1, "}": -1}.get(s[i], 0)
                    i += 1
                out.append(cls._JS_PH)
            else:
                out.append(c)
                i += 1
        return "".join(out), n, False

    @classmethod
    def _js_mask_strings(cls, s: str) -> str:
        """Same length as s, with string-literal contents blanked, so regexes over
        the result only ever match real code."""
        out, i = list(s), 0
        while i < len(s):
            if s[i] in "\"'`":
                _, end, _ = cls._js_read_string(s, i)
                for k in range(i + 1, max(i + 1, end - 1)):
                    if out[k] != "\n":
                        out[k] = " "
                i = max(end, i + 1)
            else:
                i += 1
        return "".join(out)

    @classmethod
    def _js_operands(cls, s: str, i: int) -> Tuple[List[str], int]:
        """Split the JS expression starting at s[i] on top-level '+'. Stops at a
        top-level ';' or ',', an unmatched closing bracket, or a newline that does
        not continue the expression, or a nested assignment. Returns (raw operands, end index)."""
        operands: List[str] = []
        start, depth, has_code, n = i, 0, False, len(s)
        while i < n:
            c = s[i]
            if c in "\"'`":
                _, i, _ = cls._js_read_string(s, i)
                has_code = True
                continue
            if c in "([{":
                depth += 1
            elif c in ")]}":
                if depth == 0:
                    break
                depth -= 1
            elif depth == 0:
                if c in ";,":
                    break
                if c == "=" and s[i + 1:i + 2] not in ("=", ">") and s[i - 1:i] not in tuple("=!<>+-*/%&|^?"):
                    break  # a = b = ...: the right-hand side belongs to b
                if c == "+" and s[i + 1:i + 2] not in ("+", "=") and s[i - 1:i] != "+":
                    operands.append(s[start:i].strip())
                    start, has_code = i + 1, False
                    i += 1
                    continue
                if c == "\n" and has_code:
                    j = cls._JS_WS.match(s, i).end()
                    if s[j:j + 1] not in ("+", ".", "?", ":"):
                        break
            if not c.isspace():
                has_code = True
            i += 1
        operands.append(s[start:i].strip())
        return operands, i

    @classmethod
    def _js_join(cls, operands: List[str]) -> str:
        """Concatenate operands: string literals give their value, a fully
        parenthesized sub-expression is evaluated, anything else is the placeholder."""
        parts = []
        for op in operands:
            if op and op[0] in "\"'`":
                value, end, closed = cls._js_read_string(op, 0)
                if closed and end == len(op):
                    parts.append(value)
                    continue
            if op.startswith("(") and op.endswith(")"):
                inner, end = cls._js_operands(op, 1)
                if end == len(op) - 1:
                    parts.append(cls._js_join(inner))
                    continue
            parts.append(cls._JS_PH)
        return "".join(parts)

    @classmethod
    def _js_eval_expr(cls, s: str, i: int) -> str:
        return cls._js_join(cls._js_operands(s, i)[0])

    @classmethod
    def _js_variable_sql(cls, body: str) -> List[str]:
        """SQL passed to sqlText as anything other than an inline string literal
        (that case is _extract_js_sql_strings). A variable resolves to every value
        assigned to it (var/let/const, '=', '+=', and 'q = q + ...'); anything that
        cannot be resolved becomes a placeholder. `body` must be free of JS comments."""
        if len(body) > cls._JS_MAX_BODY:
            return [cls._JS_PH] if re.search(r"sqlText", body) else []
        masked = cls._js_mask_strings(body)

        values: Dict[str, List[str]] = {}
        assign = re.compile(rf"(?<![\w$.])(?:(?:var|let|const)\s+)?({cls._JS_IDENT})\s*(\+?=)(?![=>])")
        for m in assign.finditer(masked):
            name, op = m.group(1), m.group(2)
            operands, _ = cls._js_operands(body, m.end())
            if op == "=" and len(operands) > 1 and operands[0] == name:
                op, operands = "+=", operands[1:]  # q = q + "..." is q += "..."
            value = cls._js_join(operands)
            history = values.setdefault(name, [])
            if op == "+=":
                if history:
                    history[-1] += value
                else:
                    history.append(cls._JS_PH + value)
            else:
                history.append(value)

        def resolve(ident: str) -> List[str]:
            return list(values.get(ident) or [cls._JS_PH])

        sqls: List[str] = []
        # sqlText: <value>, also with a quoted key ("sqlText": / 'sqlText':)
        key = re.compile(r"(?<![\w$])(([\"']?)sqlText\2)\s*:\s*")
        for m in key.finditer(body):
            if masked[m.start()] != body[m.start()]:
                continue  # inside a string literal
            quoted = bool(m.group(2))
            if not quoted and body[m.end():m.end() + 1] in ("\"", "'", "`"):
                continue  # inline literal: handled by _extract_js_sql_strings
            ident = re.match(rf"({cls._JS_IDENT})\s*(?=[,}}])", masked[m.end():])
            if ident:
                sqls.extend(resolve(ident.group(1)))
            else:
                sqls.append(cls._js_eval_expr(body, m.end()))
        # ES2015 shorthand: {sqlText} or {sqlText, binds: [...]}
        for _ in re.finditer(r"[{,]\s*sqlText\s*(?=[,}])", masked):
            sqls.extend(resolve("sqlText"))
        return sqls

    @classmethod
    def _js_variable_tables(cls, sql: str) -> Tuple[Set[str], Set[str], bool]:
        """Reads and writes of one resolved statement. Any table whose name touches
        the placeholder is dropped. Returns (reads, writes, used_regex)."""
        sql = cls._strip_comments(sql)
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
            for node in stmt.find_all(exp.Insert, exp.Merge, exp.Update,
                                      exp.Delete, exp.Drop, exp.TruncateTable):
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

        if seen_any or not sql.replace(ph, "").strip(" \t\r\n;"):
            return reads, writes, False  # parsed, or nothing but placeholders
        no_ph = lambda names: {t for t in names if ph not in t}
        return (no_ph(cls._regex_extract_dependencies(sql)),
                no_ph(cls._regex_extract_targets(sql)), True)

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

        write_types = (exp.Insert, exp.Merge, exp.Update, exp.Delete, exp.Drop, exp.TruncateTable)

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
        if result in skip or result.startswith("$"):
            return None
        return result

    # -------------------------------------------------------------------
    # CALL extraction (procedures only)
    # -------------------------------------------------------------------

    @classmethod
    def extract_calls(cls, ddl: str, known_names: List[str]) -> List[str]:
        """Extract CALL references, resolved against the known inventory.
        Uses exact match only — no substring matching."""
        raw: Set[str] = set()
        body = cls._extract_body_sql(ddl)
        if cls.detect_language(ddl) == "javascript":
            body = cls._strip_js_comments(body)  # a commented-out CALL is not a call
        body = cls._strip_comments(body)
        for stmt in cls._safe_parse(body):
            if stmt is None:
                continue
            for cmd in stmt.find_all(exp.Command):
                if cmd.this and cmd.this.upper() == "CALL":
                    if cmd.expression:
                        raw.add(cmd.expression.name.upper() if hasattr(cmd.expression, 'name') else str(cmd.expression).split('(')[0].strip().upper())
        # Regex fallback on comment-stripped body
        for m in re.finditer(r'\bCALL\s+([A-Za-z0-9_."]+)', body, re.IGNORECASE):
            name = m.group(1).split(".")[-1].strip('"').upper()
            raw.add(name)

        known_upper = {n.upper(): n for n in known_names}
        resolved = []
        for name in raw:
            if name in known_upper:
                resolved.append(known_upper[name])
        return sorted(set(resolved))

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
        (r'(?<![a-zA-Z0-9])DEV(?![a-zA-Z0-9])', "DEV schema reference"),
        (r'(?<![a-zA-Z0-9])BAK(?![a-zA-Z0-9])', "BAK schema reference"),
        (r'(?<![a-zA-Z0-9])JUNK(?![a-zA-Z0-9])', "JUNK schema reference"),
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
    ) -> Tuple[str, str]:
        """Classify a stored procedure into one of 7 categories."""
        body = cls._strip_comments(cls._extract_body_sql(ddl))
        sql_ops = cls._count_sql_ops(body)

        has_control = bool(re.search(
            r'\bCONTROL\b|\bETL_(?!(?:CREATED|UPDATED|LOADED|INSERTED|MODIFIED)_(?:AT|TS|DATE)\b)|\bBATCH_ID|\bJOB_ID',
            body, re.IGNORECASE))
        has_scheduler_kw = bool(re.search(r'REFRESH|BATCH|DAILY|SYNC|LOAD_ALL|SCHEDULER', name, re.IGNORECASE))

        is_root = call_count > 0 and called_by_count == 0
        is_utility = called_by_count >= 2 and call_count == 0

        if has_control and (has_scheduler_kw or is_root):
            return "ETL Control", "Manages job state, batch IDs, or scheduling"
        if is_root and has_scheduler_kw:
            return "Scheduler", f"Entry point (calls {call_count}, not called by others)"
        if is_utility:
            return "Utility", f"Helper (called by {called_by_count} others)"
        if call_count > 0 and sql_ops == 0:
            return "Orchestrator", f"Calls {call_count} procedures with no direct SQL"
        if call_count == 0 and sql_ops > 0:
            return "Transformation", f"Pure SQL ({sql_ops} operations, dbt candidate)"
        if call_count > 0 and sql_ops > 0:
            ratio = sql_ops / (call_count + sql_ops)
            if ratio > 0.7:
                return "Hybrid", f"Mostly transformation ({sql_ops} SQL) but calls {call_count}"
            return "Hybrid", f"Mostly orchestration ({call_count} calls) with {sql_ops} SQL"
        return "Unknown", "Could not determine category"

    @classmethod
    def classify_view(cls, name: str, ddl: str, dep_count: int) -> Tuple[str, str]:
        """Classify a view based on its query structure."""
        is_mat = bool(re.search(r'\bMATERIALIZED\b', ddl, re.IGNORECASE))

        if is_mat:
            return "Materialized", "Materialized view"

        stmts = cls._safe_parse(ddl)
        create = next((s for s in stmts if s and isinstance(s, exp.Create)), None)
        if not create or not create.expression:
            return "Unknown", "Could not parse view definition"

        query = create.expression
        has_join = bool(query.find(exp.Join))
        has_agg = bool(query.find(exp.AggFunc))
        has_subquery = bool(query.find(exp.Subquery))
        has_cte = bool(query.find(exp.CTE))

        if has_subquery or has_cte:
            return "Nested View", f"Contains subqueries or CTEs ({dep_count} dependencies)"
        if has_join and has_agg:
            return "Aggregation View", f"Joins + aggregations ({dep_count} dependencies)"
        if has_join:
            return "Join View", f"Multi-table join ({dep_count} dependencies)"
        if has_agg:
            return "Aggregation View", f"Aggregation over {dep_count} source(s)"
        return "Simple View", f"Direct select ({dep_count} dependencies)"

    @classmethod
    def classify_table(cls, name: str, ddl: str) -> Tuple[str, str]:
        """Classify a table as a dependency node — always 'Table'."""
        return "Table", "Data table (dependency node)"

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
                for node in stmt.find_all(exp.Insert, exp.Merge, exp.Update,
                                          exp.Delete, exp.Drop, exp.TruncateTable):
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

            # SQL passed to sqlText through a variable or expression. Results are
            # merged only if resolution succeeds; on any failure the procedure keeps
            # its inline-literal analysis and is flagged dynamic, as before.
            try:
                v_reads_all: Set[str] = set()
                v_writes_all: Set[str] = set()
                v_regex = v_dynamic = False
                for var_sql in cls._js_variable_sql(cls._strip_js_comments(body_raw)):
                    v_reads, v_writes, used_regex = cls._js_variable_tables(var_sql)
                    v_reads_all |= v_reads
                    v_writes_all |= v_writes
                    v_regex = v_regex or used_regex
                    v_dynamic = v_dynamic or cls._JS_PH in cls._strip_comments(var_sql)
            except Exception:  # never let one odd procedure break an import
                logger.warning("JS variable resolution failed for %s", name, exc_info=True)
                if re.search(r'sqlText\s*:\s*[a-zA-Z_]', body_clean):
                    has_dynamic_sql = True
            else:
                read_tables |= v_reads_all
                write_tables |= v_writes_all
                if v_regex:
                    parse_method = "regex"
                has_dynamic_sql = has_dynamic_sql or v_dynamic

            target_tables = sorted(write_tables)
            dependencies = sorted(read_tables - write_tables)
        else:
            target_tables = cls.extract_write_tables(ddl)
            dependencies = cls.extract_read_tables(ddl)
            body = cls._strip_comments(cls._extract_body_sql(ddl))
            stmts = cls._safe_parse(body)
            parse_method = "ast" if any(s is not None for s in stmts) else "regex"

        calls = cls.extract_calls(ddl, all_names)
        category, reason = cls.classify_procedure(name, ddl, len(calls), called_by_count)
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
            r'INSERT\s+INTO\s+([a-zA-Z0-9_."]+)',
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
        for op in [r"\bINSERT\s+INTO\b", r"\bUPDATE\s+(?!SET\b)\w", r"\bDELETE\s+FROM\b",
                    r"\bTRUNCATE\b", r"\bCREATE\s+(?:OR\s+REPLACE\s+)?TABLE\b"]:
            count += len(re.findall(op, body_no_merge, re.IGNORECASE))
        return count
