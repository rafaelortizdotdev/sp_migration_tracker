"""
Tests for Phase 4 — migration waves, change history, language/legacy in API responses.
"""
import pytest
import sys
import os

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from fastapi.testclient import TestClient

from backend.database import Base
from backend.main import app
from backend.models import SourceObject, MigrationState, ChangeLog
from tests.conftest import engine, TestSession


client = TestClient(app)


@pytest.fixture(autouse=True)
def setup_db():
    Base.metadata.create_all(bind=engine)
    db = TestSession()
    db.query(MigrationState).delete()
    db.query(ChangeLog).delete()
    db.query(SourceObject).delete()
    db.commit()

    table = SourceObject(
        name="FACT_SALES",
        object_type="table",
        schema_name="DW",
        category="Table",
        reason="Data table",
        loc=0,
        calls="[]",
        called_by=0,
        target_tables="[]",
        dependencies="[]",
        source_hash="",
    )
    loader = SourceObject(
        name="SP_LOAD_SALES",
        object_type="procedure",
        schema_name="DW",
        ddl="INSERT INTO FACT_SALES SELECT * FROM RAW;",
        category="Transformation",
        reason="Pure SQL",
        loc=1,
        calls="[]",
        called_by=1,
        target_tables='["DW.FACT_SALES"]',
        dependencies='["RAW"]',
        source_hash="a1",
        language="sql",
        has_dynamic_sql=False,
        parse_method="ast",
    )
    orchestrator = SourceObject(
        name="SP_MASTER",
        object_type="procedure",
        schema_name="DW",
        ddl="CALL SP_LOAD_SALES(); CALL SP_JS_PROC();",
        category="Orchestrator",
        reason="Calls others",
        loc=2,
        calls='["SP_LOAD_SALES", "SP_JS_PROC"]',
        called_by=0,
        target_tables="[]",
        dependencies="[]",
        source_hash="a2",
        language="sql",
    )
    js_proc = SourceObject(
        name="SP_JS_PROC",
        object_type="procedure",
        schema_name="DW",
        ddl="var stmt = snowflake.createStatement({sqlText: 'INSERT INTO T1 VALUES(1)'});",
        category="Transformation",
        reason="JS body",
        loc=3,
        calls="[]",
        called_by=1,
        target_tables='["T1"]',
        dependencies="[]",
        source_hash="a3",
        language="javascript",
        has_dynamic_sql=True,
        parse_method="js_tokenizer",
    )
    legacy_obj = SourceObject(
        name="SP_JUNK_OLD",
        object_type="procedure",
        schema_name="DW_DEV",
        ddl="SELECT 1;",
        category="Utility",
        reason="Simple utility",
        loc=1,
        calls="[]",
        called_by=0,
        target_tables="[]",
        dependencies="[]",
        source_hash="a4",
        language="sql",
        is_legacy=True,
        legacy_reason="JUNK schema reference",
    )
    refs_legacy = SourceObject(
        name="SP_CHECKER",
        object_type="procedure",
        schema_name="DW",
        ddl="SELECT * FROM SP_JUNK_OLD;",
        category="Utility",
        reason="Utility",
        loc=1,
        calls='["SP_JUNK_OLD"]',
        called_by=0,
        target_tables="[]",
        dependencies="[]",
        source_hash="a5",
        language="sql",
        references_legacy=True,
    )

    db.add_all([table, loader, orchestrator, js_proc, legacy_obj, refs_legacy])
    db.flush()
    for obj in [table, loader, orchestrator, js_proc, legacy_obj, refs_legacy]:
        db.add(MigrationState(source_object_id=obj.id, status="Not Started"))
    db.commit()
    db.close()
    yield
    Base.metadata.drop_all(bind=engine)


class TestMigrationWaves:

    def test_waves_endpoint_returns_200(self):
        r = client.get("/api/waves")
        assert r.status_code == 200
        data = r.json()
        assert "waves" in data
        assert "cycles" in data

    def test_waves_contain_all_objects(self):
        r = client.get("/api/waves")
        data = r.json()
        all_names = set()
        for wave in data["waves"]:
            for obj in wave["objects"]:
                all_names.add(obj["name"])
        for name in data["cycles"]:
            all_names.add(name)
        assert len(all_names) == 6

    def test_wave_zero_has_no_deps(self):
        r = client.get("/api/waves")
        data = r.json()
        wave0_names = {o["name"] for o in data["waves"][0]["objects"]}
        assert "FACT_SALES" in wave0_names

    def test_orchestrator_in_later_wave(self):
        r = client.get("/api/waves")
        data = r.json()
        wave_map = {}
        for wave in data["waves"]:
            for obj in wave["objects"]:
                wave_map[obj["name"]] = wave["wave"]
        assert wave_map.get("SP_MASTER", -1) > wave_map.get("SP_LOAD_SALES", 999)
        assert wave_map.get("SP_MASTER", -1) > wave_map.get("SP_JS_PROC", 999)

    def test_wave_objects_have_expected_fields(self):
        r = client.get("/api/waves")
        data = r.json()
        for wave in data["waves"]:
            for obj in wave["objects"]:
                assert "name" in obj
                assert "object_type" in obj
                assert "category" in obj
                assert "migration_status" in obj

    def test_no_cycles_in_simple_dag(self):
        r = client.get("/api/waves")
        data = r.json()
        assert len(data["cycles"]) == 0

    def test_loader_before_orchestrator(self):
        r = client.get("/api/waves")
        data = r.json()
        wave_map = {}
        for wave in data["waves"]:
            for obj in wave["objects"]:
                wave_map[obj["name"]] = wave["wave"]
        loader_wave = wave_map.get("SP_LOAD_SALES", -1)
        master_wave = wave_map.get("SP_MASTER", -1)
        assert loader_wave < master_wave

    def test_view_after_table_it_reads(self):
        db = TestSession()
        view = SourceObject(
            name="V_SALES", object_type="view", schema_name="DW",
            category="Simple View", reason="test", loc=1, calls="[]", called_by=0,
            target_tables="[]", dependencies='["DW.FACT_SALES"]', source_hash="v1",
        )
        db.add(view)
        db.flush()
        db.add(MigrationState(source_object_id=view.id, status="Not Started"))
        db.commit()
        db.close()

        data = client.get("/api/waves").json()
        wave_map = {o["name"]: w["wave"] for w in data["waves"] for o in w["objects"]}
        assert wave_map["V_SALES"] > wave_map["FACT_SALES"]


def _add_objects(*specs):
    """specs: (name, object_type, calls, writes, reads)"""
    db = TestSession()
    objs = []
    for i, (name, kind, calls, writes, reads) in enumerate(specs):
        import json as _json
        o = SourceObject(
            name=name, object_type=kind, schema_name="DW", category="Transformation",
            reason="test", loc=1, calls=_json.dumps(calls), called_by=0,
            target_tables=_json.dumps(writes), dependencies=_json.dumps(reads),
            source_hash=f"df{i}",
        )
        db.add(o)
        objs.append(o)
    db.flush()
    for o in objs:
        db.add(MigrationState(source_object_id=o.id, status="Not Started"))
    db.commit()
    db.close()


def _wave_map(data):
    return {o["name"]: w["wave"] for w in data["waves"] for o in w["objects"]}


class TestDataFlowWaves:
    """Whoever writes a table migrates before whoever reads it."""

    def test_reader_after_the_procedure_that_writes_its_table(self):
        _add_objects(("V_SALES", "view", [], [], ["DW.FACT_SALES"]))
        data = client.get("/api/waves").json()
        waves = _wave_map(data)
        assert waves["V_SALES"] > waves["SP_LOAD_SALES"] > waves["FACT_SALES"]
        assert data["cycles"] == []

    def test_procedure_reading_another_ones_output_comes_after_it(self):
        _add_objects(("SP_REPORT", "procedure", [], ["DW.RPT"], ["FACT_SALES"]))
        waves = _wave_map(client.get("/api/waves").json())
        assert waves["SP_REPORT"] > waves["SP_LOAD_SALES"]

    def test_unqualified_and_qualified_names_match(self):
        _add_objects(("V_PLAIN", "view", [], [], ["fact_sales"]))
        waves = _wave_map(client.get("/api/waves").json())
        assert waves["V_PLAIN"] > waves["SP_LOAD_SALES"]

    def test_view_target_is_not_a_write(self):
        # a view's target_tables never makes it a writer
        _add_objects(("V_A", "view", [], ["DW.T_VIEWOUT"], []),
                     ("V_B", "view", [], [], ["DW.T_VIEWOUT"]))
        data = client.get("/api/waves").json()
        assert data["cycles"] == []
        assert "V_B" in _wave_map(data)

    def test_data_flow_loop_is_not_a_cycle(self):
        # P1 writes X and reads Y, P2 writes Y and reads X: data loop only
        _add_objects(("P1", "procedure", [], ["DW.X"], ["DW.Y"]),
                     ("P2", "procedure", [], ["DW.Y"], ["DW.X"]))
        data = client.get("/api/waves").json()
        waves = _wave_map(data)
        assert data["cycles"] == []
        assert "P1" in waves and "P2" in waves

    def test_data_flow_against_a_call_keeps_the_call_order(self):
        # CALLER calls WORKER, and WORKER reads what CALLER writes:
        # the call wins, no cycle is reported
        _add_objects(("WORKER", "procedure", [], [], ["DW.STAGE_OUT"]),
                     ("CALLER", "procedure", ["WORKER"], ["DW.STAGE_OUT"], []))
        data = client.get("/api/waves").json()
        waves = _wave_map(data)
        assert data["cycles"] == []
        assert waves["CALLER"] > waves["WORKER"]

    def test_self_read_is_ignored(self):
        _add_objects(("P_SELF", "procedure", [], ["DW.LOG"], ["DW.LOG"]))
        data = client.get("/api/waves").json()
        assert data["cycles"] == []
        assert "P_SELF" in _wave_map(data)

    def test_call_cycle_still_reported_alongside_data_flow(self):
        _add_objects(("CA", "procedure", ["CB"], ["DW.CX"], []),
                     ("CB", "procedure", ["CA"], [], ["DW.CX"]),
                     ("V_CX", "view", [], [], ["DW.CX"]))
        data = client.get("/api/waves").json()
        # objects blocked behind a cycle are listed with it (as before)
        assert set(data["cycles"]) == {"CA", "CB", "V_CX"}

    def test_wave_objects_do_not_expose_internal_fields(self):
        for w in client.get("/api/waves").json()["waves"]:
            for o in w["objects"]:
                assert not {"refs", "writes", "reads"} & set(o)


class TestMigrationWavesCycles:

    def test_cycle_detection(self):
        db = TestSession()
        db.query(MigrationState).delete()
        db.query(SourceObject).delete()
        db.commit()

        a = SourceObject(
            name="A", object_type="procedure", category="Transformation",
            reason="test", loc=1, calls='["B"]', called_by=1,
            target_tables="[]", dependencies="[]", source_hash="c1",
        )
        b = SourceObject(
            name="B", object_type="procedure", category="Transformation",
            reason="test", loc=1, calls='["A"]', called_by=1,
            target_tables="[]", dependencies="[]", source_hash="c2",
        )
        db.add_all([a, b])
        db.flush()
        for obj in [a, b]:
            db.add(MigrationState(source_object_id=obj.id, status="Not Started"))
        db.commit()
        db.close()

        r = client.get("/api/waves")
        data = r.json()
        assert set(data["cycles"]) == {"A", "B"}


class TestObjectHistory:

    def test_history_empty(self):
        r = client.get("/api/objects/SP_LOAD_SALES/history")
        assert r.status_code == 200
        assert r.json() == []

    def test_history_after_status_change(self):
        client.patch(
            "/api/objects/SP_LOAD_SALES/status",
            json={"status": "In Progress", "user": "rafael"},
        )
        r = client.get("/api/objects/SP_LOAD_SALES/history")
        assert r.status_code == 200
        data = r.json()
        assert len(data) == 1
        assert data[0]["action"] == "status_change"
        assert data[0]["new_state"] == "In Progress"
        assert data[0]["user"] == "rafael"

    def test_history_multiple_changes(self):
        client.patch("/api/objects/SP_LOAD_SALES/status", json={"status": "In Progress"})
        client.patch("/api/objects/SP_LOAD_SALES/status", json={"status": "Migrated"})
        r = client.get("/api/objects/SP_LOAD_SALES/history")
        data = r.json()
        assert len(data) == 2
        assert data[0]["new_state"] == "Migrated"
        assert data[1]["new_state"] == "In Progress"

    def test_history_404(self):
        r = client.get("/api/objects/NONEXISTENT/history")
        assert r.status_code == 404

    def test_history_has_timestamp(self):
        client.patch("/api/objects/SP_LOAD_SALES/status", json={"status": "Blocked"})
        r = client.get("/api/objects/SP_LOAD_SALES/history")
        data = r.json()
        assert data[0]["timestamp"] is not None

    def test_history_timestamp_is_utc_aware(self):
        """SQLite stores UTC; without an offset browsers would show it as local time."""
        from datetime import datetime, timezone
        client.patch("/api/objects/SP_LOAD_SALES/status", json={"status": "Blocked"})
        ts = datetime.fromisoformat(client.get("/api/objects/SP_LOAD_SALES/history").json()[0]["timestamp"])
        assert ts.utcoffset().total_seconds() == 0
        assert abs((datetime.now(timezone.utc) - ts).total_seconds()) < 120


class TestLanguageLegacyInAPI:

    def test_list_includes_language(self):
        r = client.get("/api/objects")
        data = r.json()
        js = next(o for o in data if o["name"] == "SP_JS_PROC")
        assert js["language"] == "javascript"
        assert js["has_dynamic_sql"] is True

    def test_list_includes_legacy_flags(self):
        r = client.get("/api/objects")
        data = r.json()
        legacy = next(o for o in data if o["name"] == "SP_JUNK_OLD")
        assert legacy["is_legacy"] is True
        assert "JUNK" in legacy["legacy_reason"]

    def test_list_includes_references_legacy(self):
        r = client.get("/api/objects")
        data = r.json()
        checker = next(o for o in data if o["name"] == "SP_CHECKER")
        assert checker["references_legacy"] is True
        assert checker["is_legacy"] is False

    def test_detail_includes_parse_method(self):
        r = client.get("/api/objects/SP_JS_PROC")
        data = r.json()
        assert data["parse_method"] == "js_tokenizer"
        assert data["language"] == "javascript"

    def test_sql_proc_language(self):
        r = client.get("/api/objects/SP_LOAD_SALES")
        data = r.json()
        assert data["language"] == "sql"
        assert data["parse_method"] == "ast"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])


def test_same_status_again_adds_no_history_entry():
    client.patch("/api/objects/SP_LOAD_SALES/status", json={"status": "In Progress"})
    again = client.patch("/api/objects/SP_LOAD_SALES/status", json={"status": "In Progress", "notes": "still going"})
    assert again.status_code == 200 and again.json()["changed"] is False
    history = client.get("/api/objects/SP_LOAD_SALES/history").json()
    assert [h["new_state"] for h in history].count("In Progress") == 1
    assert not [h for h in history if h["old_state"] == h["new_state"]]
