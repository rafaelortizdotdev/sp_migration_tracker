"""
Create and delete inventory objects from the application.

Adding or removing an object changes other objects' analysis (who calls whom,
how many callers a procedure has, which objects reference legacy ones), so
after every change the whole inventory is re-analyzed exactly as the importer
does. Migration status, split state and history are kept.
"""
import json
import re
from typing import Optional

from sqlalchemy.orm import Session

from backend.models import ChangeLog, MigrationState, SourceObject, VirtualNode
from backend.services.analyzer import SQLAnalyzer

OBJECT_TYPES = ("procedure", "view", "table")
NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]*$")
MAX_DDL = 2_000_000


class InventoryError(ValueError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _analyze(obj: SourceObject, proc_names: list, called_by: int) -> dict:
    ddl = obj.ddl or ""
    if obj.object_type == "procedure":
        return SQLAnalyzer.analyze_procedure(obj.name, ddl, proc_names, called_by, obj.schema_name or "")
    if obj.object_type == "view":
        return SQLAnalyzer.analyze_view(obj.name, ddl, obj.schema_name or "")
    return SQLAnalyzer.analyze_table(obj.name, ddl, obj.schema_name or "")


def reanalyze_all(db: Session) -> None:
    """Re-run the importer's analysis over every object, in place."""
    objects = db.query(SourceObject).all()
    procs = [o for o in objects if o.object_type == "procedure"]
    proc_names = [p.name for p in procs]
    called_by = {n: 0 for n in proc_names}
    for p in procs:
        for callee in SQLAnalyzer.extract_calls(p.ddl or "", proc_names):
            if callee in called_by:
                called_by[callee] += 1

    for o in objects:
        a = _analyze(o, proc_names, called_by.get(o.name, 0))
        o.category, o.reason, o.loc = a["category"], a["reason"], a["loc"]
        o.calls = json.dumps(a.get("calls", []))
        o.called_by = a.get("called_by", 0)
        o.target_tables = json.dumps(a.get("target_tables", []))
        o.dependencies = json.dumps(a.get("dependencies", []))
        o.source_hash = a.get("source_hash", "")
        o.language = a.get("language")
        o.has_dynamic_sql = a.get("has_dynamic_sql", False)
        o.parse_method = a.get("parse_method")
        o.is_legacy = a.get("is_legacy", False)
        o.legacy_reason = a.get("legacy_reason")
        o.references_legacy = False

    legacy = {o.name.upper() for o in objects if o.is_legacy}
    for o in objects:
        if o.is_legacy or not legacy:
            continue
        refs = json.loads(o.dependencies) + json.loads(o.calls) + json.loads(o.target_tables)
        o.references_legacy = any(r.split(".")[-1].strip('"').upper() in legacy for r in refs)

    # split procedures: their virtual nodes inherit the parent's current calls/targets
    by_id = {o.id: o for o in objects}
    for vn in db.query(VirtualNode).all():
        parent = by_id.get(vn.parent_object_id)
        if not parent:
            continue
        if vn.node_type == "orchestrator":
            vn.inherited_calls = parent.calls
        else:
            vn.inherited_tables = parent.target_tables


def create_object(db: Session, object_type: str, name: str, schema_name: Optional[str],
                  ddl: Optional[str], user: Optional[str]) -> SourceObject:
    name = (name or "").strip()
    schema_name = (schema_name or "").strip()
    ddl = ddl or ""
    if object_type not in OBJECT_TYPES:
        raise InventoryError("El tipo debe ser procedure, view o table.", 422)
    if not NAME_RE.match(name) or len(name) > 255:
        raise InventoryError("Nombre no válido: use letras, números, _ o $, sin espacios, comenzando con letra o _.", 422)
    if schema_name and (len(schema_name) > 255 or not all(NAME_RE.match(p) for p in schema_name.split("."))):
        raise InventoryError("Esquema no válido: use nombres separados por punto, por ejemplo LAB_DB.DW.", 422)
    if object_type in ("procedure", "view") and not ddl.strip():
        raise InventoryError("Los procedimientos y las vistas necesitan su código de definición (DDL).", 422)
    if len(ddl) > MAX_DDL:
        raise InventoryError("El código de definición supera los 2 MB.", 422)
    upper = name.upper()
    taken = {n.upper() for (n,) in db.query(SourceObject.name).all()}
    taken |= {n.upper() for (n,) in db.query(VirtualNode.name).all()}
    if upper in taken:
        raise InventoryError(f"Ya existe un objeto llamado {name}.", 409)

    obj = SourceObject(name=name, object_type=object_type, schema_name=schema_name, ddl=ddl,
                       category="Unknown", reason="", loc=0, calls="[]", called_by=0,
                       target_tables="[]", dependencies="[]", source_hash="")
    db.add(obj)
    db.flush()
    db.add(MigrationState(source_object_id=obj.id, status="Not Started", updated_by=user))
    reanalyze_all(db)
    db.add(ChangeLog(action="create", entity_type="source_object", entity_id=obj.id,
                     old_state=None, new_state=json.dumps({"object_type": object_type, "category": obj.category}),
                     user=user))
    db.commit()
    db.refresh(obj)
    return obj


def delete_object(db: Session, name: str, user: Optional[str]) -> dict:
    obj = db.query(SourceObject).filter(SourceObject.name == name).first()
    if not obj:
        if db.query(VirtualNode).filter(VirtualNode.name == name).first():
            raise InventoryError("Los nodos virtuales no se eliminan: revierta la división del objeto original.", 400)
        raise InventoryError("Objeto no encontrado", 404)
    vns = db.query(VirtualNode).filter(VirtualNode.parent_object_id == obj.id).all()
    for vn in vns:
        db.delete(vn)
    db.query(MigrationState).filter(MigrationState.source_object_id == obj.id).delete()
    # SQLite may hand this id to the next object created: keep the deleted object's
    # history as an audit trail, but under its own entity type so it never attaches to it.
    db.query(ChangeLog).filter(ChangeLog.entity_type == "source_object", ChangeLog.entity_id == obj.id) \
        .update({ChangeLog.entity_type: "deleted_object"}, synchronize_session=False)
    db.add(ChangeLog(action="delete", entity_type="deleted_object", entity_id=obj.id,
                     old_state=json.dumps({"name": obj.name, "object_type": obj.object_type,
                                           "category": obj.category}),
                     new_state=None, user=user))
    db.delete(obj)
    db.flush()
    reanalyze_all(db)
    db.commit()
    return {"deleted": name, "virtual_nodes_removed": [vn.name for vn in vns]}
