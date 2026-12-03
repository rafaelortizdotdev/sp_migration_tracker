"""
Users, roles and login: session cookie for browsers, HTTP Basic for API clients.
Roles: lector (read only) < editor (status, split, create) < administrador (+ delete, users).
"""
import base64
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from fastapi.testclient import TestClient

from backend import auth
from backend.database import Base
from backend.main import app
from backend.models import ChangeLog, MigrationState, SourceObject, User, VirtualNode
from tests.conftest import TestSession, engine


def _basic(user, password):
    return {"Authorization": "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()}


ANA = _basic("ana", "clave-segura")          # administrador (first admin, from env)
EVA = _basic("eva", "editora-123")           # editor
LEO = _basic("leo", "lector-123")            # lector


@pytest.fixture(autouse=True)
def auth_on(monkeypatch, tmp_path):
    monkeypatch.setattr(auth, "DISABLED", False)
    monkeypatch.setattr(auth, "CREDENTIALS_FILE", str(tmp_path / "credenciales.txt"))
    monkeypatch.setattr(auth, "SECRET_FILE", str(tmp_path / "clave_sesion.txt"))
    monkeypatch.setenv("TRACKER_USER", "ana")
    monkeypatch.setenv("TRACKER_PASSWORD", "clave-segura")
    monkeypatch.delenv("TRACKER_SECRET", raising=False)
    auth.reset_cache()
    Base.metadata.create_all(bind=engine)
    db = TestSession()
    for model in (ChangeLog, VirtualNode, MigrationState, SourceObject, User):
        db.query(model).delete()
    callee = SourceObject(name="SP_C", object_type="procedure", category="Transformation", reason="t", loc=1,
                          calls="[]", called_by=1, target_tables='["DW.T"]', dependencies="[]", source_hash="c",
                          ddl="CREATE PROCEDURE SP_C() AS $$ INSERT INTO DW.T SELECT 1; $$;")
    hybrid = SourceObject(name="SP_H", object_type="procedure", category="Hybrid", reason="t", loc=2,
                          calls='["SP_C"]', called_by=0, target_tables='["DW.T"]', dependencies="[]",
                          source_hash="h",
                          ddl="CREATE PROCEDURE SP_H() AS $$ CALL SP_C();\nINSERT INTO DW.T SELECT 1; $$;")
    db.add_all([callee, hybrid])
    db.flush()
    for o in (callee, hybrid):
        db.add(MigrationState(source_object_id=o.id, status="Not Started"))
    db.commit()
    auth.ensure_admin(db)  # ana, from TRACKER_USER/TRACKER_PASSWORD
    db.add(User(username="eva", password_hash=auth.hash_password("editora-123"), role="editor"))
    db.add(User(username="leo", password_hash=auth.hash_password("lector-123"), role="lector"))
    db.commit()
    db.close()
    yield
    auth.reset_cache()


def _client():
    return TestClient(app, follow_redirects=False)


def _login(c, user, password, next_="/"):
    return c.post("/login", data={"usuario": user, "contrasena": password, "next": next_})


# ---- who gets in ---------------------------------------------------------------------
@pytest.mark.parametrize("path", ["/", "/docs", "/static/vendor/d3.v7.min.js"])
def test_pages_send_anonymous_visitors_to_login(path):
    r = _client().get(path)
    assert r.status_code == 303
    assert r.headers["location"].startswith("/login?next=")


@pytest.mark.parametrize("path", ["/api/objects", "/api/stats", "/api/waves", "/api/me", "/openapi.json",
                                  "/api/objects/SP_H/history", "/api/users"])
def test_api_needs_login(path):
    r = _client().get(path)
    assert r.status_code == 401
    assert r.json() == {"detail": "Se requiere iniciar sesión"}
    assert "www-authenticate" not in r.headers  # no browser password pop-up
    assert _client().get(path, headers=ANA).status_code == 200


def test_health_and_login_page_are_public():
    c = _client()
    assert c.get("/health").status_code == 200
    page = c.get("/login")
    assert page.status_code == 200 and 'lang="es"' in page.text and "Iniciar sesión" in page.text


def test_login_logout_cycle():
    c = _client()
    bad = _login(c, "ana", "otra")
    assert bad.status_code == 401 and "Usuario o contraseña incorrectos." in bad.text
    assert auth.SESSION_COOKIE not in c.cookies
    ok = _login(c, "ana", "clave-segura", "/?x=1")
    assert ok.status_code == 303 and ok.headers["location"] == "/?x=1"
    cookie = ok.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie
    assert c.get("/").status_code == 200
    assert c.get("/api/me").json()["role"] == "administrador"
    out = c.post("/logout")
    assert out.status_code == 303 and out.headers["location"] == "/login"
    c.cookies.clear()
    assert c.get("/").status_code == 303


@pytest.mark.parametrize("target", ["//evil.example", "https://evil.example", "/\\evil.example", "", "javascript:x"])
def test_login_never_redirects_off_site(target):
    r = _login(_client(), "ana", "clave-segura", target)
    assert r.headers["location"] == "/"


def test_unknown_user_is_rejected_like_a_wrong_password():
    r = _login(_client(), "nadie", "clave-segura")
    assert r.status_code == 401 and "Usuario o contraseña incorrectos." in r.text


def test_tampered_or_expired_session_is_rejected(monkeypatch):
    c = _client()
    _login(c, "leo", "lector-123")
    token = c.cookies[auth.SESSION_COOKIE]
    body, sig = token.rsplit(".", 1)
    forged = base64.urlsafe_b64encode(b"ana|9999999999").decode().rstrip("=") + "." + sig
    for bad in (forged, token[:-2] + "00", "basura", ""):
        assert _client().get("/api/me", cookies={auth.SESSION_COOKIE: bad}).status_code == 401
    monkeypatch.setattr(auth, "SESSION_SECONDS", -10)
    c2 = _client()
    _login(c2, "leo", "lector-123")
    assert c2.get("/api/me").status_code == 401


def test_changing_a_password_ends_that_users_sessions():
    c = _client()
    _login(c, "leo", "lector-123")
    assert c.get("/api/me").status_code == 200
    r = _client().patch("/api/users/leo", json={"password": "nueva-clave-1"}, headers=ANA)
    assert r.status_code == 200
    assert c.get("/api/me").status_code == 401
    assert _client().get("/api/me", headers=_basic("leo", "nueva-clave-1")).status_code == 200


@pytest.mark.parametrize("header", [
    _basic("ana", "otra"), _basic("otro", "clave-segura"), _basic("ana", ""), _basic("ANA", "clave-segura"),
    {"Authorization": "Basic %%%"}, {"Authorization": "Basic " + base64.b64encode(b"sin-dos-puntos").decode()},
    {"Authorization": "Bearer clave-segura"}, {"Authorization": "Basic " + base64.b64encode(b"\xff:x").decode()},
])
def test_wrong_or_malformed_basic_credentials(header):
    assert _client().get("/api/objects", headers=header).status_code == 401


def test_passwords_are_stored_hashed():
    _client().get("/api/me", headers=ANA)  # creates the first admin
    db = TestSession()
    stored = {u.username: u.password_hash for u in db.query(User)}
    db.close()
    assert all(h.startswith("pbkdf2_sha256$") for h in stored.values())
    assert "clave-segura" not in "".join(stored.values())
    assert auth.verify_password("clave-segura", stored["ana"])
    assert not auth.verify_password("clave-segura", "texto-plano")


# ---- roles ------------------------------------------------------------------------------
def _matrix(headers):
    c = _client()
    return {
        "read": c.get("/api/objects", headers=headers).status_code,
        "status": c.patch("/api/objects/SP_C/status", json={"status": "Migrated"}, headers=headers).status_code,
        "split": c.post("/api/nodes/SP_H/split", json={}, headers=headers).status_code,
        "create": c.post("/api/objects", json={"object_type": "table", "name": "T_NUEVA"},
                         headers=headers).status_code,
        "delete": c.delete("/api/objects/SP_C", headers=headers).status_code,
        "users": c.get("/api/users", headers=headers).status_code,
    }


def test_lector_only_reads():
    assert _matrix(LEO) == {"read": 200, "status": 403, "split": 403, "create": 403, "delete": 403, "users": 403}


def test_editor_changes_but_does_not_delete_or_manage_users():
    assert _matrix(EVA) == {"read": 200, "status": 200, "split": 200, "create": 201, "delete": 403, "users": 403}


def test_administrador_can_do_everything():
    assert _matrix(ANA) == {"read": 200, "status": 200, "split": 200, "create": 201, "delete": 200, "users": 200}


def test_forbidden_actions_explain_the_role_in_spanish():
    r = _client().patch("/api/objects/SP_C/status", json={"status": "Migrated"}, headers=LEO)
    assert r.json()["detail"] == "Su rol (Lector) no permite esta acción; se requiere Editor."
    db = TestSession()
    assert db.query(ChangeLog).count() == 0  # nothing happened
    db.close()


def test_me_reports_user_and_role():
    assert _client().get("/api/me", headers=EVA).json() == {
        "username": "eva", "role": "editor", "roles": ["lector", "editor", "administrador"]}


def test_history_records_the_logged_in_user():
    c = _client()
    c.patch("/api/objects/SP_C/status", json={"status": "Migrated", "user": "otro"}, headers=EVA)
    c.post("/api/nodes/SP_H/split", json={"user": "dashboard"}, headers=EVA)
    users = {h["user"] for n in ("SP_C", "SP_H") for h in c.get(f"/api/objects/{n}/history", headers=EVA).json()}
    assert users == {"eva"}


# ---- user management ------------------------------------------------------------------------
def test_admin_creates_lists_updates_and_deletes_users():
    c = _client()
    r = c.post("/api/users", json={"username": "nuevo.user", "password": "12345678", "role": "lector"}, headers=ANA)
    assert r.status_code == 201
    assert c.get("/api/me", headers=_basic("nuevo.user", "12345678")).json()["role"] == "lector"
    assert c.patch("/api/users/nuevo.user", json={"role": "editor"}, headers=ANA).json()["role"] == "editor"
    names = [u["username"] for u in c.get("/api/users", headers=ANA).json()]
    assert names == ["ana", "eva", "leo", "nuevo.user"]
    assert c.delete("/api/users/nuevo.user", headers=ANA).status_code == 200
    assert c.get("/api/me", headers=_basic("nuevo.user", "12345678")).status_code == 401


@pytest.mark.parametrize("body,detail", [
    ({"username": "ab", "password": "12345678", "role": "lector"}, "Usuario no válido"),
    ({"username": "con espacio", "password": "12345678", "role": "lector"}, "Usuario no válido"),
    ({"username": "nuevo", "password": "corta", "role": "lector"}, "al menos 8 caracteres"),
    ({"username": "nuevo", "password": "12345678", "role": "jefe"}, "Rol no válido"),
])
def test_user_validation(body, detail):
    r = _client().post("/api/users", json=body, headers=ANA)
    assert r.status_code == 422 and detail in r.json()["detail"]


def test_duplicate_user_is_rejected():
    r = _client().post("/api/users", json={"username": "eva", "password": "12345678", "role": "lector"}, headers=ANA)
    assert r.status_code == 409


def test_there_is_always_an_administrator():
    c = _client()
    assert c.delete("/api/users/ana", headers=ANA).json()["detail"] == "No puede eliminar su propio usuario."
    r = c.patch("/api/users/ana", json={"role": "editor"}, headers=ANA)
    assert r.status_code == 400 and "al menos un administrador" in r.json()["detail"]
    c.patch("/api/users/eva", json={"role": "administrador"}, headers=ANA)
    assert c.patch("/api/users/ana", json={"role": "editor"}, headers=ANA).status_code == 200
    assert c.delete("/api/users/eva", headers=_basic("eva", "editora-123")).status_code == 400  # herself


def test_unknown_user_404():
    assert _client().patch("/api/users/nadie", json={"role": "lector"}, headers=ANA).status_code == 404
    assert _client().delete("/api/users/nadie", headers=ANA).status_code == 404


# ---- first administrator -----------------------------------------------------------------------
def _no_users():
    db = TestSession()
    db.query(User).delete()
    db.commit()
    db.close()


def test_without_password_a_random_admin_password_is_generated(monkeypatch, capsys):
    monkeypatch.delenv("TRACKER_PASSWORD")
    auth.reset_cache()
    _no_users()
    user, password, source = auth.credentials()
    assert source == auth.CREDENTIALS_FILE and len(password) >= 12
    assert f"Contraseña: {password}" in open(auth.CREDENTIALS_FILE, encoding="utf-8").read()
    assert _client().get("/api/me", headers=_basic("ana", password)).json()["role"] == "administrador"
    auth.announce()
    assert password in capsys.readouterr().out


def test_env_password_is_never_printed(capsys):
    auth.announce()
    out = capsys.readouterr().out
    assert "TRACKER_PASSWORD" in out and "clave-segura" not in out


def test_first_admin_is_created_only_once(monkeypatch):
    _no_users()
    assert _client().get("/api/me", headers=ANA).json()["role"] == "administrador"  # created on demand
    monkeypatch.setenv("TRACKER_PASSWORD", "otra-clave-9")
    auth.reset_cache()
    assert _client().get("/api/me", headers=_basic("ana", "otra-clave-9")).status_code == 401
    assert _client().get("/api/me", headers=ANA).status_code == 200


def test_password_with_colons_and_accents(monkeypatch):
    c = _client()
    c.post("/api/users", json={"username": "ñandu", "password": "x", "role": "lector"}, headers=ANA)  # invalid name
    c.post("/api/users", json={"username": "maria", "password": "año:2026:ñ", "role": "lector"}, headers=ANA)
    assert c.get("/api/me", headers=_basic("maria", "año:2026:ñ")).status_code == 200
    assert c.get("/api/me", headers=_basic("maria", "año")).status_code == 401


def test_sql_import_needs_editor():
    body = {"files": [{"name": "a.sql", "content": "CREATE TABLE DW.T_ROL (X INT);"}], "dry_run": True}
    assert _client().post("/api/import", json=body, headers=LEO).status_code == 403
    assert _client().post("/api/import", json=body, headers=EVA).json()["result"]["imported"] == 1
    assert _client().post("/api/import", json=body).status_code == 401
