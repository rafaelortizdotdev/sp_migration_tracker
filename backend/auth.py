"""
Users, roles and login.

Roles (each includes the previous one):
  lector         sees everything, changes nothing
  editor         + changes migration status, splits/unsplits, creates objects
  administrador  + deletes objects and manages users

Browsers log in at /login and get a signed session cookie; API clients may send
HTTP Basic credentials instead. Only /health and /login are public.

The first administrator comes from TRACKER_USER (default "admin") and
TRACKER_PASSWORD; without a password a random one is generated on first start,
kept in data/credenciales.txt and printed to the console.
"""
import base64
import binascii
import hashlib
import hmac
import os
import secrets
import time
from typing import Optional, Tuple

from fastapi import HTTPException, Request
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse, RedirectResponse

ROLES = ("lector", "editor", "administrador")
RANK = {r: i for i, r in enumerate(ROLES)}
ROLE_LABEL = {"lector": "Lector", "editor": "Editor", "administrador": "Administrador"}

PUBLIC_PATHS = {"/health", "/login"}
DEFAULT_USER = "admin"
SESSION_COOKIE = "sesion"
SESSION_SECONDS = 12 * 3600
_DATA_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")
CREDENTIALS_FILE = os.path.join(_DATA_DIR, "credenciales.txt")
SECRET_FILE = os.path.join(_DATA_DIR, "clave_sesion.txt")
PBKDF2_ROUNDS = 200_000

# Tests that are not about authentication switch it off in code (never via env):
# every request then acts as an administrator.
DISABLED = False

_cached: Optional[Tuple[str, str, str]] = None   # first admin: (user, password, source)
_secret: Optional[bytes] = None


# ---- passwords ----------------------------------------------------------------
def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode(), PBKDF2_ROUNDS).hex()
    return f"pbkdf2_sha256${PBKDF2_ROUNDS}${salt}${digest}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, rounds, salt, digest = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        candidate = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode(), int(rounds)).hex()
    except (ValueError, AttributeError):
        return False
    return hmac.compare_digest(candidate, digest)


# ---- first administrator --------------------------------------------------------
def _read_password_file(path: str) -> Optional[str]:
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                key, sep, value = line.partition(":")
                if sep and key.strip().lower() in ("contraseña", "contrasena"):
                    return value.strip() or None
    except OSError:
        return None
    return None


def credentials() -> Tuple[str, str, str]:
    """The first administrator: (user, password, source), source 'env' or the file path."""
    global _cached
    if _cached is None:
        user = os.getenv("TRACKER_USER", "").strip() or DEFAULT_USER
        password = os.getenv("TRACKER_PASSWORD", "")
        if password:
            _cached = (user, password, "env")
        else:
            password = _read_password_file(CREDENTIALS_FILE)
            if not password:
                password = secrets.token_urlsafe(12)
                os.makedirs(os.path.dirname(CREDENTIALS_FILE), exist_ok=True)
                with open(CREDENTIALS_FILE, "w", encoding="utf-8") as f:
                    f.write("Administrador inicial del Seguimiento de Migración\n"
                            f"Usuario: {user}\nContraseña: {password}\n"
                            "Los demás usuarios y roles se gestionan en la pestaña Usuarios.\n")
            _cached = (user, password, CREDENTIALS_FILE)
    return _cached


def reset_cache() -> None:
    global _cached, _secret
    _cached = None
    _secret = None


def ensure_admin(db) -> None:
    """Create the first administrator when there are no users yet."""
    from backend.models import User
    if db.query(User).count():
        return
    user, password, _ = credentials()
    db.add(User(username=user, password_hash=hash_password(password), role="administrador"))
    db.commit()


def announce(db=None) -> None:
    """Tell whoever starts the server how to log in."""
    if DISABLED:
        return
    from backend.models import User
    if db is not None and db.query(User).count() > 1:
        print("Acceso: inicie sesión con su usuario (gestión de usuarios en la pestaña Usuarios)", flush=True)
        return
    user, password, source = credentials()
    if source == "env":
        print(f"Acceso: usuario '{user}', contraseña definida en TRACKER_PASSWORD", flush=True)
    else:
        print(f"Acceso: usuario '{user}', contraseña '{password}' (guardada en {source})", flush=True)


# ---- sessions -----------------------------------------------------------------------
def _session_secret() -> bytes:
    global _secret
    if _secret is None:
        env = os.getenv("TRACKER_SECRET", "")
        if env:
            _secret = env.encode()
        else:
            value = None
            try:
                with open(SECRET_FILE, encoding="utf-8") as f:
                    value = f.read().strip() or None
            except OSError:
                pass
            if not value:
                value = secrets.token_hex(32)
                os.makedirs(os.path.dirname(SECRET_FILE), exist_ok=True)
                with open(SECRET_FILE, "w", encoding="utf-8") as f:
                    f.write(value)
            _secret = value.encode()
    return _secret


def _sign(payload: str, password_hash: str) -> str:
    # The password hash is part of the signature: changing a password or deleting
    # the user ends that user's sessions.
    return hmac.new(_session_secret(), f"{payload}|{password_hash}".encode(), hashlib.sha256).hexdigest()


def make_session(user) -> str:
    payload = f"{user.username}|{int(time.time()) + SESSION_SECONDS}"
    token = base64.urlsafe_b64encode(payload.encode()).decode().rstrip("=")
    return f"{token}.{_sign(payload, user.password_hash)}"


def read_session(token: str, db):
    from backend.models import User
    try:
        body, sig = token.rsplit(".", 1)
        payload = base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)).decode()
        username, expires = payload.rsplit("|", 1)
        if int(expires) < time.time():
            return None
    except (ValueError, binascii.Error, UnicodeDecodeError):
        return None
    user = db.query(User).filter(User.username == username).first()
    if user and hmac.compare_digest(sig, _sign(payload, user.password_hash)):
        return user
    return None


def check_basic(header: Optional[str], db):
    from backend.models import User
    if not header or not header.lower().startswith("basic "):
        return None
    try:
        decoded = base64.b64decode(header[6:].strip(), validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError, ValueError):
        return None
    username, sep, password = decoded.partition(":")
    if not sep:
        return None
    user = db.query(User).filter(User.username == username).first()
    if user and verify_password(password, user.password_hash):
        return user
    return None


def authenticate(username: str, password: str, db):
    from backend.models import User
    user = db.query(User).filter(User.username == (username or "").strip()).first()
    if user and verify_password(password or "", user.password_hash):
        return user
    verify_password(password or "", hash_password("x"))  # same cost whether or not the user exists
    return None


# ---- request handling -------------------------------------------------------------
def _open_db(app):
    from backend.database import get_db
    gen = app.dependency_overrides.get(get_db, get_db)()
    return next(gen), gen


def _wants_page(request) -> bool:
    path = request.url.path
    return request.method == "GET" and not path.startswith("/api/") and path != "/openapi.json"


class AuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        request.state.user = None
        request.state.role = None
        if DISABLED:
            request.state.role = "administrador"
            return await call_next(request)
        if request.url.path in PUBLIC_PATHS:
            return await call_next(request)
        db, gen = _open_db(request.app)
        try:
            ensure_admin(db)
            user = None
            token = request.cookies.get(SESSION_COOKIE)
            if token:
                user = read_session(token, db)
            if user is None:
                user = check_basic(request.headers.get("authorization"), db)
            if user is not None:
                request.state.user, request.state.role = user.username, user.role
        finally:
            gen.close()
        if request.state.user is None:
            if _wants_page(request):
                target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
                from urllib.parse import quote
                return RedirectResponse(f"/login?next={quote(target)}", status_code=303)
            return JSONResponse({"detail": "Se requiere iniciar sesión"}, status_code=401)
        return await call_next(request)


def current_user(request) -> Optional[str]:
    return getattr(request.state, "user", None)


def current_role(request) -> Optional[str]:
    return getattr(request.state, "role", None)


def require(role: str):
    """FastAPI dependency: the logged-in user needs at least `role`."""
    def check(request: Request):
        have = current_role(request)
        if have is None or RANK.get(have, -1) < RANK[role]:
            raise HTTPException(
                status_code=403,
                detail=f"Su rol ({ROLE_LABEL.get(have, 'sin rol')}) no permite esta acción; "
                       f"se requiere {ROLE_LABEL[role]}.")
    return check


def safe_next(target: Optional[str]) -> str:
    """Only same-site paths after login (no open redirect)."""
    if not target or not target.startswith("/") or target.startswith("//") or "\\" in target:
        return "/"
    return target
