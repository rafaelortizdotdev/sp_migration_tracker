"""
Migration Tracker — FastAPI backend serving API + dashboard.
"""
from fastapi import FastAPI, Request
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.openapi.docs import get_swagger_ui_html
from contextlib import asynccontextmanager
import os

from backend import auth
from backend.database import engine, Base, SessionLocal
from backend.routes import importacion, sps, virtual_nodes, users


@asynccontextmanager
async def lifespan(app: FastAPI):
    Base.metadata.create_all(bind=engine)
    if not auth.DISABLED:
        db = SessionLocal()
        try:
            auth.ensure_admin(db)
            auth.announce(db)
        finally:
            db.close()
    yield


app = FastAPI(
    title="Seguimiento de Migración",
    description="Planificación y seguimiento de la migración de objetos de Snowflake hacia Apache Airflow y dbt",
    version="1.0.0",
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
)

app.add_middleware(auth.AuthMiddleware)


def _validation_message(err: dict) -> str:
    """One Spanish phrase per FastAPI/Pydantic validation error."""
    loc = [str(p) for p in err.get("loc", ()) if p not in ("body", "query", "path")]
    field = ".".join(p for p in loc if not p.isdigit())
    kind = err.get("type", "")
    if kind == "json_invalid":
        return "el cuerpo no es un JSON válido"
    if kind == "missing":
        return f"falta el campo «{field}»" if field else "falta el cuerpo de la petición (JSON)"
    if not field:
        return "el cuerpo de la petición debe ser un objeto JSON"
    if kind.endswith("_type") or kind.endswith("_parsing"):
        return f"el campo «{field}» tiene un tipo no válido"
    return f"el campo «{field}» no es válido"


@app.exception_handler(RequestValidationError)
async def validation_error(request: Request, exc: RequestValidationError):
    messages = list(dict.fromkeys(_validation_message(e) for e in exc.errors()))
    return JSONResponse(status_code=422, content={"detail": "Datos no válidos: " + "; ".join(messages) + "."})

base_dir = os.path.dirname(__file__)

static_path = os.path.join(base_dir, "frontend", "static")
if os.path.exists(static_path):
    app.mount("/static", StaticFiles(directory=static_path), name="static")

templates = Jinja2Templates(directory=os.path.join(base_dir, "frontend", "templates"))
app.state.templates = templates

app.include_router(sps.router, prefix="/api", tags=["Objetos"])
app.include_router(virtual_nodes.router, prefix="/api", tags=["Nodos virtuales"])
app.include_router(importacion.router, prefix="/api", tags=["Importación"])
app.include_router(users.router, prefix="/api", tags=["Usuarios"])
app.include_router(users.pages)


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
async def dashboard(request: Request):
    return templates.TemplateResponse(request, "dashboard.html")


@app.get("/docs", include_in_schema=False)
async def swagger_ui():
    return get_swagger_ui_html(
        openapi_url=app.openapi_url,
        title=f"{app.title} — API",
        swagger_js_url="/static/vendor/swagger-ui-bundle.js",
        swagger_css_url="/static/vendor/swagger-ui.css",
        swagger_favicon_url="data:,",
    )


@app.get("/health", summary="Estado del servicio")
async def health_check():
    return {"status": "healthy"}
