"""
Resolving references in SQL (DW.VENTAS, "dw"."ventas", VENTAS) to inventory objects.

An object is identified by its schema and its name. Two schemas may hold objects
with the same name (STG.VENTAS and DW.VENTAS); those objects are then stored with
a qualified name ("STG.VENTAS", "DW.VENTAS") so each one has its own row, URL and
history.

Rules, in order:
  1. the reference is exactly an object's stored name        -> that object
  2. qualified (SCHEMA.NAME or DB.SCHEMA.NAME)               -> the object NAME in SCHEMA,
     or the only object NAME when its schema is unknown; never an object of another schema
  3. unqualified (NAME)                                      -> the only object NAME, or,
     when several schemas have one, the one in the referencing object's own schema
Anything else is left unresolved (an external table, or an ambiguous name).
"""
from collections import defaultdict
from typing import Iterable, Optional, Tuple


def split_ref(ref: str) -> list:
    """'"Db".dw.Ventas' -> ['DB', 'DW', 'VENTAS'] (case-insensitive parts)."""
    return [p.strip().strip('"').upper() for p in (ref or "").split(".")]


def schema_key(schema_name: Optional[str]) -> str:
    """'LAB_DB.DW' -> 'DW'. Schemas are compared by their last segment."""
    return split_ref(schema_name)[-1] if schema_name else ""


def bare_name(stored: str, schema_name: Optional[str] = "") -> str:
    """The object's own name, without the schema prefix added for collisions."""
    key = schema_key(schema_name)
    parts = split_ref(stored)
    if key and len(parts) >= 2 and parts[-2] == key:
        return stored.split(".")[-1].strip().strip('"')
    return stored


class NameResolver:
    def __init__(self, entries: Iterable[Tuple[str, Optional[str]]]):
        """entries: (stored name, schema name) for every object that can be referenced."""
        self.exact = {}
        self.qualified = {}
        self.by_bare = defaultdict(list)
        for stored, schema in entries:
            key = schema_key(schema)
            parts = split_ref(stored)
            bare = parts[-1]
            if not key and len(parts) >= 2:
                key = parts[-2]
            self.exact.setdefault(stored.upper(), stored)
            self.exact.setdefault(".".join(parts), stored)
            self.qualified.setdefault((key, bare), stored)
            self.by_bare[bare].append((stored, key))

    @classmethod
    def from_names(cls, names: Iterable[str]) -> "NameResolver":
        return cls((n, "") for n in names)

    def resolve(self, ref: str, from_schema: Optional[str] = "") -> Optional[str]:
        if not ref or not ref.strip():
            return None
        parts = split_ref(ref)
        if len(parts) == 1 and len(self.by_bare.get(parts[0], ())) > 1:
            # A plain name shared by several schemas: the referencing object's schema decides
            own = self.qualified.get((schema_key(from_schema), parts[0]))
            if own:
                return own
        hit = self.exact.get(ref.strip().upper())
        if hit:
            return hit
        hit = self.exact.get(".".join(parts))
        if hit:
            return hit
        bare = parts[-1]
        candidates = self.by_bare.get(bare)
        if not candidates:
            return None
        if len(parts) >= 2:
            hit = self.qualified.get((parts[-2], bare))
            if hit:
                return hit
            unknown = [s for s, k in candidates if not k]
            return unknown[0] if len(candidates) == 1 and unknown else None
        if len(candidates) == 1:
            return candidates[0][0]
        return self.qualified.get((schema_key(from_schema), bare))

    def key(self, ref: str, from_schema: Optional[str] = "") -> str:
        """A stable key for a reference: the object it resolves to, else its bare name
        (two procedures writing and reading an external table still meet on it)."""
        hit = self.resolve(ref, from_schema)
        return hit if hit else "?" + split_ref(ref)[-1]  # never equal to an object name
