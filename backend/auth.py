"""
Simple authentication: HTTP Basic over the whole application.

Credentials come from TRACKER_USER (default "admin") and TRACKER_PASSWORD.
Without TRACKER_PASSWORD, a random password is generated on first start and
kept in data/credenciales.txt next to the default database, so the app is
never left open by accident. Only /health is public.
"""
import base64
import binascii
import logging
import os
import secrets
from typing import Optional, Tuple

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse

logger = logging.getLogger(__name__)

PUBLIC_PATHS = {"/health"}
DEFAULT_USER = "admin"
CREDENTIALS_FILE = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "credenciales.txt")

# Tests that are not about authentication switch it off in code (never via env).
DISABLED = False

_cached: Optional[Tuple[str, str, str]] = None  # (user, password, source)


def _read_file(path: str) -> Optional[str]:
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                if line.lower().startswith("contraseña:") or line.lower().startswith("contrasena:"):
                    value = line.split(":", 1)[1].strip()
                    return value or None
    except OSError:
        return None
    return None


def credentials() -> Tuple[str, str, str]:
    """(user, password, source) — source is 'env' or the credentials file path."""
    global _cached
    if _cached is None:
        user = os.getenv("TRACKER_USER", "").strip() or DEFAULT_USER
        password = os.getenv("TRACKER_PASSWORD", "")
        if password:
            _cached = (user, password, "env")
        else:
            password = _read_file(CREDENTIALS_FILE)
            if not password:
                password = secrets.token_urlsafe(12)
                os.makedirs(os.path.dirname(CREDENTIALS_FILE), exist_ok=True)
                with open(CREDENTIALS_FILE, "w", encoding="utf-8") as f:
                    f.write("Credenciales de acceso al Seguimiento de Migración\n"
                            f"Usuario: {user}\nContraseña: {password}\n"
                            "Para usar otras, defina TRACKER_USER y TRACKER_PASSWORD "
                            "o edite la contraseña en este archivo.\n")
            _cached = (user, password, CREDENTIALS_FILE)
    return _cached


def reset_cache() -> None:
    global _cached
    _cached = None


def announce() -> None:
    """Tell whoever starts the server how to log in."""
    if DISABLED:
        return
    user, password, source = credentials()
    if source == "env":
        print(f"Acceso: usuario '{user}', contraseña definida en TRACKER_PASSWORD", flush=True)
    else:
        print(f"Acceso: usuario '{user}', contraseña '{password}' (guardada en {source})", flush=True)


def check(header: Optional[str]) -> Optional[str]:
    """The user name if the Authorization header holds valid credentials."""
    if not header or not header.lower().startswith("basic "):
        return None
    try:
        decoded = base64.b64decode(header[6:].strip(), validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError, ValueError):
        return None
    given_user, sep, given_password = decoded.partition(":")
    if not sep:
        return None
    user, password, _ = credentials()
    ok_user = secrets.compare_digest(given_user.encode(), user.encode())
    ok_password = secrets.compare_digest(given_password.encode(), password.encode())
    return user if ok_user and ok_password else None


class BasicAuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        request.state.user = None
        if DISABLED or request.url.path in PUBLIC_PATHS:
            return await call_next(request)
        user = check(request.headers.get("authorization"))
        if user is None:
            return JSONResponse(
                {"detail": "Se requiere autenticación"},
                status_code=401,
                headers={"WWW-Authenticate": 'Basic realm="Seguimiento de Migracion", charset="UTF-8"'},
            )
        request.state.user = user
        return await call_next(request)


def current_user(request) -> Optional[str]:
    return getattr(request.state, "user", None)
