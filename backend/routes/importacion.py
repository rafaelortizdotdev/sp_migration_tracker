"""
Importing SQL scripts from the dashboard: the browser reads the chosen .sql files
(or a whole folder) and sends their text; the server parses them exactly like
`python import_data.py <carpeta>` does.
"""
from typing import List

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy.orm import Session

from backend.auth import current_user, require
from backend.database import get_db
from backend.services.inventory import import_records
from backend.services.sql_files import read_uploaded

router = APIRouter()

MAX_FILES = 2000
MAX_TOTAL = 20_000_000  # characters across all files


class SqlFile(BaseModel):
    name: str
    content: str


class ImportRequest(BaseModel):
    files: List[SqlFile]
    dry_run: bool = False


@router.post("/import", summary="Importar scripts SQL (archivos o una carpeta)",
             description="Lee sentencias CREATE PROCEDURE / VIEW / TABLE con su esquema (nombre calificado o "
                         "USE SCHEMA). Con dry_run=true solo muestra lo que se importaría. Rol mínimo: editor.",
             dependencies=[Depends(require("editor"))])
async def import_sql(body: ImportRequest, http: Request, db: Session = Depends(get_db)):
    files = [f for f in body.files if f.name.lower().endswith(".sql")]
    if not files:
        raise HTTPException(status_code=422, detail="No se recibió ningún archivo .sql.")
    if len(files) > MAX_FILES:
        raise HTTPException(status_code=413, detail=f"Demasiados archivos: el máximo es {MAX_FILES}.")
    if sum(len(f.content) for f in files) > MAX_TOTAL:
        raise HTTPException(status_code=413, detail="Los archivos superan los 20 MB en total.")
    records, sql_report = read_uploaded({"name": f.name, "content": f.content} for f in files)
    try:
        result = import_records(db, records, current_user(http), dry_run=body.dry_run)
    except Exception:
        db.rollback()
        raise
    return {"sql": sql_report.as_dict(), "result": result,
            "ignored_files": sorted(f.name for f in body.files if not f.name.lower().endswith(".sql"))}
