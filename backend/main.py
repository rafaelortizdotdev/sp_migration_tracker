"""
Migration Tracker — FastAPI backend serving API + dashboard.
"""
from fastapi import FastAPI, Request
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from fastapi.responses import HTMLResponse
from fastapi.openapi.docs import get_swagger_ui_html
from contextlib import asynccontextmanager
import os

from backend import auth
from backend.database import engine, Base, SessionLocal
from backend.routes import sps, virtual_nodes, users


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

base_dir = os.path.dirname(__file__)

static_path = os.path.join(base_dir, "frontend", "static")
if os.path.exists(static_path):
    app.mount("/static", StaticFiles(directory=static_path), name="static")

templates = Jinja2Templates(directory=os.path.join(base_dir, "frontend", "templates"))
app.state.templates = templates

app.include_router(sps.router, prefix="/api", tags=["Objetos"])
app.include_router(virtual_nodes.router, prefix="/api", tags=["Nodos virtuales"])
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
