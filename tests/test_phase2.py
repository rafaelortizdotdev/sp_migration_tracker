"""
Tests for Phase 2 — virtual splitting (split/unsplit/preview).
"""
import pytest
import sys
import os

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from fastapi.testclient import TestClient

from backend.database import Base
from backend.main import app
from backend.models import SourceObject, MigrationState
from tests.conftest import engine, TestSession


client = TestClient(app)


@pytest.fixture(autouse=True)
def setup_db():
    Base.metadata.create_all(bind=engine)
    db = TestSession()
    db.query(MigrationState).delete()
    db.query(SourceObject).delete()
    db.commit()

    hybrid = SourceObject(
        name="REFRESH_INVENTORY",
        object_type="procedure",
        schema_name="DW",
        ddl="TRUNCATE TABLE DW.FACT_INV;\nINSERT INTO DW.FACT_INV SELECT * FROM STAGING.INV;\nCALL UPDATE_AGGREGATES();",
        category="Hybrid",
        reason="Mix of SQL and calls",
        loc=3,
        calls='["UPDATE_AGGREGATES"]',
        called_by=1,
        target_tables='["DW.FACT_INV"]',
        dependencies='["STAGING.INV"]',
        source_hash="aaa",
    )
    callee = SourceObject(
        name="UPDATE_AGGREGATES",
        object_type="procedure",
        schema_name="DW",
        ddl="INSERT INTO DW.AGG_DAILY SELECT * FROM DW.FACT_SALES GROUP BY day;",
        category="Transformation",
        reason="Pure SQL",
        loc=1,
        calls="[]",
        called_by=1,
        target_tables='["DW.AGG_DAILY"]',
        dependencies='["DW.FACT_SALES"]',
        source_hash="bbb",
    )
    db.add_all([hybrid, callee])
    db.flush()
    for obj in [hybrid, callee]:
        db.add(MigrationState(source_object_id=obj.id, status="Not Started"))
    db.commit()
    db.close()
    yield
    Base.metadata.drop_all(bind=engine)


class TestSplitPreview:

    def test_preview_hybrid(self):
        r = client.get("/api/nodes/REFRESH_INVENTORY/split-preview")
        assert r.status_code == 200
        data = r.json()
        assert data["can_split"] is True
        assert "orch_preview" in data
        assert "logic_preview" in data

    def test_preview_non_hybrid(self):
        r = client.get("/api/nodes/UPDATE_AGGREGATES/split-preview")
        assert r.status_code == 200
        data = r.json()
        assert data["can_split"] is False


class TestSplitUnsplit:

    def test_split_and_unsplit(self):
        r = client.post(
            "/api/nodes/REFRESH_INVENTORY/split",
            json={"user": "test"},
        )
        assert r.status_code == 200
        data = r.json()
        assert data["original_hidden"] is True
        assert len(data["created_nodes"]) == 2

        vn = client.get("/api/virtual-nodes")
        assert vn.status_code == 200
        nodes = vn.json()
        assert len(nodes) == 2

        r2 = client.post(
            "/api/nodes/REFRESH_INVENTORY/unsplit",
            json={"user": "test"},
        )
        assert r2.status_code == 200

        vn2 = client.get("/api/virtual-nodes")
        assert len(vn2.json()) == 0

    def test_split_creates_correct_names(self):
        r = client.post(
            "/api/nodes/REFRESH_INVENTORY/split",
            json={"user": "test"},
        )
        data = r.json()
        names = [n["name"] for n in data["created_nodes"]]
        assert "REFRESH_INVENTORY_ORCH" in names
        assert "REFRESH_INVENTORY_LOGIC" in names

    def test_split_orch_inherits_calls(self):
        r = client.post(
            "/api/nodes/REFRESH_INVENTORY/split",
            json={"user": "test"},
        )
        data = r.json()
        orch = next(n for n in data["created_nodes"] if n["type"] == "orchestrator")
        assert "UPDATE_AGGREGATES" in orch["inherited_calls"]
        assert orch["inherited_tables"] == []

    def test_split_logic_inherits_tables(self):
        r = client.post(
            "/api/nodes/REFRESH_INVENTORY/split",
            json={"user": "test"},
        )
        data = r.json()
        logic = next(n for n in data["created_nodes"] if n["type"] == "transformation")
        assert "DW.FACT_INV" in logic["inherited_tables"]
        assert logic["inherited_calls"] == []

    def test_double_split_rejected(self):
        client.post("/api/nodes/REFRESH_INVENTORY/split", json={"user": "test"})
        r2 = client.post("/api/nodes/REFRESH_INVENTORY/split", json={"user": "test"})
        assert r2.status_code == 400
        assert "ya está dividido" in r2.json()["detail"]

    def test_unsplit_non_split_rejected(self):
        r = client.post(
            "/api/nodes/UPDATE_AGGREGATES/unsplit",
            json={"user": "test"},
        )
        assert r.status_code == 400

    def test_split_hides_from_default_listing(self):
        client.post("/api/nodes/REFRESH_INVENTORY/split", json={"user": "test"})
        r = client.get("/api/objects")
        names = [o["name"] for o in r.json()]
        assert "REFRESH_INVENTORY" not in names
        assert "REFRESH_INVENTORY_ORCH" in names or any("_ORCH" in n for n in names)

    def test_split_visible_with_include_hidden(self):
        client.post("/api/nodes/REFRESH_INVENTORY/split", json={"user": "test"})
        r = client.get("/api/objects?include_hidden=true")
        names = [o["name"] for o in r.json()]
        assert "REFRESH_INVENTORY" in names

    def test_split_non_hybrid_rejected(self):
        r = client.post(
            "/api/nodes/UPDATE_AGGREGATES/split",
            json={"user": "test"},
        )
        assert r.status_code == 400
        assert "Hybrid" in r.json()["detail"]

    def test_split_nonexistent(self):
        r = client.post(
            "/api/nodes/NONEXISTENT/split",
            json={"user": "test"},
        )
        assert r.status_code == 404

    def test_unsplit_nonexistent(self):
        r = client.post(
            "/api/nodes/NONEXISTENT/unsplit",
            json={"user": "test"},
        )
        assert r.status_code == 404

    def test_preview_nonexistent(self):
        r = client.get("/api/nodes/NONEXISTENT/split-preview")
        assert r.status_code == 404


def _split():
    assert client.post("/api/nodes/REFRESH_INVENTORY/split", json={"user": "test"}).status_code == 200


def _wave_of(name):
    for w in client.get("/api/waves").json()["waves"]:
        if any(o["name"] == name for o in w["objects"]):
            return w["wave"]
    return None


def _add_object(name, calls="[]", is_hidden=False):
    db = TestSession()
    obj = SourceObject(name=name, object_type="procedure", schema_name="DW", ddl="SELECT 1;",
                       category="Orchestrator", reason="test", loc=1, calls=calls,
                       target_tables="[]", dependencies="[]", source_hash=name)
    db.add(obj)
    db.flush()
    db.add(MigrationState(source_object_id=obj.id, status="Not Started", is_hidden=is_hidden))
    db.commit()
    db.close()


class TestVirtualNodesAcrossViews:
    """After a split, every view of the app must treat ORCH/LOGIC as real nodes."""

    def test_orch_detail_shows_only_calls(self):
        _split()
        r = client.get("/api/objects/REFRESH_INVENTORY_ORCH")
        assert r.status_code == 200
        d = r.json()
        assert d["is_virtual"] is True
        assert d["parent_name"] == "REFRESH_INVENTORY"
        assert d["category"] == "Orchestrator"
        assert "CALL UPDATE_AGGREGATES" in d["ddl"]
        assert "INSERT" not in d["ddl"]

    def test_logic_detail_shows_only_sql(self):
        _split()
        d = client.get("/api/objects/REFRESH_INVENTORY_LOGIC").json()
        assert d["is_virtual"] is True
        assert "INSERT INTO DW.FACT_INV" in d["ddl"]
        assert "CALL" not in d["ddl"].split("\n", 1)[1]
        assert d["target_tables"] == ["DW.FACT_INV"]
        assert d["dependencies"] == ["STAGING.INV"]

    def test_unknown_name_still_404(self):
        _split()
        assert client.get("/api/objects/REFRESH_INVENTORY_NOPE").status_code == 404

    def test_virtual_node_status_change_explains(self):
        _split()
        r = client.patch("/api/objects/REFRESH_INVENTORY_LOGIC/status", json={"status": "Migrated"})
        assert r.status_code == 400
        assert "revierta la división" in r.json()["detail"]

    def test_virtual_node_history_is_parents(self):
        _split()
        r = client.get("/api/objects/REFRESH_INVENTORY_ORCH/history")
        assert r.status_code == 200
        assert [h["action"] for h in r.json()] == ["split"]

    def test_waves_replace_parent_with_virtual_nodes(self):
        _split()
        assert _wave_of("REFRESH_INVENTORY") is None
        assert _wave_of("REFRESH_INVENTORY_LOGIC") is not None
        assert _wave_of("REFRESH_INVENTORY_ORCH") > _wave_of("UPDATE_AGGREGATES")

    def test_caller_of_split_parent_follows_orch(self):
        _add_object("NIGHTLY_MASTER", calls='["DW.REFRESH_INVENTORY"]')
        _split()
        assert _wave_of("NIGHTLY_MASTER") > _wave_of("REFRESH_INVENTORY_ORCH")
        edges = client.get("/api/edges").json()
        assert {"source": "NIGHTLY_MASTER", "target": "REFRESH_INVENTORY_ORCH", "type": "calls"} in edges
        assert not [e for e in edges if "REFRESH_INVENTORY" in (e["source"], e["target"])]

    def test_unsplit_restores_waves(self):
        _split()
        client.post("/api/nodes/REFRESH_INVENTORY/unsplit", json={"user": "test"})
        assert _wave_of("REFRESH_INVENTORY") is not None
        assert _wave_of("REFRESH_INVENTORY_ORCH") is None
        assert client.get("/api/waves").json()["cycles"] == []

    def test_stats_total_matches_inventory_rows(self):
        before = client.get("/api/stats").json()["total"]
        _split()
        stats = client.get("/api/stats").json()
        assert stats["total"] == len(client.get("/api/objects").json()) == before + 1
        assert stats["by_category"]["Orchestrator"] == 1
        assert "Hybrid" not in stats["by_category"]
        assert sum(stats["by_status"].values()) == stats["total"]

    def test_clusters_skip_hidden_objects(self):
        _add_object("LONE_VISIBLE")
        _add_object("LONE_HIDDEN", is_hidden=True)
        members = {m for ms in client.get("/api/clusters").json().values() for m in ms}
        assert "LONE_VISIBLE" in members
        assert "LONE_HIDDEN" not in members


if __name__ == "__main__":
    pytest.main([__file__, "-v"])


def _add_hybrid_with_reads():
    db = TestSession()
    obj = SourceObject(
        name="ARCHIVE_JOB", object_type="procedure", schema_name="DW",
        ddl="CREATE PROCEDURE DW.ARCHIVE_JOB()\nRETURNS STRING\nLANGUAGE SQL\nEXECUTE AS CALLER\nAS $$\n"
            "INSERT INTO DW.ARCH SELECT * FROM DW.SRC;\nCALL UPDATE_AGGREGATES();\n$$;",
        category="Hybrid", reason="t", loc=8, calls='["UPDATE_AGGREGATES"]', called_by=0,
        target_tables='["DW.ARCH"]', dependencies='["DW.SRC"]', source_hash="h")
    src = SourceObject(name="SRC", object_type="table", schema_name="DW", ddl="CREATE TABLE DW.SRC (id INT);",
                       category="Table", reason="t", loc=1, calls="[]", target_tables="[]",
                       dependencies="[]", source_hash="s")
    db.add_all([obj, src])
    db.commit()
    db.close()


class TestSplitReviewFindings:

    def test_orch_code_excludes_execute_as_caller(self):
        _add_hybrid_with_reads()
        client.post("/api/nodes/ARCHIVE_JOB/split", json={})
        orch = client.get("/api/objects/ARCHIVE_JOB_ORCH").json()["ddl"]
        logic = client.get("/api/objects/ARCHIVE_JOB_LOGIC").json()["ddl"]
        assert "CALLER" not in orch and "CALL UPDATE_AGGREGATES" in orch
        assert "EXECUTE AS CALLER" in logic

    def test_split_preview_excludes_execute_as_caller(self):
        _add_hybrid_with_reads()
        sample = client.get("/api/nodes/ARCHIVE_JOB/split-preview").json()["orch_preview"]["sample_code"]
        assert sample.strip() == "CALL UPDATE_AGGREGATES();"

    def test_list_and_detail_agree_on_virtual_loc(self):
        _add_hybrid_with_reads()
        client.post("/api/nodes/ARCHIVE_JOB/split", json={})
        listed = {o["name"]: o["loc"] for o in client.get("/api/objects").json()}
        for name in ("ARCHIVE_JOB_ORCH", "ARCHIVE_JOB_LOGIC"):
            assert listed[name] == client.get(f"/api/objects/{name}").json()["loc"] > 0

    def test_logic_node_keeps_parent_reads_in_graph(self):
        _add_hybrid_with_reads()
        client.post("/api/nodes/ARCHIVE_JOB/split", json={})
        edges = client.get("/api/edges").json()
        assert {"source": "ARCHIVE_JOB_LOGIC", "target": "SRC", "type": "reads_from"} in edges

    def test_referenced_tables_are_not_orphans(self):
        _add_hybrid_with_reads()
        members = {m for ms in client.get("/api/clusters").json().values() for m in ms}
        assert "SRC" not in members


class TestNameWithSlash:
    """Object names may contain '/'; the dashboard sends them URL-encoded (%2F)."""

    def test_full_lifecycle(self):
        from urllib.parse import quote
        db = TestSession()
        obj = SourceObject(
            name="OPS/REFRESH", object_type="procedure", schema_name="DW",
            ddl="TRUNCATE TABLE DW.T_X;\nINSERT INTO DW.T_X SELECT * FROM STAGING.T_Y;\nCALL UPDATE_AGGREGATES();",
            category="Hybrid", reason="Mix", loc=3, calls='["UPDATE_AGGREGATES"]', called_by=0,
            target_tables='["DW.T_X"]', dependencies='["STAGING.T_Y"]', source_hash="ccc")
        db.add(obj)
        db.flush()
        db.add(MigrationState(source_object_id=obj.id, status="Not Started"))
        db.commit()
        db.close()

        n = quote("OPS/REFRESH", safe="")
        assert client.get(f"/api/objects/{n}").json()["name"] == "OPS/REFRESH"
        assert client.patch(f"/api/objects/{n}/status", json={"status": "In Progress"}).status_code == 200
        history = client.get(f"/api/objects/{n}/history").json()
        assert history and history[0]["new_state"]
        assert client.get(f"/api/nodes/{n}/split-preview").json()["can_split"] is True
        assert client.post(f"/api/nodes/{n}/split", json={"user": "test"}).status_code == 200
        orch = client.get(f"/api/objects/{quote('OPS/REFRESH_ORCH', safe='')}")
        assert orch.status_code == 200 and orch.json()["name"] == "OPS/REFRESH_ORCH"
        assert client.post(f"/api/nodes/{n}/unsplit", json={"user": "test"}).status_code == 200
        assert client.get("/api/objects/NO_SUCH/history").status_code == 404

    def test_name_ending_in_history_is_not_confused_with_history(self):
        from urllib.parse import quote
        db = TestSession()
        for n in ("REPORT", "REPORT/history"):
            o = SourceObject(name=n, object_type="procedure", schema_name="DW", ddl="SELECT 1",
                             category="Transformation", reason="x", loc=1, calls="[]", called_by=0,
                             target_tables="[]", dependencies="[]", source_hash=n)
            db.add(o)
            db.flush()
            db.add(MigrationState(source_object_id=o.id, status="Not Started"))
        db.commit()
        db.close()
        enc = quote("REPORT/history", safe="")
        assert client.patch(f"/api/objects/{enc}/status", json={"status": "Migrated"}).status_code == 200
        detail = client.get(f"/api/objects/{enc}").json()
        assert detail["name"] == "REPORT/history" and detail["migration_status"] == "Migrated"
        own = client.get(f"/api/objects/{enc}/history").json()
        assert len(own) == 1 and "Migrated" in own[0]["new_state"]
        assert client.get("/api/objects/REPORT/history").json() == []  # REPORT itself never changed


class TestSplitCallLines:

    def test_call_mentioned_in_a_message_stays_in_logic(self):
        db = TestSession()
        obj = SourceObject(
            name="LOAD_WITH_LOG", object_type="procedure", schema_name="DW",
            ddl=("INSERT INTO DW.T_X SELECT * FROM STAGING.T_Y;\n"
                 "INSERT INTO DW.LOG VALUES ('step 2: CALL skipped');\n"
                 "CALL UPDATE_AGGREGATES();\n"
                 "EXECUTE IMMEDIATE 'CALL UPDATE_AGGREGATES()';\n"
                 "-- CALL OLD_PROC(); retired"),
            category="Hybrid", reason="Mix", loc=5, calls='["UPDATE_AGGREGATES"]', called_by=0,
            target_tables='["DW.T_X", "DW.LOG"]', dependencies='["STAGING.T_Y"]', source_hash="ddd")
        db.add(obj)
        db.flush()
        db.add(MigrationState(source_object_id=obj.id, status="Not Started"))
        db.commit()
        db.close()

        preview = client.get("/api/nodes/LOAD_WITH_LOG/split-preview").json()
        assert "step 2" not in preview["orch_preview"]["sample_code"]
        assert client.post("/api/nodes/LOAD_WITH_LOG/split", json={"user": "test"}).status_code == 200
        orch = client.get("/api/objects/LOAD_WITH_LOG_ORCH").json()["ddl"]
        logic = client.get("/api/objects/LOAD_WITH_LOG_LOGIC").json()["ddl"]
        assert "CALL UPDATE_AGGREGATES();" in orch
        assert "EXECUTE IMMEDIATE 'CALL UPDATE_AGGREGATES()'" in orch
        assert "step 2: CALL skipped" in logic and "step 2" not in orch
        assert "OLD_PROC" not in orch
