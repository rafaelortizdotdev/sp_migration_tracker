"""
Create, import and delete inventory objects.

Adding or removing an object changes other objects' analysis (who calls whom,
how many callers a procedure has, which objects reference legacy ones), so
after every change the whole inventory is re-analyzed exactly as the importer
does. Migration status, split state and history are kept.

Objects are identified by schema and name (see names.py): the same name may
exist in several schemas, and those objects are stored as SCHEMA.NAME.
"""
import json
import re
from collections import Counter, defaultdict
from typing import Iterable, Optional

from sqlalchemy.orm import Session

from backend.models import ChangeLog, MigrationState, SourceObject, VirtualNode
from backend.services.analyzer import SQLAnalyzer
from backend.services.names import NameResolver, bare_name, schema_key, split_ref

OBJECT_TYPES = ("procedure", "view", "table")
NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]*$")
MAX_DDL = 2_000_000


class InventoryError(ValueError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _analyze(obj: SourceObject, procs: NameResolver, called_by: int) -> dict:
    ddl = obj.ddl or ""
    if obj.object_type == "procedure":
        return SQLAnalyzer.analyze_procedure(obj.name, ddl, procs, called_by, obj.schema_name or "")
    if obj.object_type == "view":
        return SQLAnalyzer.analyze_view(obj.name, ddl, obj.schema_name or "")
    return SQLAnalyzer.analyze_table(obj.name, ddl, obj.schema_name or "")


def reanalyze_all(db: Session) -> None:
    """Re-run the importer's analysis over every object, in place."""
    objects = db.query(SourceObject).all()
    procs = [o for o in objects if o.object_type == "procedure"]
    proc_resolver = NameResolver((p.name, p.schema_name) for p in procs)
    called_by = {p.name: 0 for p in procs}
    for p in procs:
        for callee in SQLAnalyzer.extract_calls(p.ddl or "", proc_resolver, p.schema_name or ""):
            if callee in called_by:
                called_by[callee] += 1

    for o in objects:
        a = _analyze(o, proc_resolver, called_by.get(o.name, 0))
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

    legacy = {o.name for o in objects if o.is_legacy}
    if legacy:
        resolver = NameResolver((o.name, o.schema_name) for o in objects)
        for o in objects:
            if o.is_legacy:
                continue
            refs = json.loads(o.dependencies) + json.loads(o.calls) + json.loads(o.target_tables)
            o.references_legacy = any(resolver.resolve(r, o.schema_name) in legacy for r in refs)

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


# ---- naming -----------------------------------------------------------------------------
def _identity(name: str, schema_name: str) -> tuple:
    return schema_key(schema_name), split_ref(name)[-1]


def plan_names(db: Session, records: list) -> tuple:
    """Decide the stored name of each new record.

    records: dicts with object_type, name (bare), schema_name, ddl.
    Returns (accepted, skipped, renames). Accepted records gain "stored_name"; skipped
    ones gain "skip_reason": "exists" (same schema, name and type already stored),
    "duplicate" (repeated in the input) or "conflict" (the schema and name belong to an
    object of another type). renames: (id, old stored name, new stored name).
    A name that exists in more than one schema (counting existing objects) is stored
    as SCHEMA.NAME; existing objects keep their stored names.
    """
    existing = db.query(SourceObject.id, SourceObject.name, SourceObject.schema_name,
                        SourceObject.object_type).all()
    taken = {n.upper() for (n,) in db.query(VirtualNode.name).all()}
    taken |= {n.upper() for _, n, _, _ in existing}
    known = {}
    for _, n, s, t in existing:
        known.setdefault(_identity(bare_name(n, s), s), t)

    schemas_of = defaultdict(set)
    for _, n, s, _ in existing:
        k, b = _identity(bare_name(n, s), s)
        schemas_of[b].add(k)
    seen, accepted, skipped = {}, [], []
    for r in records:
        ident = _identity(r["name"], r.get("schema_name", ""))
        if ident in known:
            same = known[ident] == r.get("object_type")
            skipped.append({**r, "skip_reason": "exists" if same else "conflict"})
        elif ident in seen:
            same = seen[ident] == r.get("object_type")
            skipped.append({**r, "skip_reason": "duplicate" if same else "conflict"})
        else:
            seen[ident] = r.get("object_type")
            schemas_of[ident[1]].add(ident[0])
            accepted.append(r)
    # Existing objects whose name now exists in another schema become SCHEMA.NAME too,
    # so a plain name is only ever stored when it is unique.
    renames = []
    for oid, n, s, _ in existing:
        key, bare = _identity(bare_name(n, s), s)
        if key and len(schemas_of[bare]) > 1 and split_ref(n) != [key, bare]:
            new = f"{key}.{bare_name(n, s)}"
            if new.upper() not in taken:
                renames.append((oid, n, new))
                taken.discard(n.upper())
                taken.add(new.upper())
    for r in accepted:
        key, bare = _identity(r["name"], r.get("schema_name", ""))
        stored = r["name"]
        if len(schemas_of[bare]) > 1 and key:
            stored = f"{key}.{r['name']}"
        if stored.upper() in taken:  # e.g. the name of a virtual node
            skipped.append({**r, "skip_reason": "conflict"})
            continue
        taken.add(stored.upper())
        r["stored_name"] = stored
    accepted = [r for r in accepted if "stored_name" in r]
    return accepted, skipped, renames


def _apply_renames(db: Session, renames: list, user: Optional[str]) -> None:
    for oid, old, new in renames:
        obj = db.get(SourceObject, oid)
        obj.name = new
        # virtual nodes of a split object carry its name (X_ORCH, X_LOGIC)
        for vn in db.query(VirtualNode).filter(VirtualNode.parent_object_id == oid).all():
            if vn.name.startswith(old + "_"):
                vn.name = new + vn.name[len(old):]
        db.add(ChangeLog(action="rename", entity_type="source_object", entity_id=obj.id,
                         old_state=old, new_state=new, user=user))
    db.flush()


def _add(db: Session, r: dict, user: Optional[str], source: str) -> SourceObject:
    obj = SourceObject(name=r["stored_name"], object_type=r["object_type"], schema_name=r.get("schema_name", ""),
                       ddl=r.get("ddl", "") or "", category="Unknown", reason="", loc=0, calls="[]",
                       called_by=0, target_tables="[]", dependencies="[]", source_hash="")
    db.add(obj)
    db.flush()
    db.add(MigrationState(source_object_id=obj.id, status="Not Started", updated_by=user))
    obj._log_source = source
    return obj


def _log_creations(db: Session, objs: Iterable[SourceObject], user: Optional[str]) -> None:
    for obj in objs:
        db.add(ChangeLog(action="create", entity_type="source_object", entity_id=obj.id, old_state=None,
                         new_state=json.dumps({"object_type": obj.object_type, "category": obj.category,
                                               "source": getattr(obj, "_log_source", "app")}),
                         user=user))


# ---- create one object (dashboard) ---------------------------------------------------------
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

    record = {"object_type": object_type, "name": name, "schema_name": schema_name, "ddl": ddl}
    accepted, _, renames = plan_names(db, [record])
    if not accepted or _clashes_without_schema(db, name, schema_name):
        where = f" en el esquema {schema_name}" if schema_name else ""
        raise InventoryError(f"Ya existe un objeto llamado {name}{where}.", 409)
    _apply_renames(db, renames, user)
    obj = _add(db, accepted[0], user, "app")
    reanalyze_all(db)
    _log_creations(db, [obj], user)
    db.commit()
    db.refresh(obj)
    return obj


def _clashes_without_schema(db: Session, name: str, schema_name: str) -> bool:
    """A name without a schema cannot be told apart from the same name in any schema."""
    bare = name.upper()
    rows = db.query(SourceObject.name, SourceObject.schema_name).all()
    same = [(n, s) for n, s in rows if split_ref(bare_name(n, s))[-1] == bare]
    return bool(same) and (not schema_name or any(not schema_key(s) for _, s in same))


# ---- import many objects (CLI and dashboard) -------------------------------------------------
def import_records(db: Session, records: list, user: Optional[str] = None, dry_run: bool = False) -> dict:
    """Add records, re-analyze once and report. With dry_run nothing is written."""
    clean = []
    invalid = 0
    for r in records:
        t = r.get("object_type")
        n = (r.get("name") or "").strip()
        if t not in OBJECT_TYPES or not n or len(n) > 255 or len(r.get("ddl") or "") > MAX_DDL:
            invalid += 1
            continue
        schema = (r.get("schema_name") or "").strip()
        if not schema and "." in n:  # "DW.VENTAS" given as the name
            schema, n = n.rsplit(".", 1)
        clean.append({"object_type": t, "name": n, "schema_name": schema, "ddl": r.get("ddl") or ""})
    accepted, skipped, renames = plan_names(db, clean)
    _apply_renames(db, renames, user)
    objs = [_add(db, r, user, "import") for r in accepted]
    renamed = sorted([r["stored_name"] for r in accepted if r["stored_name"] != r["name"]]
                     + [new for _, _, new in renames])
    if objs or renames:
        reanalyze_all(db)
        _log_creations(db, objs, user)

    by_type = Counter(o.object_type for o in objs)
    by_schema = Counter(schema_key(o.schema_name) or "" for o in objs)
    by_category = Counter(o.category for o in objs)
    report = {
        "imported": len(objs),
        "by_type": dict(by_type),
        "by_schema": dict(sorted(by_schema.items())),
        "by_category": dict(by_category),
        "renamed": renamed,
        "existing": sorted(_label(r) for r in skipped if r["skip_reason"] == "exists"),
        "duplicates": sorted(_label(r) for r in skipped if r["skip_reason"] == "duplicate"),
        "conflicts": sorted(f"{_label(r)} ({TYPE_ES.get(r['object_type'], r['object_type'])})"
                            for r in skipped if r["skip_reason"] == "conflict"),
        "invalid": invalid,
        "dry_run": dry_run,
    }
    if dry_run:
        db.rollback()
    else:
        db.commit()
    return report


TYPE_ES = {"procedure": "procedimiento", "view": "vista", "table": "tabla"}


def _label(r: dict) -> str:
    key = schema_key(r.get("schema_name"))
    return f"{key}.{r['name']}" if key else r["name"]


# ---- delete --------------------------------------------------------------------------------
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
                                           "schema_name": obj.schema_name or "", "category": obj.category}),
                     new_state=None, user=user))
    db.delete(obj)
    db.flush()
    reanalyze_all(db)
    db.commit()
    return {"deleted": name, "virtual_nodes_removed": [vn.name for vn in vns]}
