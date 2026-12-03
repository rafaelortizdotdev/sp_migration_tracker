"""
Several schemas in one inventory: the same name in two schemas, references
resolved within the right schema, per-schema stats and filters, importing SQL
scripts (CLI and dashboard). All SQL is invented.
"""
import os
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from fastapi.testclient import TestClient

from backend.database import Base
from backend.main import app
from backend.models import ChangeLog, MigrationState, SourceObject, VirtualNode
from backend.services.analyzer import SQLAnalyzer
from backend.services.names import NameResolver
from tests.conftest import TestSession, engine

client = TestClient(app)
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EXAMPLE = os.path.join(REPO_ROOT, "ejemplos", "base_tienda")


def proc(name, body):
    return f"CREATE OR REPLACE PROCEDURE {name}()\nRETURNS STRING LANGUAGE SQL AS\n$$\nBEGIN\n{body}\nRETURN 'ok';\nEND;\n$$;"


@pytest.fixture(autouse=True)
def empty_db():
    Base.metadata.create_all(bind=engine)
    db = TestSession()
    for model in (ChangeLog, VirtualNode, MigrationState, SourceObject):
        db.query(model).delete()
    db.commit()
    db.close()
    yield


def _import(files, dry_run=False):
    return client.post("/api/import", json={"files": [{"name": n, "content": c} for n, c in files.items()],
                                            "dry_run": dry_run})


def _obj(name):
    return client.get(f"/api/objects/{name}").json()


def _edges():
    return {(e["source"], e["type"], e["target"]) for e in client.get("/api/edges").json()}


TWO_SCHEMAS = {
    "stg.sql": "USE SCHEMA STG;\nCREATE TABLE VENTAS (X INT);\n" + proc("CARGAR", "INSERT INTO VENTAS SELECT 1;"),
    "dw.sql": "USE SCHEMA DW;\nCREATE TABLE VENTAS (X INT);\n"
              + proc("CARGAR", "INSERT INTO VENTAS SELECT * FROM STG.VENTAS;")
              + "\nCREATE VIEW V_VENTAS AS SELECT * FROM DW.VENTAS;",
}


# ---- name resolution ----------------------------------------------------------------------
def test_resolver_rules():
    r = NameResolver([("STG.VENTAS", "STG"), ("DW.VENTAS", "LAB_DB.DW"), ("CLIENTES", "DW"), ("SUELTA", "")])
    assert r.resolve("dw.ventas") == "DW.VENTAS"
    assert r.resolve('LAB_DB."DW"."VENTAS"') == "DW.VENTAS"
    assert r.resolve("VENTAS") is None                       # ambiguous without context
    assert r.resolve("VENTAS", from_schema="STG") == "STG.VENTAS"
    assert r.resolve("VENTAS", from_schema="RPT") is None
    assert r.resolve("CLIENTES") == "CLIENTES" and r.resolve("DW.CLIENTES") == "CLIENTES"
    assert r.resolve("STG.CLIENTES") is None                  # another schema's table, not loaded
    assert r.resolve("OTRO.SUELTA") == "SUELTA"               # schema unknown: still the only one
    assert r.resolve("NADA") is None and r.resolve("") is None


def test_calls_resolve_within_the_callers_schema():
    procs = NameResolver([("STG.CARGAR", "STG"), ("DW.CARGAR", "DW")])
    ddl = proc("MAIN", "CALL CARGAR();\nCALL STG.CARGAR();")
    assert SQLAnalyzer.extract_calls(ddl, procs, "DW") == ["DW.CARGAR", "STG.CARGAR"]
    assert SQLAnalyzer.extract_calls(ddl, ["CARGAR"]) == ["CARGAR"]  # plain name lists still work


# ---- analyzer: Snowflake Scripting statements ----------------------------------------------------
@pytest.mark.parametrize("body,writes,reads", [
    ("INSERT INTO DW.A SELECT * FROM STG.A;", ["DW.A"], ["STG.A"]),          # first statement after BEGIN
    ("COPY INTO STG.A FROM @ETAPA/a/;", ["STG.A"], []),
    ("COPY INTO @SALIDA/a/ FROM DW.A;", [], ["DW.A"]),                        # unload: reads, writes a stage
    ("INSERT OVERWRITE INTO DW.A SELECT * FROM STG.A;", ["DW.A"], ["STG.A"]),
    ("MERGE INTO DW.A d USING STG.A s ON d.X = s.X WHEN MATCHED THEN UPDATE SET d.Y = s.Y;", ["DW.A"], ["STG.A"]),
    ("SELECT COUNT(*) INTO :n FROM DW.A;", [], ["DW.A"]),                     # INTO :variable is not a table
])
def test_scripting_statements(body, writes, reads):
    a = SQLAnalyzer.analyze_procedure("P", proc("P", body), [], 0, "DW")
    assert a["target_tables"] == writes and a["dependencies"] == reads and a["parse_method"] == "ast"


def test_begin_transaction_is_not_a_block():
    a = SQLAnalyzer.analyze_procedure("P", proc("P", "BEGIN TRANSACTION;\nDELETE FROM DW.A;\nCOMMIT;"), [], 0)
    assert a["target_tables"] == ["DW.A"]


def test_copy_and_overwrite_count_as_sql_operations():
    a = SQLAnalyzer.analyze_procedure("P", proc("P", "COPY INTO STG.A FROM @E;\nINSERT OVERWRITE INTO DW.A SELECT * FROM STG.A;"), [], 0)
    assert a["category"] == "Transformation" and "2 operaciones" in a["reason"]


# ---- same name in several schemas ------------------------------------------------------------
def test_same_names_in_two_schemas_are_kept_apart():
    r = _import(TWO_SCHEMAS)
    assert r.status_code == 200
    res = r.json()["result"]
    assert res["imported"] == 5 and res["by_schema"] == {"DW": 3, "STG": 2}
    assert res["renamed"] == ["DW.CARGAR", "DW.VENTAS", "STG.CARGAR", "STG.VENTAS"]
    names = sorted(o["name"] for o in client.get("/api/objects").json())
    assert names == ["DW.CARGAR", "DW.VENTAS", "STG.CARGAR", "STG.VENTAS", "V_VENTAS"]
    assert _edges() == {
        ("STG.CARGAR", "writes_to", "STG.VENTAS"),
        ("DW.CARGAR", "writes_to", "DW.VENTAS"), ("DW.CARGAR", "reads_from", "STG.VENTAS"),
        ("V_VENTAS", "reads_from", "DW.VENTAS"),
    }
    waves = [[o["name"] for o in w["objects"]] for w in client.get("/api/waves").json()["waves"]]
    assert waves == [["DW.VENTAS", "STG.VENTAS"], ["STG.CARGAR"], ["DW.CARGAR"], ["V_VENTAS"]]
    assert _obj("DW.VENTAS")["schema_name"] == "DW"


def test_reimport_skips_everything_and_new_schema_joins_later():
    _import(TWO_SCHEMAS)
    again = _import(TWO_SCHEMAS).json()["result"]
    assert again["imported"] == 0 and len(again["existing"]) == 5
    more = _import({"rpt.sql": "CREATE TABLE RPT.VENTAS (X INT);"}).json()["result"]
    assert more["renamed"] == ["RPT.VENTAS"]
    assert {o["name"] for o in client.get("/api/objects", params={"schema": "RPT"}).json()} == {"RPT.VENTAS"}


def test_existing_object_is_qualified_when_another_schema_brings_its_name():
    _import({"a.sql": "CREATE TABLE DW.VENTAS (X INT);"})
    assert _obj("VENTAS")["schema_name"] == "DW"
    client.patch("/api/objects/VENTAS/status", json={"status": "Migrated"})
    res = _import({"b.sql": "CREATE TABLE STG.VENTAS (X INT);\n"
                            + proc("STG.CARGAR", "INSERT INTO VENTAS SELECT 1;")}).json()["result"]
    assert res["renamed"] == ["DW.VENTAS", "STG.VENTAS"]
    assert {o["name"] for o in client.get("/api/objects").json()} == {"DW.VENTAS", "STG.VENTAS", "CARGAR"}
    assert ("CARGAR", "writes_to", "STG.VENTAS") in _edges()  # its own schema, not DW's VENTAS
    renamed = _obj("DW.VENTAS")
    assert renamed["migration_status"] == "Migrated"            # same object: status and history kept
    hist = client.get("/api/objects/DW.VENTAS/history").json()
    assert [h["action"] for h in hist] == ["rename", "status_change", "create"]
    assert (hist[0]["old_state"], hist[0]["new_state"]) == ("VENTAS", "DW.VENTAS")
    assert client.get("/api/objects/VENTAS").status_code == 404


def test_plain_reference_prefers_its_own_schema_over_an_exact_name():
    r = NameResolver([("VENTAS", ""), ("STG.VENTAS", "STG")])
    assert r.resolve("VENTAS", from_schema="STG") == "STG.VENTAS"
    assert r.resolve("VENTAS", from_schema="DW") == "VENTAS"


def test_duplicates_in_the_input_keep_the_first():
    res = _import({"a.sql": "CREATE TABLE DW.A (X INT);\nCREATE TABLE dw.a (Y INT);"}).json()["result"]
    assert res["imported"] == 1 and res["duplicates"] == ["DW.A"]
    assert "(X INT)" in _obj("A")["ddl"]


def test_same_name_of_another_type_is_reported_not_hidden():
    res = _import({"a.sql": proc("DW.X", "SELECT 1;") + "\nCREATE TABLE DW.X (Y INT);"}).json()["result"]
    assert res["imported"] == 1 and res["conflicts"] == ["DW.X (tabla)"] and res["duplicates"] == []
    again = _import({"b.sql": "CREATE TABLE DW.X (Y INT);"}).json()["result"]
    assert again["existing"] == [] and again["conflicts"] == ["DW.X (tabla)"]


def test_rename_carries_the_virtual_nodes():
    _import({"a.sql": "CREATE TABLE STG.T (X INT);\n"
                      + proc("STG.HIJO", "INSERT INTO T SELECT 1;") + "\n"
                      + proc("STG.CARGAR", "CALL HIJO();\nINSERT INTO T SELECT 2;")})
    assert client.post("/api/nodes/CARGAR/split", json={}).status_code == 200
    _import({"b.sql": proc("DW.CARGAR", "SELECT 1;")})
    names = {o["name"] for o in client.get("/api/objects").json()}
    assert {"STG.CARGAR_ORCH", "STG.CARGAR_LOGIC", "DW.CARGAR"} <= names
    assert "CARGAR_ORCH" not in names
    assert ("STG.CARGAR_ORCH", "calls", "HIJO") in _edges()
    assert client.post("/api/nodes/STG.CARGAR/unsplit", json={}).status_code == 200
    assert {"STG.CARGAR", "DW.CARGAR"} <= {o["name"] for o in client.get("/api/objects").json()}


def test_clusters_keep_same_named_tables_of_two_schemas_apart():
    _import({"a.sql": "CREATE TABLE STG.VENTAS (X INT);\nCREATE TABLE DW.VENTAS (X INT);\n"
                      + proc("STG.LOAD_S", "INSERT INTO VENTAS SELECT 1;") + "\n"
                      + proc("DW.LOAD_D", "INSERT INTO VENTAS SELECT 2;")})
    clusters = client.get("/api/clusters").json()
    assert clusters.get("STG.VENTAS") == ["LOAD_S"] and clusters.get("DW.VENTAS") == ["LOAD_D"]


def test_dashboard_can_create_the_same_name_in_another_schema():
    client.post("/api/objects", json={"object_type": "table", "name": "VENTAS", "schema_name": "DW"})
    r = client.post("/api/objects", json={"object_type": "table", "name": "VENTAS", "schema_name": "STG"})
    assert r.status_code == 201 and r.json()["name"] == "STG.VENTAS"
    again = client.post("/api/objects", json={"object_type": "table", "name": "ventas", "schema_name": "LAB.STG"})
    assert again.status_code == 409 and "en el esquema LAB.STG" in again.json()["detail"]
    unscoped = client.post("/api/objects", json={"object_type": "table", "name": "VENTAS"})
    assert unscoped.status_code == 409


def test_split_and_delete_work_with_qualified_names():
    _import({"x.sql": "CREATE TABLE STG.A (X INT);\nCREATE TABLE DW.A (X INT);\n"
                      + proc("DW.HIJO", "INSERT INTO A SELECT 1;") + "\n"
                      + proc("DW.PADRE", "CALL HIJO();\nINSERT INTO A SELECT * FROM STG.A;")})
    assert _obj("PADRE")["category"] == "Hybrid"
    assert client.post("/api/nodes/PADRE/split", json={}).status_code == 200
    assert ("PADRE_LOGIC", "writes_to", "DW.A") in _edges()
    assert client.delete("/api/objects/DW.A").status_code == 200
    assert ("PADRE_LOGIC", "reads_from", "STG.A") in _edges()
    assert not any(t == "DW.A" for _, _, t in _edges())


# ---- per-schema stats and filters --------------------------------------------------------------
def test_stats_and_filter_by_schema():
    _import(TWO_SCHEMAS)
    client.patch("/api/objects/STG.VENTAS/status", json={"status": "Migrated"})
    by_schema = client.get("/api/stats").json()["by_schema"]
    assert by_schema == {"DW": {"total": 3, "by_status": {"Not Started": 3}},
                         "STG": {"total": 2, "by_status": {"Migrated": 1, "Not Started": 1}}}
    assert {o["name"] for o in client.get("/api/objects", params={"schema": "stg"}).json()} == {"STG.CARGAR", "STG.VENTAS"}
    assert client.get("/api/objects", params={"schema": ""}).json() == []


# ---- the import endpoint ------------------------------------------------------------------------
def test_dry_run_writes_nothing():
    preview = _import(TWO_SCHEMAS, dry_run=True).json()
    assert preview["result"]["imported"] == 5 and preview["result"]["dry_run"] is True
    assert client.get("/api/objects").json() == []
    db = TestSession()
    assert db.query(ChangeLog).count() == 0
    db.close()


def test_import_is_recorded_in_history():
    _import({"a.sql": "CREATE TABLE DW.A (X INT);"})
    hist = client.get("/api/objects/A/history").json()
    assert [h["action"] for h in hist] == ["create"] and '"source": "import"' in hist[0]["new_state"]


def test_import_reports_what_it_skipped():
    data = _import({"a.sql": "CREATE SEQUENCE S;\nGRANT USAGE ON SCHEMA X TO ROLE R;\nCREATE TABLE T (X INT);",
                    "leeme.txt": "texto"}).json()
    assert data["sql"]["not_included"] == {"SEQUENCE": 1} and data["sql"]["other_statements"] == 1
    assert data["ignored_files"] == ["leeme.txt"]


@pytest.mark.parametrize("payload,status,detail", [
    ({"files": []}, 422, "ningún archivo .sql"),
    ({"files": [{"name": "a.txt", "content": "CREATE TABLE A (X INT);"}]}, 422, "ningún archivo .sql"),
    ({"files": [{"name": "a.sql", "content": "x" * 20_000_001}]}, 413, "20 MB"),
    ({"files": [{"name": f"{i}.sql", "content": ""} for i in range(2001)]}, 413, "2000"),
    ({"files": "no"}, 422, "Datos no válidos"),
])
def test_import_limits(payload, status, detail):
    r = client.post("/api/import", json=payload)
    assert r.status_code == status and detail in r.json()["detail"]


# ---- the example database ------------------------------------------------------------------------
def test_example_database_imports_from_the_command_line(tmp_path):
    env = {**os.environ, "DATABASE_URL": "sqlite:///" + str(tmp_path / "t.db").replace("\\", "/"),
           "PYTHONIOENCODING": "utf-8"}
    r = subprocess.run([sys.executable, os.path.join(REPO_ROOT, "import_data.py"), EXAMPLE],
                       capture_output=True, text=True, encoding="utf-8", env=env, cwd=str(tmp_path))
    assert r.returncode == 0, r.stdout + r.stderr
    assert "[OK] Importados: 8 procedimientos, 4 vistas, 9 tablas" in r.stdout
    assert "Por esquema: ADMIN 3, DW 8, RPT 6, STG 4" in r.stdout
    assert "Tipos no incluidos: 1 FILE FORMAT, 1 FUNCTION, 1 ROLE, 1 SEQUENCE, 1 STAGE" in r.stdout


def test_example_database_analysis():
    files = {}
    for f in sorted(os.listdir(EXAMPLE)):
        files[f] = open(os.path.join(EXAMPLE, f), encoding="utf-8").read()
    assert _import(files).json()["result"]["imported"] == 21
    edges = _edges()
    assert ("CARGAR_ARCHIVOS", "writes_to", "STG.VENTAS") in edges
    assert ("CARGAR_VENTAS", "reads_from", "STG.VENTAS") in edges
    assert ("CARGAR_VENTAS", "writes_to", "DW.VENTAS") in edges
    assert ("CARGAR_CLIENTES", "reads_from", "STG.CLIENTES") in edges
    assert ("CARGAR_CLIENTES", "writes_to", "DW.CLIENTES") in edges
    assert _obj("PROCESO_NOCTURNO")["category"] == "Orchestrator"
    assert _obj("REFRESCAR_RESUMEN")["category"] == "Hybrid"
    assert _obj("VENTAS_BAK_2023")["is_legacy"] and _obj("V_COMPARATIVO_2023")["references_legacy"]
    assert _obj("VACIAR_TABLA")["has_dynamic_sql"]
    assert client.get("/api/waves").json()["cycles"] == []


# ---- dashboard -------------------------------------------------------------------------------------
def test_dashboard_tracks_schemas_and_imports_sql():
    html = client.get("/").text
    for text in ['<th data-sort="schema_name">Esquema</th>', 'id="filterSchema"', "Todos los esquemas",
                 'id="schemaProgress"', "s.total === 1 ? 'listo' : 'listos'", "Importar SQL", "Elegir archivos .sql",
                 "Elegir una carpeta", "webkitdirectory", "dry_run: dryRun", "(importación)"]:
        assert text in html, text
    assert "document.getElementById('importBtn').style.display = can('editor')" in html
    # target tables are shown as the object they resolve to (STG.VENTAS), escaped
    assert "${esc(refList(o.target_tables, o.schema_name)) || '-'}" in html
    assert "ya hay un objeto de otro tipo con el mismo esquema y nombre" in html
    assert "refList(data.dependencies, data.schema_name)" in html
