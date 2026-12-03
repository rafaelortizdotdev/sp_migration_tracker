"""
Login, logout, current user and user management (administrators only).
"""
import asyncio
import re
from typing import List, Optional

from urllib.parse import parse_qs

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from backend import auth
from backend.database import get_db
from backend.models import User

router = APIRouter()
pages = APIRouter()

USERNAME_RE = re.compile(r"^[A-Za-z0-9._-]{3,50}$")
MIN_PASSWORD = 8


# ---- pages ------------------------------------------------------------------------
def _templates(request: Request):
    return request.app.state.templates


@pages.get("/login", response_class=HTMLResponse, include_in_schema=False)
async def login_page(request: Request, next: str = "/"):
    return _templates(request).TemplateResponse(
        request, "login.html", {"next": auth.safe_next(next), "error": None, "usuario": ""})


@pages.post("/login", response_class=HTMLResponse, include_in_schema=False)
async def login(request: Request, db: Session = Depends(get_db)):
    # application/x-www-form-urlencoded, parsed with the standard library
    form = parse_qs((await request.body())[:10_000].decode("utf-8", "replace"))
    usuario = form.get("usuario", [""])[0]
    contrasena = form.get("contrasena", [""])[0]
    next = form.get("next", ["/"])[0]
    auth.ensure_admin(db)
    user = auth.authenticate(usuario, contrasena, db)
    if user is None:
        await asyncio.sleep(0.5)  # slows down password guessing
        return _templates(request).TemplateResponse(
            request, "login.html",
            {"next": auth.safe_next(next), "error": "Usuario o contraseña incorrectos.", "usuario": usuario},
            status_code=401)
    response = RedirectResponse(auth.safe_next(next), status_code=303)
    response.set_cookie(auth.SESSION_COOKIE, auth.make_session(user), max_age=auth.SESSION_SECONDS,
                        httponly=True, samesite="strict", path="/")
    return response


@pages.post("/logout", include_in_schema=False)
async def logout():
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie(auth.SESSION_COOKIE, path="/")
    return response


# ---- API ----------------------------------------------------------------------------
class UserOut(BaseModel):
    username: str
    role: str


class UserCreate(BaseModel):
    username: str
    password: str
    role: str


class UserUpdate(BaseModel):
    role: Optional[str] = None
    password: Optional[str] = None


def _check_role(role: str):
    if role not in auth.ROLES:
        raise HTTPException(status_code=422, detail="Rol no válido: use lector, editor o administrador.")


def _check_password(password: str):
    if len(password or "") < MIN_PASSWORD:
        raise HTTPException(status_code=422, detail=f"La contraseña debe tener al menos {MIN_PASSWORD} caracteres.")


def _admins(db) -> int:
    return db.query(User).filter(User.role == "administrador").count()


@router.get("/me", summary="Usuario actual y su rol")
async def me(request: Request):
    return {"username": auth.current_user(request), "role": auth.current_role(request),
            "roles": list(auth.ROLES)}


@router.get("/users", response_model=List[UserOut], summary="Listar usuarios",
            dependencies=[Depends(auth.require("administrador"))])
async def list_users(db: Session = Depends(get_db)):
    return [{"username": u.username, "role": u.role} for u in db.query(User).order_by(User.username)]


@router.post("/users", response_model=UserOut, status_code=201, summary="Crear un usuario",
             dependencies=[Depends(auth.require("administrador"))])
async def create_user(body: UserCreate, db: Session = Depends(get_db)):
    username = body.username.strip()
    if not USERNAME_RE.match(username):
        raise HTTPException(status_code=422, detail="Usuario no válido: de 3 a 50 caracteres (letras, números, . _ -).")
    _check_role(body.role)
    _check_password(body.password)
    if db.query(User).filter(User.username == username).first():
        raise HTTPException(status_code=409, detail=f"Ya existe el usuario {username}.")
    user = User(username=username, password_hash=auth.hash_password(body.password), role=body.role)
    db.add(user)
    db.commit()
    return {"username": user.username, "role": user.role}


@router.patch("/users/{username}", response_model=UserOut, summary="Cambiar el rol o la contraseña de un usuario",
              dependencies=[Depends(auth.require("administrador"))])
async def update_user(username: str, body: UserUpdate, db: Session = Depends(get_db)):
    user = db.query(User).filter(User.username == username).first()
    if not user:
        raise HTTPException(status_code=404, detail="Usuario no encontrado")
    if body.role is not None:
        _check_role(body.role)
        if user.role == "administrador" and body.role != "administrador" and _admins(db) == 1:
            raise HTTPException(status_code=400, detail="Debe quedar al menos un administrador.")
        user.role = body.role
    if body.password is not None:
        _check_password(body.password)
        user.password_hash = auth.hash_password(body.password)
    db.commit()
    return {"username": user.username, "role": user.role}


@router.delete("/users/{username}", summary="Eliminar un usuario",
               dependencies=[Depends(auth.require("administrador"))])
async def delete_user(username: str, request: Request, db: Session = Depends(get_db)):
    user = db.query(User).filter(User.username == username).first()
    if not user:
        raise HTTPException(status_code=404, detail="Usuario no encontrado")
    if username == auth.current_user(request):
        raise HTTPException(status_code=400, detail="No puede eliminar su propio usuario.")
    if user.role == "administrador" and _admins(db) == 1:
        raise HTTPException(status_code=400, detail="Debe quedar al menos un administrador.")
    db.delete(user)
    db.commit()
    return {"deleted": username}
