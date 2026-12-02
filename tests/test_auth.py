"""
Authentication: HTTP Basic over the whole application (only /health is public).
"""
import base64
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from fastapi.testclient import TestClient

from backend import auth
from backend.database import Base
from backend.main import app
from backend.models import ChangeLog, MigrationState, SourceObject
from tests.conftest import TestSession, engine

client = TestClient(app)


def _basic(user, password):
    return {"Authorization": "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()}


@pytest.fixture(autouse=True)
def auth_on(monkeypatch, tmp_path):
    monkeypatch.setattr(auth, "DISABLED", False)
    monkeypatch.setattr(auth, "CREDENTIALS_FILE", str(tmp_path / "credenciales.txt"))
    monkeypatch.setenv("TRACKER_USER", "ana")
    monkeypatch.setenv("TRACKER_PASSWORD", "clave-segura")
    auth.reset_cache()
    Base.metadata.create_all(bind=engine)
    db = TestSession()
    db.query(ChangeLog).delete()
    db.query(MigrationState).delete()
    db.query(SourceObject).delete()
    hybrid = SourceObject(name="SP_H", object_type="procedure", category="Hybrid", reason="t", loc=2,
                          calls='["SP_C"]', called_by=0, target_tables='["DW.T"]', dependencies="[]",
                          source_hash="h", ddl="CALL SP_C();\nINSERT INTO DW.T SELECT 1;")
    db.add(hybrid)
    db.flush()
    db.add(MigrationState(source_object_id=hybrid.id, status="Not Started"))
    db.commit()
    db.close()
    yield
    auth.reset_cache()


OK = _basic("ana", "clave-segura")
PROTECTED = ["/", "/api/objects", "/api/stats", "/api/waves", "/docs", "/openapi.json",
             "/static/vendor/d3.v7.min.js", "/api/objects/SP_H/history"]


@pytest.mark.parametrize("path", PROTECTED)
def test_everything_but_health_needs_login(path):
    r = client.get(path)
    assert r.status_code == 401
    assert r.headers["www-authenticate"].startswith("Basic ")
    assert r.json() == {"detail": "Se requiere autenticación"}
    assert client.get(path, headers=OK).status_code == 200


def test_health_is_public():
    assert client.get("/health").status_code == 200


def test_writes_need_login_too():
    assert client.patch("/api/objects/SP_H/status", json={"status": "Migrated"}).status_code == 401
    assert client.post("/api/nodes/SP_H/split", json={}).status_code == 401
    db = TestSession()
    assert db.query(ChangeLog).count() == 0
    db.close()


@pytest.mark.parametrize("header", [
    _basic("ana", "otra"), _basic("otro", "clave-segura"), _basic("ana", ""), _basic("", "clave-segura"),
    _basic("ana", "clave-segura ") , _basic("ANA", "clave-segura"),
    {"Authorization": "Basic %%%no-base64"}, {"Authorization": "Basic " + base64.b64encode(b"sin-dos-puntos").decode()},
    {"Authorization": "Bearer clave-segura"}, {"Authorization": "Basic " + base64.b64encode(b"\xff\xfe:x").decode()},
])
def test_wrong_or_malformed_credentials_are_rejected(header):
    assert client.get("/api/objects", headers=header).status_code == 401


def test_password_may_contain_colons_and_accents(monkeypatch):
    monkeypatch.setenv("TRACKER_PASSWORD", "año:2026:ñ")
    auth.reset_cache()
    assert client.get("/api/objects", headers=_basic("ana", "año:2026:ñ")).status_code == 200
    assert client.get("/api/objects", headers=_basic("ana", "año")).status_code == 401


def test_default_user_is_admin(monkeypatch):
    monkeypatch.delenv("TRACKER_USER")
    auth.reset_cache()
    assert client.get("/api/objects", headers=_basic("admin", "clave-segura")).status_code == 200


def test_without_password_a_random_one_is_generated_and_kept(monkeypatch, capsys):
    monkeypatch.delenv("TRACKER_PASSWORD")
    auth.reset_cache()
    user, password, source = auth.credentials()
    assert source == auth.CREDENTIALS_FILE and len(password) >= 12
    text = open(auth.CREDENTIALS_FILE, encoding="utf-8").read()
    assert f"Contraseña: {password}" in text
    assert client.get("/api/objects", headers=_basic("ana", password)).status_code == 200
    auth.reset_cache()  # a restart reuses the saved password
    assert auth.credentials()[1] == password
    auth.announce()
    assert password in capsys.readouterr().out


def test_edited_credentials_file_is_respected(monkeypatch):
    monkeypatch.delenv("TRACKER_PASSWORD")
    with open(auth.CREDENTIALS_FILE, "w", encoding="utf-8") as f:
        f.write("Usuario: ana\nContraseña: mi-clave\n")
    auth.reset_cache()
    assert client.get("/api/objects", headers=_basic("ana", "mi-clave")).status_code == 200


def test_password_from_env_is_never_printed(capsys):
    auth.announce()
    out = capsys.readouterr().out
    assert "TRACKER_PASSWORD" in out and "clave-segura" not in out


def test_history_records_the_logged_in_user():
    client.patch("/api/objects/SP_H/status", json={"status": "Migrated", "user": "cualquiera"}, headers=OK)
    client.post("/api/nodes/SP_H/split", json={"user": "dashboard"}, headers=OK)
    history = client.get("/api/objects/SP_H/history", headers=OK).json()
    assert {h["user"] for h in history} == {"ana"}
