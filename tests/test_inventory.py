"""
Creating and deleting objects from the application (POST/DELETE /api/objects).
Every change re-runs the importer's analysis, so callers, categories and legacy
references of the other objects stay correct. All sample SQL is invented.
"""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from fastapi.testclient import TestClient

from backend.database import Base
from backend.main import app
from backend.models import ChangeLog, MigrationState, SourceObject, VirtualNode
from tests.conftest import TestSession, engine

client = TestClient(app)

LOAD_DDL = """CREATE OR REPLACE PROCEDURE LOAD_VENTAS()
RETURNS STRING LANGUAGE SQL AS $$
BEGIN
  INSERT INTO DW.VENTAS SELECT * FROM STG.VENTAS;
  RETURN 'ok';
END;
$$;"""

MAIN_DDL = """CREATE OR REPLACE PROCEDURE MAIN_NOCHE()
RETURNS STRING LANGUAGE SQL AS $$
BEGIN
  CALL LOAD_VENTAS();
  INSERT INTO DW.AUDITORIA SELECT CURRENT_TIMESTAMP();
  RETURN 'ok';
END;
$$;"""


@pytest.fixture(autouse=True)
def empty_db():
    Base.metadata.create_all(bind=engine)
    db = TestSession()
    for model in (ChangeLog, VirtualNode, MigrationState, SourceObject):
        db.query(model).delete()
    db.commit()
    db.close()
    yield


def _create(object_type, name, ddl="", schema_name=""):
    return client.post("/api/objects", json={"object_type": object_type, "name": name,
                                             "schema_name": schema_name, "ddl": ddl})


def _get(name):
    return client.get(f"/api/objects/{name}").json()


# ---- creation --------------------------------------------------------------------------
def test_created_procedure_is_analyzed_like_an_imported_one():
    r = _create("procedure", "LOAD_VENTAS", LOAD_DDL, "LAB_DB.ETL")
    assert r.status_code == 201
    body = r.json()
    assert body["name"] == "LOAD_VENTAS" and body["migration_status"] == "Not Started"
    assert body["category"] == "Transformation"
    assert body["schema_name"] == "LAB_DB.ETL"
    assert "DW.VENTAS" in body["target_tables"]
    assert any(o["name"] == "LOAD_VENTAS" for o in client.get("/api/objects").json())


def test_creating_a_caller_updates_the_callee():
    _create("procedure", "LOAD_VENTAS", LOAD_DDL)
    assert _get("LOAD_VENTAS")["called_by"] == 0
    r = _create("procedure", "MAIN_NOCHE", MAIN_DDL)
    assert r.json()["category"] == "Hybrid"
    assert r.json()["calls"] == ["LOAD_VENTAS"]
    assert _get("LOAD_VENTAS")["called_by"] == 1


def test_creating_the_callee_later_also_links_it():
    _create("procedure", "MAIN_NOCHE", MAIN_DDL)
    assert _get("MAIN_NOCHE")["calls"] == []  # unknown procedure, not a call yet
    _create("procedure", "LOAD_VENTAS", LOAD_DDL)
    assert _get("MAIN_NOCHE")["calls"] == ["LOAD_VENTAS"]
    assert _get("MAIN_NOCHE")["category"] == "Hybrid"


def test_table_without_ddl_and_view():
    assert _create("table", "VENTAS", schema_name="LAB_DB.DW").status_code == 201
    v = _create("view", "V_VENTAS", "CREATE VIEW V_VENTAS AS SELECT * FROM DW.VENTAS;")
    assert v.status_code == 201 and v.json()["object_type"] == "view"


def test_creation_is_in_stats_and_history():
    _create("table", "VENTAS")
    assert client.get("/api/stats").json()["total"] == 1
    hist = client.get("/api/objects/VENTAS/history").json()
    assert [h["action"] for h in hist] == ["create"]


@pytest.mark.parametrize("body,status,detail", [
    ({"object_type": "function", "name": "F"}, 422, "procedure, view o table"),
    ({"object_type": "table", "name": "con espacio"}, 422, "Nombre no válido"),
    ({"object_type": "table", "name": "1EMPIEZA"}, 422, "Nombre no válido"),
    ({"object_type": "table", "name": ""}, 422, "Nombre no válido"),
    ({"object_type": "table", "name": "A/B"}, 422, "Nombre no válido"),
    ({"object_type": "table", "name": "T", "schema_name": "DB..X"}, 422, "Esquema no válido"),
    ({"object_type": "table", "name": "T", "schema_name": "DB; DROP"}, 422, "Esquema no válido"),
    ({"object_type": "procedure", "name": "P", "ddl": "   "}, 422, "DDL"),
    ({"object_type": "view", "name": "V"}, 422, "DDL"),
])
def test_invalid_objects_are_rejected_in_spanish(body, status, detail):
    r = client.post("/api/objects", json=body)
    assert r.status_code == status and detail in r.json()["detail"]
    assert client.get("/api/objects").json() == []


def test_oversized_ddl_is_rejected():
    r = _create("procedure", "P", "CREATE PROCEDURE P() AS $$ SELECT 1; $$;" + " " * 2_000_001)
    assert r.status_code == 422 and "2 MB" in r.json()["detail"]


def test_names_are_unique_ignoring_case():
    _create("table", "VENTAS")
    r = _create("table", "ventas")
    assert r.status_code == 409 and "Ya existe" in r.json()["detail"]


def test_name_of_a_virtual_node_is_taken():
    _create("procedure", "LOAD_VENTAS", LOAD_DDL)
    _create("procedure", "MAIN_NOCHE", MAIN_DDL)
    assert client.post("/api/nodes/MAIN_NOCHE/split", json={}).status_code == 200
    assert _create("table", "MAIN_NOCHE_ORCH").status_code == 409


# ---- deletion ---------------------------------------------------------------------------
def test_delete_updates_the_other_objects():
    _create("procedure", "LOAD_VENTAS", LOAD_DDL)
    _create("procedure", "MAIN_NOCHE", MAIN_DDL)
    r = client.delete("/api/objects/MAIN_NOCHE")
    assert r.status_code == 200 and r.json() == {"deleted": "MAIN_NOCHE", "virtual_nodes_removed": []}
    assert client.get("/api/objects/MAIN_NOCHE").status_code == 404
    assert _get("LOAD_VENTAS")["called_by"] == 0


def test_deleting_the_callee_turns_the_caller_back_into_logic():
    _create("procedure", "LOAD_VENTAS", LOAD_DDL)
    _create("procedure", "MAIN_NOCHE", MAIN_DDL)
    client.delete("/api/objects/LOAD_VENTAS")
    main = _get("MAIN_NOCHE")
    assert main["calls"] == [] and main["category"] != "Hybrid"


def test_deleting_a_split_procedure_removes_its_virtual_nodes():
    _create("procedure", "LOAD_VENTAS", LOAD_DDL)
    _create("procedure", "MAIN_NOCHE", MAIN_DDL)
    client.post("/api/nodes/MAIN_NOCHE/split", json={})
    r = client.delete("/api/objects/MAIN_NOCHE")
    assert sorted(r.json()["virtual_nodes_removed"]) == ["MAIN_NOCHE_LOGIC", "MAIN_NOCHE_ORCH"]
    db = TestSession()
    assert db.query(VirtualNode).count() == 0
    assert db.query(MigrationState).count() == 1  # only LOAD_VENTAS
    db.close()
    names = {o["name"] for o in client.get("/api/objects").json()}
    assert names == {"LOAD_VENTAS"}


def test_virtual_nodes_cannot_be_deleted_directly():
    _create("procedure", "LOAD_VENTAS", LOAD_DDL)
    _create("procedure", "MAIN_NOCHE", MAIN_DDL)
    client.post("/api/nodes/MAIN_NOCHE/split", json={})
    r = client.delete("/api/objects/MAIN_NOCHE_ORCH")
    assert r.status_code == 400 and "revierta la división" in r.json()["detail"]


def test_delete_unknown_object():
    r = client.delete("/api/objects/NO_EXISTE")
    assert r.status_code == 404 and r.json()["detail"] == "Objeto no encontrado"


def test_deleted_history_never_attaches_to_a_new_object():
    _create("table", "VIEJA")
    client.patch("/api/objects/VIEJA/status", json={"status": "Migrated"})
    client.delete("/api/objects/VIEJA")
    _create("table", "NUEVA")  # SQLite may reuse VIEJA's id
    hist = client.get("/api/objects/NUEVA/history").json()
    assert [h["action"] for h in hist] == ["create"]
    assert _get("NUEVA")["migration_status"] == "Not Started"
    db = TestSession()
    kept = db.query(ChangeLog).filter(ChangeLog.entity_type == "deleted_object").all()
    db.close()
    assert sorted(c.action for c in kept) == ["create", "delete", "status_change"]
    deleted = next(c for c in kept if c.action == "delete")
    assert json.loads(deleted.old_state)["name"] == "VIEJA"


def test_recreate_after_delete():
    _create("procedure", "LOAD_VENTAS", LOAD_DDL)
    client.delete("/api/objects/LOAD_VENTAS")
    assert _create("procedure", "LOAD_VENTAS", LOAD_DDL).status_code == 201
