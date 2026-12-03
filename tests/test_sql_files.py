"""
Reading .sql scripts: statement splitting, object detection, schema context.
All SQL here is invented.
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from backend.services.sql_files import SqlReadError, SqlReport, parse_sql, read_path, split_statements


def _parse(text, name="script.sql"):
    report = SqlReport()
    return parse_sql(text, name, report), report


# ---- splitting ------------------------------------------------------------------------------
def test_semicolons_inside_bodies_strings_and_comments_do_not_split():
    text = (
        "CREATE TABLE A (X INT); -- comment; with semicolon\n"
        "CREATE PROCEDURE P() RETURNS STRING LANGUAGE SQL AS\n$$\nBEGIN\n  INSERT INTO A VALUES (1);\n"
        "  RETURN 'a;b';\nEND;\n$$;\n"
        "/* block; comment */ CREATE VIEW V AS SELECT ';' AS S, \"weird;name\" FROM A;\n"
        "INSERT INTO A SELECT 'it''s; fine';\n"
        "SELECT 'back\\'slash;' FROM A"
    )
    stmts = [s for _, s in split_statements(text)]
    assert len(stmts) == 5
    assert stmts[1].startswith("CREATE PROCEDURE P()") and stmts[1].endswith("$$;")
    assert stmts[2].startswith("CREATE VIEW V")  # leading comment removed
    assert stmts[4] == "SELECT 'back\\'slash;' FROM A"  # last statement without ';'


def test_statement_lines_are_reported():
    lines = [line for line, _ in split_statements("\n\nCREATE TABLE A (X INT);\n-- x\n\nCREATE TABLE B (X INT);")]
    assert lines == [3, 6]


def test_empty_and_comment_only_input():
    assert split_statements("") == []
    assert split_statements("-- nada\n/* nada */\n;;\n") == []


# ---- objects and schemas ---------------------------------------------------------------------
def test_qualified_names_give_the_schema():
    recs, _ = _parse("CREATE TABLE DB1.DW.VENTAS (X INT);\nCREATE VIEW RPT.V AS SELECT 1 AS X;\n"
                     "CREATE TABLE SUELTA (X INT);")
    assert [(r["schema_name"], r["name"], r["object_type"]) for r in recs] == [
        ("DW", "VENTAS", "table"), ("RPT", "V", "view"), ("", "SUELTA", "table")]


def test_use_and_create_schema_set_the_context():
    recs, _ = _parse(
        "USE SCHEMA STG;\nCREATE TABLE A (X INT);\n"
        "CREATE SCHEMA DW;\nCREATE TABLE B (X INT);\n"
        "USE DATABASE OTRA;\nCREATE TABLE C (X INT);\n"
        "USE OTRA.RPT;\nCREATE TABLE D (X INT);\n"
        "CREATE DATABASE NUEVA;\nCREATE TABLE E (X INT);")
    assert [(r["schema_name"], r["name"]) for r in recs] == [
        ("STG", "A"), ("DW", "B"), ("", "C"), ("RPT", "D"), ("PUBLIC", "E")]


def test_use_role_and_warehouse_keep_the_schema():
    recs, report = _parse("USE SCHEMA DW;\nUSE ROLE ANALISTA;\nUSE WAREHOUSE WH_CARGA;\n"
                          "USE SECONDARY ROLES ALL;\nCREATE TABLE A (X INT);")
    assert [(r["schema_name"], r["name"]) for r in recs] == [("DW", "A")]
    assert report.other == 3


def test_double_slash_comments():
    text = ("USE SCHEMA DW;\n// it's a comment; with a quote\nCREATE VIEW V1 AS SELECT 1 AS X;\n"
            "CREATE VIEW V2 AS SELECT 'http://x;y' AS U; // trailing; comment\n"
            "CREATE PROCEDURE P() RETURNS STRING LANGUAGE JAVASCRIPT AS $$ // js; comment\nreturn 'a'; $$;")
    recs, _ = _parse(text)
    assert [(r["schema_name"], r["name"]) for r in recs] == [("DW", "V1"), ("DW", "V2"), ("DW", "P")]
    assert "http://x;y" in recs[1]["ddl"] and "// js; comment" in recs[2]["ddl"]
    assert recs[0]["ddl"].startswith("CREATE VIEW V1")


def test_context_does_not_carry_across_files(tmp_path):
    (tmp_path / "a.sql").write_text("USE SCHEMA STG;\nCREATE TABLE A (X INT);", encoding="utf-8")
    (tmp_path / "b.sql").write_text("CREATE TABLE B (X INT);", encoding="utf-8")
    recs, report = read_path(str(tmp_path))
    assert [(r["schema_name"], r["name"], r["file"]) for r in recs] == [("STG", "A", "a.sql"), ("", "B", "b.sql")]
    assert report.files == 2


def test_identifier_case_follows_snowflake():
    recs, _ = _parse('create table dw."Ventas Mixtas" (x int);\ncreate table dw.ventas (x int);')
    assert [(r["schema_name"], r["name"]) for r in recs] == [("DW", "Ventas Mixtas"), ("DW", "VENTAS")]


@pytest.mark.parametrize("sql,kind", [
    ("CREATE OR REPLACE SECURE VIEW S.V AS SELECT 1 AS X", "view"),
    ("CREATE MATERIALIZED VIEW S.V AS SELECT 1 AS X", "view"),
    ("CREATE OR REPLACE TRANSIENT TABLE S.T (X INT)", "table"),
    ("CREATE TEMPORARY TABLE S.T (X INT)", "table"),
    ("CREATE TABLE IF NOT EXISTS S.T (X INT)", "table"),
    ("CREATE OR ALTER TABLE S.T (X INT)", "table"),
    ("CREATE DYNAMIC TABLE S.T TARGET_LAG = '1 hour' WAREHOUSE = W AS SELECT 1 AS X", "table"),
    ("CREATE OR REPLACE PROCEDURE S.P() RETURNS STRING LANGUAGE SQL AS $$ SELECT 1; $$", "procedure"),
    ("CREATE PROCEDURE S.P() RETURNS STRING LANGUAGE SQL AS 'SELECT 1'", "procedure"),
])
def test_object_variants(sql, kind):
    recs, _ = _parse(sql + ";")
    assert len(recs) == 1 and recs[0]["object_type"] == kind and recs[0]["schema_name"] == "S"
    assert recs[0]["ddl"].endswith(";")


def test_other_statements_are_counted_not_imported():
    recs, report = _parse(
        "CREATE FILE FORMAT F TYPE = CSV;\nCREATE OR REPLACE STAGE ST;\nCREATE SEQUENCE SQ;\n"
        "CREATE FUNCTION FN() RETURNS INT AS '1';\nCREATE OR REPLACE MASKING POLICY MP AS (V STRING) RETURNS STRING -> V;\n"
        "GRANT SELECT ON TABLE A TO ROLE R;\nINSERT INTO A VALUES (1);\nALTER TABLE A ADD COLUMN Y INT;")
    assert recs == []
    assert report.as_dict()["not_included"] == {"FILE FORMAT": 1, "FUNCTION": 1, "MASKING POLICY": 1,
                                                 "SEQUENCE": 1, "STAGE": 1}
    assert report.other == 3 and report.statements == 8


def test_procedure_without_dollar_body_is_reported():
    recs, report = _parse("CREATE PROCEDURE P() RETURNS INT LANGUAGE SQL AS BEGIN RETURN 1; END;")
    assert recs == []
    assert "no delimita su cuerpo con $$" in report.warnings[0] and report.warnings[0].startswith("script.sql:1")


def test_files_in_other_encodings_and_with_bom(tmp_path):
    (tmp_path / "bom.sql").write_bytes("﻿CREATE TABLE A (X INT);".encode("utf-8"))
    (tmp_path / "ansi.sql").write_bytes("-- año\nCREATE TABLE B (X INT);".encode("cp1252"))
    (tmp_path / "notas.txt").write_text("CREATE TABLE IGNORADA (X INT);", encoding="utf-8")
    recs, report = read_path(str(tmp_path))
    assert sorted(r["name"] for r in recs) == ["A", "B"]
    assert any("Windows-1252" in w for w in report.warnings)


def test_nested_folders_are_read_in_order(tmp_path):
    (tmp_path / "b").mkdir()
    (tmp_path / "a").mkdir()
    (tmp_path / "b" / "x.sql").write_text("CREATE TABLE B (X INT);", encoding="utf-8")
    (tmp_path / "a" / "y.SQL").write_text("CREATE TABLE A (X INT);", encoding="utf-8")
    recs, _ = read_path(str(tmp_path))
    assert [(r["name"], r["file"]) for r in recs] == [("A", "a/y.SQL"), ("B", "b/x.sql")]


def test_unreadable_paths(tmp_path):
    with pytest.raises(SqlReadError, match="no contiene archivos .sql"):
        read_path(str(tmp_path))
    with pytest.raises(SqlReadError, match="No se encontró"):
        read_path(str(tmp_path / "nada.sql"))
