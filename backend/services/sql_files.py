"""
Reading Snowflake SQL scripts: a folder of .sql files, one file per object, or a
whole database script (for example the output of GET_DDL('DATABASE', ...)).

Each file is split into statements; CREATE PROCEDURE / VIEW / TABLE statements
become inventory records. The schema of an object comes from its qualified name
(DB.SCHEMA.NAME or SCHEMA.NAME) or, when the name is unqualified, from the
session context the script sets with USE DATABASE / USE SCHEMA / CREATE SCHEMA,
as Snowflake does. Context does not carry over from one file to the next.

Other statements are counted, not imported: CREATE FUNCTION, SEQUENCE, STAGE,
... ("tipos no incluidos") and INSERT, GRANT, ALTER, ... ("otras sentencias").
"""
import os
import re
from collections import Counter
from typing import Iterable, List, Optional, Tuple

IDENT = r'(?:"(?:[^"]|"")+"|[A-Za-z_][A-Za-z0-9_$]*)'
QNAME = rf'{IDENT}(?:\s*\.\s*{IDENT}){{0,2}}'
MODIFIERS = (r"(?:(?:SECURE|TRANSIENT|TEMPORARY|TEMP|LOCAL|GLOBAL|VOLATILE|MATERIALIZED|RECURSIVE|"
             r"DYNAMIC|EXTERNAL|ICEBERG|HYBRID|EVENT|FORCE)\s+)*")
CREATE_RE = re.compile(
    rf"^CREATE\s+(?:OR\s+(?:REPLACE|ALTER)\s+)?{MODIFIERS}(?P<kind>[A-Z]+)(?:\s+(?P<kind2>[A-Z]+))?",
    re.IGNORECASE)
OBJECT_RE = re.compile(
    rf"^CREATE\s+(?:OR\s+(?:REPLACE|ALTER)\s+)?{MODIFIERS}(?P<kind>PROCEDURE|VIEW|TABLE|SCHEMA|DATABASE)\s+"
    rf"(?:IF\s+NOT\s+EXISTS\s+)?(?P<name>{QNAME})",
    re.IGNORECASE)
USE_OTHER_RE = re.compile(r"^USE\s+(?:ROLE|WAREHOUSE|SECONDARY\s+ROLES)\b", re.IGNORECASE)
USE_RE = re.compile(rf"^USE\s+(?:(?P<kind>DATABASE|SCHEMA)\s+)?(?P<name>{QNAME})", re.IGNORECASE)
TYPES = {"PROCEDURE": "procedure", "VIEW": "view", "TABLE": "table"}
TWO_WORD_KINDS = {"FILE", "MASKING", "ROW", "NETWORK", "STORAGE", "NOTIFICATION", "API", "SECURITY",
                  "EXTERNAL", "RESOURCE", "SESSION", "AGGREGATION", "PROJECTION", "TAG"}
MAX_WARNINGS = 50


class SqlReadError(ValueError):
    """A path that holds no readable .sql files."""


# ---- statements ----------------------------------------------------------------------------
def split_statements(text: str) -> List[Tuple[int, str]]:
    """[(line where the statement starts, statement text with its ';'), ...].
    Semicolons inside strings, quoted identifiers, $$ bodies and comments do not split."""
    out, start, i, n = [], 0, 0, len(text)
    state = None  # None | "'" | '"' | "$$" | "--" (also //) | "/*"
    while i < n:
        c = text[i]
        two = text[i:i + 2]
        if state is None:
            if two == "$$":
                state, i = "$$", i + 2
                continue
            if two in ("--", "//"):
                state, i = "--", i + 2
                continue
            if two == "/*":
                state, i = "/*", i + 2
                continue
            if c in ("'", '"'):
                state = c
            elif c == ";":
                out.append((start, i + 1))
                start = i + 1
        elif state == "$$":
            if two == "$$":
                state, i = None, i + 2
                continue
        elif state == "--":
            if c == "\n":
                state = None
        elif state == "/*":
            if two == "*/":
                state, i = None, i + 2
                continue
        elif state == "'":
            if c == "\\":
                i += 2
                continue
            if c == "'":
                if text[i + 1:i + 2] == "'":
                    i += 2
                    continue
                state = None
        elif state == '"':
            if c == '"':
                if text[i + 1:i + 2] == '"':
                    i += 2
                    continue
                state = None
        i += 1
    out.append((start, n))
    result = []
    for a, b in out:
        chunk = text[a:b]
        body = strip_leading_comments(chunk)
        if body.strip().rstrip(";").strip():
            offset = a + (len(chunk) - len(body))
            result.append((text.count("\n", 0, offset) + 1, body.strip()))
    return result


def strip_leading_comments(stmt: str) -> str:
    s = stmt
    while True:
        t = s.lstrip()
        if t.startswith("--") or t.startswith("//"):
            nl = t.find("\n")
            s = "" if nl < 0 else t[nl + 1:]
        elif t.startswith("/*"):
            end = t.find("*/")
            s = "" if end < 0 else t[end + 2:]
        else:
            return t


def _unquote(ident: str) -> str:
    ident = ident.strip()
    if ident.startswith('"') and ident.endswith('"'):
        return ident[1:-1].replace('""', '"')
    return ident.upper()  # Snowflake stores unquoted identifiers in upper case


def _parts(qname: str) -> List[str]:
    return [_unquote(p) for p in re.findall(IDENT, qname)]


# ---- reading ----------------------------------------------------------------------------------
class SqlReport:
    def __init__(self):
        self.files = 0
        self.statements = 0
        self.found = Counter()
        self.not_included = Counter()
        self.other = 0
        self.warnings: List[str] = []

    def warn(self, msg: str):
        if len(self.warnings) < MAX_WARNINGS:
            self.warnings.append(msg)

    def as_dict(self) -> dict:
        return {"files": self.files, "statements": self.statements, "found": dict(self.found),
                "not_included": dict(sorted(self.not_included.items())), "other_statements": self.other,
                "warnings": self.warnings}


def parse_sql(text: str, filename: str, report: SqlReport) -> List[dict]:
    """Records ({name, object_type, schema_name, ddl, file, line}) in one script."""
    records = []
    database: Optional[str] = None
    schema: Optional[str] = None
    report.files += 1
    for line, stmt in split_statements(text.lstrip("﻿")):
        report.statements += 1
        where = f"{filename}:{line}"
        if USE_OTHER_RE.match(stmt):  # USE ROLE / USE WAREHOUSE do not change the schema
            report.other += 1
            continue
        use = USE_RE.match(stmt)
        if use:
            parts = _parts(use.group("name"))
            kind = (use.group("kind") or "").upper()
            if kind == "SCHEMA" or (not kind and len(parts) == 2):
                if len(parts) >= 2:
                    database = parts[-2]
                schema = parts[-1]
            else:
                database, schema = parts[-1], None
            continue
        m = OBJECT_RE.match(stmt)
        if not m:
            c = CREATE_RE.match(stmt)
            if c:
                kind = c.group("kind").upper()
                if kind in TWO_WORD_KINDS and c.group("kind2"):
                    kind += " " + c.group("kind2").upper()
                report.not_included[kind] += 1
            else:
                report.other += 1
            continue
        kind = m.group("kind").upper()
        parts = _parts(m.group("name"))
        if kind == "DATABASE":
            database, schema = parts[-1], "PUBLIC"
            continue
        if kind == "SCHEMA":
            if len(parts) >= 2:
                database = parts[-2]
            schema = parts[-1]
            continue
        name = parts[-1]
        obj_schema = parts[-2] if len(parts) >= 2 else (schema or "")
        if kind == "PROCEDURE" and "$$" not in stmt and not re.search(r"\bAS\s*'", stmt, re.IGNORECASE):
            report.warn(f"{where}: el procedimiento {name} no delimita su cuerpo con $$ ... $$; se omitió")
            report.not_included["PROCEDURE sin $$"] += 1
            continue
        ddl = stmt if stmt.endswith(";") else stmt + ";"
        records.append({"name": name, "object_type": TYPES[kind], "schema_name": obj_schema, "ddl": ddl,
                        "file": filename, "line": line})
        report.found[TYPES[kind]] += 1
    return records


def decode(data: bytes, filename: str, report: SqlReport) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        report.warn(f"{filename}: no está en UTF-8; se leyó como Windows-1252")
        return data.decode("cp1252", errors="replace")


def sql_files(path: str) -> List[str]:
    if os.path.isdir(path):
        found = []
        for root, dirs, files in os.walk(path):
            dirs.sort()
            found += [os.path.join(root, f) for f in sorted(files) if f.lower().endswith(".sql")]
        if not found:
            raise SqlReadError(f"{path} no contiene archivos .sql")
        return found
    if os.path.isfile(path):
        return [path]
    raise SqlReadError(f"No se encontró: {path}")


def read_path(path: str) -> Tuple[List[dict], SqlReport]:
    """Every record in a .sql file or in all .sql files under a folder (sorted)."""
    report = SqlReport()
    records = []
    base = path if os.path.isdir(path) else os.path.dirname(path)
    for f in sql_files(path):
        with open(f, "rb") as fh:
            data = fh.read()
        rel = os.path.relpath(f, base) if base else f
        records += parse_sql(decode(data, rel, report), rel.replace("\\", "/"), report)
    return records, report


def read_uploaded(files: Iterable[dict]) -> Tuple[List[dict], SqlReport]:
    """Same, for files sent by the dashboard: [{"name": path, "content": text}, ...]."""
    report = SqlReport()
    records = []
    for f in sorted(files, key=lambda f: f["name"]):
        records += parse_sql(f["content"], f["name"], report)
    return records, report
