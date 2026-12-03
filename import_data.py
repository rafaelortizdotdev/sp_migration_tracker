"""
Import script — load Snowflake objects (procedures, views, tables) into the database.

Accepts:
  - a folder of .sql files, or one .sql file (for example a whole database script):
    python import_data.py ruta/a/carpeta
  - JSON, multi-object format: [{name, object_type, ddl, schema_name?}, ...]
  - JSON, legacy SP format: [{sp_name, ddl, status}, ...]
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from backend.database import SessionLocal, engine, Base
from backend.models import SourceObject, MigrationState
from backend.services.analyzer import SQLAnalyzer
from backend.services.inventory import import_records
from backend.services.sql_files import SqlReadError, read_path


class ImportFileError(ValueError):
    """The input file is not a JSON array of object records."""


def load_records(json_path: str) -> list:
    try:
        with open(json_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except json.JSONDecodeError as e:
        raise ImportFileError(f"{json_path} no es un JSON válido (línea {e.lineno}, columna {e.colno}: {e.msg})")
    except UnicodeDecodeError:
        raise ImportFileError(f"{json_path} no es un archivo de texto UTF-8")
    if not isinstance(data, list) or not all(isinstance(item, dict) for item in data):
        raise ImportFileError(f"{json_path} debe contener un arreglo JSON de objetos")
    return data


def import_from_json(json_path: str):
    data = load_records(json_path)
    Base.metadata.create_all(bind=engine)

    print(f"Se leyeron {len(data)} registros de {json_path}")

    # Detect format
    is_legacy = any("sp_name" in item for item in data[:5])

    if is_legacy:
        _import_legacy_sps(data)
    else:
        _import_multi_object(data)


def _import_legacy_sps(data: list):
    """Import legacy SP-only JSON format."""
    all_names = [sp.get("sp_name", "") for sp in data if sp.get("status") == "SUCCESS"]

    # Build call graph for called_by counts
    sp_calls = {}
    for sp in data:
        if sp.get("status") != "SUCCESS":
            continue
        name = sp.get("sp_name", "")
        ddl = sp.get("ddl", "") or ""
        sp_calls[name] = SQLAnalyzer.extract_calls(ddl, all_names)

    called_by = {n: 0 for n in all_names}
    for caller, callees in sp_calls.items():
        for callee in callees:
            if callee in called_by:
                called_by[callee] += 1

    db = SessionLocal()
    imported = skipped = 0

    try:
        for sp in data:
            name = sp.get("sp_name", "Unknown")
            if sp.get("status") != "SUCCESS":
                skipped += 1
                continue
            if db.query(SourceObject).filter(SourceObject.name == name, SourceObject.object_type == "procedure").first():
                skipped += 1
                continue

            ddl = sp.get("ddl", "") or ""
            analysis = SQLAnalyzer.analyze_procedure(name, ddl, all_names, called_by.get(name, 0))

            obj = SourceObject(
                name=analysis["name"],
                object_type="procedure",
                schema_name=analysis.get("schema_name", ""),
                ddl=analysis["ddl"],
                category=analysis["category"],
                reason=analysis["reason"],
                loc=analysis["loc"],
                calls=json.dumps(analysis["calls"]),
                called_by=analysis["called_by"],
                target_tables=json.dumps(analysis["target_tables"]),
                dependencies=json.dumps(analysis["dependencies"]),
                source_hash=analysis["source_hash"],
                language=analysis.get("language"),
                has_dynamic_sql=analysis.get("has_dynamic_sql", False),
                parse_method=analysis.get("parse_method"),
                is_legacy=analysis.get("is_legacy", False),
                legacy_reason=analysis.get("legacy_reason"),
                references_legacy=analysis.get("references_legacy", False),
            )
            db.add(obj)
            db.flush()
            db.add(MigrationState(source_object_id=obj.id, status="Not Started"))
            imported += 1

        db.commit()
        print(f"\n[OK] Importados {imported} procedimientos, omitidos {skipped}")
    except Exception as e:
        db.rollback()
        print(f"\n[ERROR] {e}")
        raise
    finally:
        db.close()


def _import_multi_object(data: list):
    """Import multi-object format: procedures, views, tables (schema-aware)."""
    db = SessionLocal()
    try:
        report = import_records(db, data)
    except Exception as e:
        db.rollback()
        print(f"\n[ERROR] {e}")
        raise
    finally:
        db.close()
    print_report(report)
    return report


def print_report(report: dict, sql: dict = None) -> None:
    t = report["by_type"]
    print(f"\n[OK] Importados: {t.get('procedure', 0)} procedimientos, {t.get('view', 0)} vistas, "
          f"{t.get('table', 0)} tablas")
    schemas = {k or "(sin esquema)": v for k, v in report["by_schema"].items()}
    if len(schemas) > 1 or (schemas and "(sin esquema)" not in schemas):
        print("     Por esquema: " + ", ".join(f"{k} {v}" for k, v in schemas.items()))
    print(f"     Omitidos (ya existían): {len(report['existing'])}")
    if report.get("conflicts"):
        print("     [AVISO] No importados, ya hay un objeto de otro tipo con el mismo esquema y nombre: "
              + ", ".join(report["conflicts"][:10]) + (" ..." if len(report["conflicts"]) > 10 else ""))
    if report["duplicates"]:
        print(f"     Repetidos en la entrada (se conservó el primero): {', '.join(report['duplicates'][:10])}"
              + (" ..." if len(report["duplicates"]) > 10 else ""))
    if report["renamed"]:
        print(f"     Nombres repetidos en varios esquemas, guardados con su esquema: "
              f"{', '.join(report['renamed'][:10])}" + (" ..." if len(report["renamed"]) > 10 else ""))
    if report["invalid"]:
        print(f"     Registros no válidos (sin nombre o tipo): {report['invalid']}")
    if sql:
        print(f"     Archivos leídos: {sql['files']}; sentencias: {sql['statements']}")
        if sql["not_included"]:
            print("     Tipos no incluidos: " + ", ".join(f"{v} {k}" for k, v in sql["not_included"].items()))
        if sql["other_statements"]:
            print(f"     Otras sentencias (GRANT, INSERT, ALTER, ...) no importadas: {sql['other_statements']}")
        for w in sql["warnings"]:
            print(f"     [AVISO] {w}")


def import_sql(path: str):
    """Import a .sql file or every .sql file under a folder."""
    try:
        records, sql_report = read_path(path)
    except SqlReadError as e:
        raise ImportFileError(str(e))
    Base.metadata.create_all(bind=engine)
    print(f"Se leyeron {sql_report.files} archivos SQL de {path}: {len(records)} objetos")
    db = SessionLocal()
    try:
        report = import_records(db, records)
    finally:
        db.close()
    print_report(report, sql_report.as_dict())
    return report


if __name__ == "__main__":
    path = sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(__file__), "data", "lab_dataset.json")
    if not os.path.exists(path):
        print(f"[ERROR] No se encontró el archivo: {path}")
        sys.exit(1)
    try:
        if os.path.isdir(path) or path.lower().endswith(".sql"):
            import_sql(path)
        else:
            import_from_json(path)
    except ImportFileError as e:
        print(f"[ERROR] {e}")
        sys.exit(1)
