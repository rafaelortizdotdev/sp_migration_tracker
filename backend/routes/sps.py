"""
Source Object API Routes — procedures, views, and tables.
"""
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.orm import Session
from typing import List, Optional
from pydantic import BaseModel, ConfigDict
import json
import re
from datetime import datetime, timezone

from backend.database import get_db
from backend.services.analyzer import SQLAnalyzer
from backend.auth import current_user, require
from backend.services.inventory import InventoryError, create_object, delete_object
from backend.services.names import NameResolver, schema_key
from collections import defaultdict, deque
from backend.models import SourceObject, MigrationState, VirtualNode, ChangeLog


router = APIRouter()


class ObjectResponse(BaseModel):
    name: str
    object_type: str
    schema_name: Optional[str] = None
    category: str
    reason: str
    loc: int
    calls: List[str]
    called_by: int
    target_tables: List[str]
    dependencies: List[str]
    migration_status: str
    is_virtual: bool = False
    parent_name: Optional[str] = None
    language: Optional[str] = None
    has_dynamic_sql: bool = False
    parse_method: Optional[str] = None
    is_legacy: bool = False
    legacy_reason: Optional[str] = None
    references_legacy: bool = False

    model_config = ConfigDict(from_attributes=True)


class ObjectDetailResponse(ObjectResponse):
    ddl: str


VALID_STATUSES = {"Not Started", "In Progress", "Migrated", "Blocked", "Deprecated"}


class StatusUpdate(BaseModel):
    status: str
    notes: Optional[str] = None
    user: Optional[str] = None


class StatsResponse(BaseModel):
    total: int
    by_type: dict
    by_category: dict
    by_status: dict
    by_schema: dict = {}


def _utc_iso(ts: Optional[datetime]) -> Optional[str]:
    """SQLite stores CURRENT_TIMESTAMP as naive UTC; mark it so browsers convert to local time."""
    if ts is None:
        return None
    return (ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)).isoformat()


def _json_load(val: Optional[str]) -> list:
    if not val:
        return []
    try:
        return json.loads(val)
    except (json.JSONDecodeError, TypeError):
        return []


def _obj_to_dict(obj: SourceObject, status_val: str, include_deps: bool = False) -> dict:
    d = {
        "name": obj.name,
        "object_type": obj.object_type,
        "schema_name": obj.schema_name or "",
        "category": obj.category or "Unknown",
        "reason": obj.reason or "",
        "loc": obj.loc or 0,
        "calls": _json_load(obj.calls),
        "called_by": obj.called_by or 0,
        "target_tables": _json_load(obj.target_tables),
        "dependencies": _json_load(obj.dependencies) if include_deps else [],
        "migration_status": status_val,
        "is_virtual": False,
        "parent_name": None,
        "language": obj.language,
        "has_dynamic_sql": obj.has_dynamic_sql or False,
        "parse_method": obj.parse_method,
        "is_legacy": obj.is_legacy or False,
        "legacy_reason": obj.legacy_reason or "",
        "references_legacy": obj.references_legacy or False,
    }
    if include_deps:
        d["ddl"] = obj.ddl or ""
    return d


def _hidden_ids(db: Session) -> set:
    return {s.source_object_id for s in db.query(MigrationState).filter(MigrationState.is_hidden == True).all()}


def _virtual_rows(db: Session) -> list:
    return db.query(VirtualNode, SourceObject).join(
        SourceObject, VirtualNode.parent_object_id == SourceObject.id
    ).all()


_is_call_line = SQLAnalyzer.is_call_line  # code CALLs only: not CALLER, not text in messages


class _Targets:
    """Resolves references to the nodes shown in the graph and waves: inventory objects,
    with a split procedure replaced by its orchestrator node."""

    def __init__(self, db: Session, vns: list):
        self.resolver = NameResolver(db.query(SourceObject.name, SourceObject.schema_name).all())
        self.redirects = {parent.name: vn.name for vn, parent in vns if vn.node_type == "orchestrator"}

    def get(self, ref: str, from_schema: Optional[str], allowed) -> Optional[str]:
        name = self.resolver.resolve(ref, from_schema)
        name = self.redirects.get(name, name)
        return name if name in allowed else None

    def key(self, ref: str, from_schema: Optional[str]) -> str:
        return self.resolver.key(ref, from_schema)


_VN_KIND = {"orchestrator": "orquestador", "logic": "de lógica"}


def _virtual_detail(db: Session, name: str) -> Optional[dict]:
    row = db.query(VirtualNode, SourceObject).join(
        SourceObject, VirtualNode.parent_object_id == SourceObject.id
    ).filter(VirtualNode.name == name).first()
    if not row:
        return None
    vn, parent = row
    lines = (parent.ddl or "").split("\n")
    if vn.node_type == "orchestrator":
        body = [l for l in lines if _is_call_line(l)]
        deps: list = []
    else:
        body = [l for l in lines if not _is_call_line(l)]
        deps = _json_load(parent.dependencies)
    header = f"-- Nodo virtual {_VN_KIND.get(vn.node_type, vn.node_type)} dividido de {parent.name}\n"
    return {
        "name": vn.name,
        "object_type": parent.object_type,
        "schema_name": parent.schema_name or "",
        "category": vn.node_type.capitalize() if vn.node_type else "Unknown",
        "reason": f"Nodo virtual dividido de {parent.name}",
        "loc": len([l for l in body if l.strip()]),
        "calls": _json_load(vn.inherited_calls),
        "called_by": 0,
        "target_tables": _json_load(vn.inherited_tables),
        "dependencies": deps,
        "migration_status": "Not Started",
        "is_virtual": True,
        "parent_name": parent.name,
        "language": parent.language,
        "has_dynamic_sql": parent.has_dynamic_sql or False,
        "parse_method": parent.parse_method,
        "is_legacy": parent.is_legacy or False,
        "legacy_reason": parent.legacy_reason or "",
        "references_legacy": parent.references_legacy or False,
        "ddl": header + "\n".join(body),
    }


@router.get("/objects", response_model=List[ObjectResponse], summary="Listar objetos",
            description="Filtros opcionales: object_type, category, status, schema, search (por nombre).")
async def list_objects(
    object_type: Optional[str] = Query(None),
    category: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    include_hidden: bool = Query(False),
    schema: Optional[str] = Query(None, description="Esquema (por ejemplo DW); vacío = objetos sin esquema"),
    db: Session = Depends(get_db),
):
    want_schema = None if schema is None else schema_key(schema)
    query = db.query(SourceObject, MigrationState).outerjoin(
        MigrationState, SourceObject.id == MigrationState.source_object_id
    )
    if object_type:
        query = query.filter(SourceObject.object_type == object_type)
    if category:
        query = query.filter(SourceObject.category == category)
    if search:
        query = query.filter(SourceObject.name.ilike(f"%{search}%"))

    results = query.all()
    items = []

    for obj, state in results:
        is_hidden = state.is_hidden if state else False
        if is_hidden and not include_hidden:
            continue
        status_val = state.status if state else "Not Started"
        if status and status_val != status:
            continue
        if want_schema is not None and schema_key(obj.schema_name) != want_schema:
            continue
        items.append(_obj_to_dict(obj, status_val))

    # Merge virtual nodes — apply the same filters
    vns = db.query(VirtualNode, SourceObject).join(
        SourceObject, VirtualNode.parent_object_id == SourceObject.id
    ).all()
    for vn, parent in vns:
        vn_type = parent.object_type
        vn_cat = vn.node_type.capitalize() if vn.node_type else "Unknown"
        vn_status = "Not Started"
        if object_type and vn_type != object_type:
            continue
        if category and vn_cat != category:
            continue
        if status and vn_status != status:
            continue
        if search and search.lower() not in vn.name.lower():
            continue
        if want_schema is not None and schema_key(parent.schema_name) != want_schema:
            continue
        detail = _virtual_detail(db, vn.name)
        detail.pop("ddl")
        detail["dependencies"] = []
        items.append(detail)

    return items


# Registered before GET /objects/{name} so the path converter there cannot
# swallow '/history'. Names may contain '/' (sent URL-encoded as %2F).
@router.get("/objects/{name:path}/history", summary="Historial de cambios de un objeto")
async def get_object_history(name: str, request: Request, db: Session = Depends(get_db)):
    """Return ChangeLog entries for a named object (a virtual node shows its parent's)."""
    # Routing sees the decoded path, so GET /objects/REPORT%2Fhistory (the object
    # named "REPORT/history") lands here too. The raw path keeps the %2F: only a
    # literal "/history" suffix means history.
    raw = request.scope.get("raw_path") or b""
    if raw and not raw.split(b"?")[0].rstrip(b"/").endswith(b"/history"):
        full = f"{name}/history"
        return ObjectDetailResponse.model_validate(await get_object(full, db))
    obj = db.query(SourceObject).filter(SourceObject.name == name).first()
    if not obj:
        vn = db.query(VirtualNode).filter(VirtualNode.name == name).first()
        obj = db.get(SourceObject, vn.parent_object_id) if vn else None
    if not obj:
        raise HTTPException(status_code=404, detail="Objeto no encontrado")

    logs = (
        db.query(ChangeLog)
        .filter(ChangeLog.entity_type == "source_object", ChangeLog.entity_id == obj.id)
        .order_by(ChangeLog.id.desc())
        .all()
    )
    return [
        {
            "id": log.id,
            "action": log.action,
            "old_state": log.old_state,
            "new_state": log.new_state,
            "user": log.user,
            "timestamp": _utc_iso(log.timestamp),
        }
        for log in logs
    ]


@router.get("/objects/{name:path}", response_model=ObjectDetailResponse, summary="Detalle de un objeto (con su DDL)")
async def get_object(name: str, db: Session = Depends(get_db)):
    obj = db.query(SourceObject).filter(SourceObject.name == name).first()
    if not obj:
        virtual = _virtual_detail(db, name)
        if virtual:
            return virtual
        raise HTTPException(status_code=404, detail="Objeto no encontrado")
    state = db.query(MigrationState).filter(MigrationState.source_object_id == obj.id).first()
    return _obj_to_dict(obj, state.status if state else "Not Started", include_deps=True)


class ObjectCreate(BaseModel):
    object_type: str
    name: str
    schema_name: Optional[str] = ""
    ddl: Optional[str] = ""


@router.post("/objects", status_code=201, summary="Crear un objeto (se analiza como en la importación)",
             description="Tipos: procedure, view, table. Rol mínimo: editor.",
             dependencies=[Depends(require("editor"))])
async def create_object_route(body: ObjectCreate, http: Request, db: Session = Depends(get_db)):
    try:
        obj = create_object(db, body.object_type, body.name, body.schema_name, body.ddl, current_user(http))
    except InventoryError as e:
        db.rollback()
        raise HTTPException(status_code=e.status, detail=str(e))
    state = db.query(MigrationState).filter(MigrationState.source_object_id == obj.id).first()
    return _obj_to_dict(obj, state.status if state else "Not Started", include_deps=True)


@router.delete("/objects/{name:path}", summary="Eliminar un objeto",
               description="También elimina sus nodos virtuales. Rol mínimo: administrador.",
               dependencies=[Depends(require("administrador"))])
async def delete_object_route(name: str, http: Request, db: Session = Depends(get_db)):
    try:
        return delete_object(db, name, current_user(http))
    except InventoryError as e:
        db.rollback()
        raise HTTPException(status_code=e.status, detail=str(e))


@router.patch("/objects/{name:path}/status", summary="Actualizar el estado de migración",
              description="Estados: Not Started, In Progress, Migrated, Blocked, Deprecated. Rol mínimo: editor.",
              dependencies=[Depends(require("editor"))])
async def update_status(name: str, update: StatusUpdate, http: Request, db: Session = Depends(get_db)):
    update.user = current_user(http) or update.user  # the logged-in user, when there is one
    if update.status not in VALID_STATUSES:
        raise HTTPException(status_code=422, detail=f"Estado no válido '{update.status}'. Valores permitidos: {', '.join(sorted(VALID_STATUSES))}")

    obj = db.query(SourceObject).filter(SourceObject.name == name).first()
    if not obj:
        if db.query(VirtualNode).filter(VirtualNode.name == name).first():
            raise HTTPException(status_code=400, detail="Los nodos virtuales no tienen estado propio; revierta la división para registrar el objeto original.")
        raise HTTPException(status_code=404, detail="Objeto no encontrado")

    state = db.query(MigrationState).filter(MigrationState.source_object_id == obj.id).first()
    old_status = state.status if state else "Not Started"

    if state:
        state.status = update.status
        if update.notes is not None:
            state.notes = update.notes
        if update.user:
            state.updated_by = update.user
    else:
        state = MigrationState(
            source_object_id=obj.id,
            status=update.status,
            notes=update.notes,
            updated_by=update.user,
        )
        db.add(state)

    changed = old_status != update.status
    if changed:  # re-saving the same status is not a change worth an audit entry
        db.add(ChangeLog(
            entity_type="source_object",
            entity_id=obj.id,
            action="status_change",
            old_state=old_status,
            new_state=update.status,
            user=update.user,
        ))
    db.commit()
    return {"success": True, "status": update.status, "changed": changed}


@router.get("/stats", response_model=StatsResponse, summary="Totales por tipo, categoría y estado")
async def get_stats(db: Session = Depends(get_db)):
    hidden_ids = _hidden_ids(db)
    objects = [o for o in db.query(SourceObject).all() if o.id not in hidden_ids]
    statuses = {s.source_object_id: s.status for s in db.query(MigrationState).all()}

    by_type: dict = {}
    by_category: dict = {}
    by_status: dict = {}
    by_schema: dict = {}

    def count_schema(schema_name, st):
        entry = by_schema.setdefault(schema_key(schema_name), {"total": 0, "by_status": {}})
        entry["total"] += 1
        entry["by_status"][st] = entry["by_status"].get(st, 0) + 1

    for obj in objects:
        t = obj.object_type or "unknown"
        by_type[t] = by_type.get(t, 0) + 1

        cat = obj.category or "Unknown"
        by_category[cat] = by_category.get(cat, 0) + 1

        st = statuses.get(obj.id, "Not Started")
        by_status[st] = by_status.get(st, 0) + 1
        count_schema(obj.schema_name, st)

    # Virtual nodes stand in for their hidden parent, so counts match the inventory rows.
    vns = _virtual_rows(db)
    for vn, parent in vns:
        t = parent.object_type or "unknown"
        by_type[t] = by_type.get(t, 0) + 1
        cat = vn.node_type.capitalize() if vn.node_type else "Unknown"
        by_category[cat] = by_category.get(cat, 0) + 1
        by_status["Not Started"] = by_status.get("Not Started", 0) + 1
        count_schema(parent.schema_name, "Not Started")

    return {"total": len(objects) + len(vns), "by_type": by_type, "by_category": by_category,
            "by_status": by_status, "by_schema": dict(sorted(by_schema.items()))}


@router.get("/edges", summary="Aristas del grafo (llamadas, lecturas y escrituras)")
async def get_edges(db: Session = Depends(get_db)):
    """Call graph edges (procedure→procedure) + dependency edges (view/proc→table/view)."""
    hidden_ids = _hidden_ids(db)
    objects = [o for o in db.query(SourceObject).all() if o.id not in hidden_ids]
    vns = _virtual_rows(db)
    targets = _Targets(db, vns)
    shown = {o.name for o in objects} | {vn.name for vn, _ in vns}
    edges = []

    def add(source, refs, schema, kind):
        for ref in refs:
            tgt = targets.get(ref, schema, shown)
            if tgt:
                edges.append({"source": source, "target": tgt, "type": kind})

    for obj in objects:
        add(obj.name, _json_load(obj.calls), obj.schema_name, "calls")
        add(obj.name, _json_load(obj.target_tables), obj.schema_name, "writes_to")
        add(obj.name, _json_load(obj.dependencies), obj.schema_name, "reads_from")

    # Virtual node edges
    for vn, parent in vns:
        add(vn.name, _json_load(vn.inherited_calls), parent.schema_name, "calls")
        add(vn.name, _json_load(vn.inherited_tables), parent.schema_name, "writes_to")
        if vn.node_type != "orchestrator":
            add(vn.name, _json_load(parent.dependencies), parent.schema_name, "reads_from")

    return edges


@router.get("/clusters", summary="Objetos sin orquestador agrupados por tabla destino")
async def get_clusters(db: Session = Depends(get_db)):
    """Orphan objects grouped by primary target table."""
    hidden_ids = _hidden_ids(db)
    objects = [o for o in db.query(SourceObject).all() if o.id not in hidden_ids]

    resolver = NameResolver((o.name, o.schema_name) for o in objects)
    connected = set()
    referenced = set()
    for obj in objects:
        calls = _json_load(obj.calls)
        deps = _json_load(obj.dependencies)
        if calls:
            connected.add(obj.name)
            connected.update(calls)
        if deps and obj.object_type == "view":
            connected.add(obj.name)
        referenced.update(resolver.resolve(r, obj.schema_name) for r in _json_load(obj.target_tables) + deps)
    connected.update(o.name for o in objects if o.object_type == "table" and o.name in referenced)

    clusters: dict = {}
    for obj in objects:
        if obj.name in connected:
            continue
        targets = _json_load(obj.target_tables)
        # the table it writes, as resolved (STG.VENTAS and DW.VENTAS are different groups)
        primary = (resolver.resolve(targets[0], obj.schema_name) or targets[0]) if targets else "STANDALONE"
        if primary not in clusters:
            clusters[primary] = []
        clusters[primary].append(obj.name)

    return clusters


def _strongly_connected(nodes, *edge_maps) -> dict:
    """Map each node to its strongly connected component id (iterative Tarjan)
    over the union of the given {source: {targets}} edge maps."""
    succ = defaultdict(set)
    for edges in edge_maps:
        for a, bs in edges.items():
            succ[a] |= bs
    index, low, comp, on_stack, stack = {}, {}, {}, set(), []
    counter = 0
    for root in sorted(nodes):
        if root in index:
            continue
        work = [(root, iter(sorted(succ[root])))]
        index[root] = low[root] = counter
        counter += 1
        stack.append(root)
        on_stack.add(root)
        while work:
            node, it = work[-1]
            advanced = False
            for nxt in it:
                if nxt not in index:
                    index[nxt] = low[nxt] = counter
                    counter += 1
                    stack.append(nxt)
                    on_stack.add(nxt)
                    work.append((nxt, iter(sorted(succ[nxt]))))
                    advanced = True
                    break
                if nxt in on_stack:
                    low[node] = min(low[node], index[nxt])
            if advanced:
                continue
            work.pop()
            if work:
                low[work[-1][0]] = min(low[work[-1][0]], low[node])
            if low[node] == index[node]:
                while True:
                    member = stack.pop()
                    on_stack.discard(member)
                    comp[member] = node
                    if member == node:
                        break
    return comp


@router.get("/waves", summary="Olas de migración (orden topológico) y ciclos")
async def get_migration_waves(db: Session = Depends(get_db)):
    """Topological sort into migration waves using Kahn's algorithm.
    Split objects are replaced by their virtual ORCH/LOGIC nodes."""
    hidden_ids = _hidden_ids(db)
    objects = [o for o in db.query(SourceObject).all() if o.id not in hidden_ids]
    vns = _virtual_rows(db)
    statuses = {s.source_object_id: s.status for s in db.query(MigrationState).all()}

    info = {
        o.name: {"object_type": o.object_type, "category": o.category, "schema_name": o.schema_name or "",
                 "migration_status": statuses.get(o.id, "Not Started"),
                 "refs": _json_load(o.calls) + _json_load(o.target_tables) + _json_load(o.dependencies),
                 "writes": _json_load(o.target_tables) if o.object_type == "procedure" else [],
                 "reads": _json_load(o.dependencies)}
        for o in objects
    }
    for vn, parent in vns:
        refs = _json_load(vn.inherited_calls) + _json_load(vn.inherited_tables)
        reads = _json_load(parent.dependencies) if vn.node_type != "orchestrator" else []
        info[vn.name] = {"object_type": parent.object_type, "schema_name": parent.schema_name or "",
                         "category": vn.node_type.capitalize() if vn.node_type else "Unknown",
                         "migration_status": "Not Started", "refs": refs + reads,
                         "writes": _json_load(vn.inherited_tables), "reads": reads}

    targets = _Targets(db, vns)
    all_names = set(info)

    # Hard edges: an object comes after everything it calls or references.
    hard: dict = defaultdict(set)   # prerequisite -> dependents
    for src, meta in info.items():
        for ref in meta["refs"]:
            tgt = targets.get(ref, meta["schema_name"], all_names)
            if tgt and tgt != src:
                hard[tgt].add(src)

    # Soft (data-flow) edges: whoever writes a table comes before whoever reads
    # it, so a reader can be validated against migrated data. A soft edge that
    # would close a cycle is dropped; only hard edges can make a real cycle.
    writers: dict = defaultdict(set)
    for name, meta in info.items():
        for t in meta["writes"]:
            writers[targets.key(t, meta["schema_name"])].add(name)
    soft: dict = defaultdict(set)
    for reader, meta in info.items():
        for t in meta["reads"]:
            for writer in writers.get(targets.key(t, meta["schema_name"]), ()):
                if writer != reader and reader not in hard[writer]:
                    soft[writer].add(reader)
    if soft:
        component = _strongly_connected(all_names, hard, soft)
        for writer in list(soft):
            soft[writer] = {r for r in soft[writer] if component[r] != component[writer]}

    adj: dict = defaultdict(set)
    in_degree: dict = {n: 0 for n in all_names}
    for edges in (hard, soft):
        for tgt, dependents in edges.items():
            for src in dependents:
                if src not in adj[tgt]:
                    adj[tgt].add(src)
                    in_degree[src] += 1

    queue = deque(n for n in all_names if in_degree[n] == 0)
    waves = []
    visited = set()

    while queue:
        wave = sorted(queue)
        waves.append(wave)
        next_queue = deque()
        for node in wave:
            visited.add(node)
            for neighbor in sorted(adj.get(node, [])):
                in_degree[neighbor] -= 1
                if in_degree[neighbor] == 0:
                    next_queue.append(neighbor)
        queue = next_queue

    cycle_members = sorted(n for n in all_names if n not in visited)

    wave_data = [
        {"wave": i, "objects": [
            {"name": n, **{k: v for k, v in info[n].items() if k not in ("refs", "writes", "reads")}}
            for n in wave
        ]}
        for i, wave in enumerate(waves)
    ]

    return {"waves": wave_data, "cycles": cycle_members}


# Keep backward compat — /api/sps redirects to /api/objects?object_type=procedure
@router.get("/sps", response_model=List[ObjectResponse], summary="Listar procedimientos (compatibilidad)")
async def list_sps(
    category: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    include_hidden: bool = Query(False),
    db: Session = Depends(get_db),
):
    return await list_objects(
        object_type="procedure",
        category=category,
        status=status,
        search=search,
        include_hidden=include_hidden,
        schema=None,
        db=db,
    )
