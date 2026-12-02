"""Reading an OpenAPI 3.x / Swagger 2.0 description into a compact list of operations.

Only what the assistant needs is kept: for each operation its id, method, path, a summary, its parameters and the top-level
fields of a JSON request body. Parsing is defensive: size and complexity limits, YAML read with safe_load, `$ref` resolved
only inside the document (never fetched), with a depth limit and cycle protection.
"""

import json
import re
from dataclasses import dataclass, field
from typing import Any

import yaml

MAX_SPEC_BYTES = 5_000_000
MAX_NODES = 400_000
MAX_OPERATIONS = 1000
MAX_REF_DEPTH = 12
METHODS = ("get", "post", "put", "patch", "delete", "head")
READ_METHODS = ("GET", "HEAD")


class SpecError(ValueError):
    """The description can't be used; the message says why."""


@dataclass
class Operation:
    id: str
    method: str
    path: str
    summary: str
    description: str = ""
    tags: tuple[str, ...] = ()
    params: list[dict[str, Any]] = field(default_factory=list)
    body: dict[str, Any] | None = None

    @property
    def is_read(self) -> bool:
        return self.method in READ_METHODS

    def brief(self) -> dict[str, Any]:
        return {"id": self.id, "method": self.method, "path": self.path, "summary": self.summary, "read": self.is_read}

    def detail(self) -> dict[str, Any]:
        return {**self.brief(), "description": self.description, "params": self.params, "body": self.body}


@dataclass
class Spec:
    title: str
    version: str
    servers: list[str]
    operations: list[Operation]
    warnings: list[str] = field(default_factory=list)


def _count(node: Any, budget: list[int]) -> None:
    stack = [node]
    while stack:
        cur = stack.pop()
        budget[0] -= 1
        if budget[0] < 0:
            raise SpecError("This API description is too large or too deeply nested to read safely.")
        if isinstance(cur, dict):
            stack.extend(cur.values())
        elif isinstance(cur, list):
            stack.extend(cur)


def load_document(text: str) -> dict[str, Any]:
    if len(text.encode("utf-8", "ignore")) > MAX_SPEC_BYTES:
        raise SpecError(f"The API description is larger than {MAX_SPEC_BYTES // 1_000_000} MB.")
    stripped = text.lstrip()
    try:
        doc = json.loads(text) if stripped.startswith("{") else yaml.safe_load(text)
    except (json.JSONDecodeError, yaml.YAMLError, RecursionError):
        raise SpecError("That isn't a valid OpenAPI document (it must be JSON or YAML).") from None
    if not isinstance(doc, dict):
        raise SpecError("That isn't an OpenAPI document (expected an object with 'openapi' or 'swagger').")
    _count(doc, [MAX_NODES])
    return doc


def _pointer(root: dict[str, Any], ref: str) -> Any:
    if not ref.startswith("#/"):
        raise SpecError("References to other files or addresses aren't followed.")
    node: Any = root
    for part in ref[2:].split("/"):
        part = part.replace("~1", "/").replace("~0", "~")
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    return node


def deref(root: dict[str, Any], node: Any, depth: int = 0, seen: frozenset[str] = frozenset()) -> Any:
    """Follow `$ref` chains at the top of a node (not into its children)."""
    while isinstance(node, dict) and isinstance(node.get("$ref"), str):
        ref = node["$ref"]
        if depth >= MAX_REF_DEPTH or ref in seen:
            return {"type": "object", "description": "(recursive or too deeply nested)"}
        seen, depth = seen | {ref}, depth + 1
        node = _pointer(root, ref)
    return node


def _type_of(root: dict[str, Any], schema: Any) -> str:
    schema = deref(root, schema) or {}
    if not isinstance(schema, dict):
        return "any"
    t = schema.get("type")
    if t == "array":
        return f"array of {_type_of(root, schema.get('items'))}"
    if isinstance(t, list):
        return "/".join(str(x) for x in t)
    return str(t or ("object" if "properties" in schema else "any"))


def _trim(text: Any, n: int) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()[:n]


def _schema_fields(root: dict[str, Any], schema: Any) -> dict[str, Any] | None:
    schema = deref(root, schema)
    if not isinstance(schema, dict):
        return None
    props = deref(root, schema.get("properties")) or {}
    if not isinstance(props, dict):
        return None
    required = [r for r in (schema.get("required") or []) if isinstance(r, str)]
    out: dict[str, Any] = {}
    for name, sub in list(props.items())[:40]:
        sub = deref(root, sub) or {}
        entry: dict[str, Any] = {"type": _type_of(root, sub), "description": _trim(sub.get("description") if isinstance(sub, dict) else "", 120)}
        if isinstance(sub, dict) and isinstance(sub.get("enum"), list):
            entry["enum"] = [str(x) for x in sub["enum"][:10]]
        out[str(name)] = entry
    return {"fields": out, "required": required[:40]}


def _param(root: dict[str, Any], p: Any) -> dict[str, Any] | None:
    p = deref(root, p)
    if not isinstance(p, dict) or p.get("in") not in ("path", "query", "header") or not isinstance(p.get("name"), str):
        return None
    schema = deref(root, p.get("schema")) or {}
    entry = {"name": p["name"], "in": p["in"], "required": bool(p.get("required") or p["in"] == "path"),
             "type": _type_of(root, schema) if schema else str(p.get("type") or "string"),
             "description": _trim(p.get("description"), 160)}
    if isinstance(schema, dict) and isinstance(schema.get("enum"), list):
        entry["enum"] = [str(x) for x in schema["enum"][:10]]
    return entry


def _servers(doc: dict[str, Any]) -> list[str]:
    if isinstance(doc.get("servers"), list):
        return [s["url"] for s in doc["servers"] if isinstance(s, dict) and isinstance(s.get("url"), str)][:5]
    if doc.get("host"):  # Swagger 2.0
        scheme = (doc.get("schemes") or ["https"])[0]
        return [f"{scheme}://{doc['host']}{doc.get('basePath') or ''}"]
    return []


def parse_spec(text: str) -> Spec:
    doc = load_document(text)
    if not (isinstance(doc.get("openapi"), str) and doc["openapi"].startswith("3")) and not (
            isinstance(doc.get("swagger"), str) and doc["swagger"].startswith("2")):
        raise SpecError("This doesn't look like an OpenAPI 3.x or Swagger 2.0 description.")
    paths = doc.get("paths")
    if not isinstance(paths, dict) or not paths:
        raise SpecError("The description lists no paths.")
    info = doc.get("info") if isinstance(doc.get("info"), dict) else {}
    ops: list[Operation] = []
    used: set[str] = set()
    warnings: list[str] = []
    for path, item in paths.items():
        item = deref(doc, item)
        if not isinstance(item, dict) or not isinstance(path, str) or not path.startswith("/"):
            continue
        shared = item.get("parameters") if isinstance(item.get("parameters"), list) else []
        for method in METHODS:
            op = item.get(method)
            if not isinstance(op, dict):
                continue
            if len(ops) >= MAX_OPERATIONS:
                warnings.append(f"Only the first {MAX_OPERATIONS} operations were read.")
                break
            raw_id = op.get("operationId") if isinstance(op.get("operationId"), str) else f"{method}_{path}"
            op_id = re.sub(r"[^A-Za-z0-9_.-]+", "_", raw_id).strip("_")[:64] or method
            base, n = op_id, 2
            while op_id in used:
                op_id, n = f"{base}_{n}", n + 1
            used.add(op_id)
            params, seen = [], set()
            for p in [*shared, *(op.get("parameters") if isinstance(op.get("parameters"), list) else [])]:
                parsed = _param(doc, p)
                if parsed and (parsed["name"], parsed["in"]) not in seen:
                    seen.add((parsed["name"], parsed["in"]))
                    params.append(parsed)
            body = None
            rb = deref(doc, op.get("requestBody"))
            if isinstance(rb, dict):
                content = rb.get("content") if isinstance(rb.get("content"), dict) else {}
                media = next((content[c] for c in content if "json" in c.lower()), None)
                if media is not None and isinstance(media, dict):
                    body = {"required": bool(rb.get("required")), **(_schema_fields(doc, media.get("schema")) or {"fields": {}, "required": []})}
            else:  # Swagger 2.0 body parameter
                for p in [*shared, *(op.get("parameters") if isinstance(op.get("parameters"), list) else [])]:
                    p = deref(doc, p)
                    if isinstance(p, dict) and p.get("in") == "body":
                        body = {"required": bool(p.get("required")), **(_schema_fields(doc, p.get("schema")) or {"fields": {}, "required": []})}
            ops.append(Operation(
                id=op_id, method=method.upper(), path=path,
                summary=_trim(op.get("summary") or op.get("description") or f"{method.upper()} {path}", 160),
                description=_trim(op.get("description"), 500),
                tags=tuple(str(t) for t in (op.get("tags") or [])[:5] if isinstance(t, str)), params=params, body=body))
    if not ops:
        raise SpecError("The description has no operations the assistant can use.")
    return Spec(_trim(info.get("title"), 120) or "API", _trim(info.get("version"), 40), _servers(doc), ops, warnings)


def search(spec_ops: list[Operation], query: str, limit: int = 8) -> list[Operation]:
    """Rank operations by how many of the query's words appear in their id, path, summary and tags."""
    words = [w for w in re.findall(r"[a-z0-9]+", query.casefold()) if len(w) > 1]
    if not words:
        return spec_ops[:limit]
    scored = []
    for op in spec_ops:
        hay_id = re.sub(r"[^a-z0-9]+", " ", f"{op.id} {op.path}".casefold())
        hay_text = f"{op.summary} {op.description} {' '.join(op.tags)}".casefold()
        score = sum(3 for w in words if w in hay_id) + sum(1 for w in words if w in hay_text)
        if score:
            scored.append((score, op))
    scored.sort(key=lambda x: -x[0])
    return [op for _, op in scored[:limit]]
