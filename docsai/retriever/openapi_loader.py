"""Turn OpenAPI / Swagger spec files into one Markdown document per operation.

Handles OpenAPI 3.x and Swagger 2.0, YAML or JSON. Only local references
("#/...") are resolved; external-file and URL references are shown by name.
"""
import json
from pathlib import Path
from typing import Dict, List, Optional

import yaml

HTTP_METHODS = ("get", "put", "post", "delete", "options", "head", "patch", "trace")
_MAX_SCHEMA_DEPTH = 3


def _resolve(spec: dict, node, resolve_refs: bool = True):
    """Follow a chain of local $refs. Unresolvable refs are returned as-is."""
    seen = set()
    while resolve_refs and isinstance(node, dict) and isinstance(node.get("$ref"), str):
        ref = node["$ref"]
        if not ref.startswith("#/") or ref in seen:
            break
        seen.add(ref)
        target = spec
        for part in ref[2:].split("/"):
            part = part.replace("~1", "/").replace("~0", "~")
            if not isinstance(target, dict) or part not in target:
                return node
            target = target[part]
        node = target
    return node


def _type_label(spec: dict, schema, resolve_refs: bool) -> str:
    if not isinstance(schema, dict):
        return "any"
    if isinstance(schema.get("$ref"), str):
        return schema["$ref"].rsplit("/", 1)[-1]
    typ = schema.get("type")
    if typ == "array":
        return f"array of {_type_label(spec, schema.get('items'), resolve_refs)}"
    label = str(typ or ("object" if "properties" in schema else "any"))
    if schema.get("format"):
        label += f" ({schema['format']})"
    if schema.get("enum"):
        label += " enum: " + ", ".join(str(v) for v in schema["enum"])
    return label


def _schema_lines(spec: dict, schema, resolve_refs: bool, depth: int = 0, stack=()) -> List[str]:
    """Bullet list of an object schema's properties, expanded a few levels deep."""
    label = _type_label(spec, schema, resolve_refs)
    ref = schema.get("$ref") if isinstance(schema, dict) else None
    schema = _resolve(spec, schema, resolve_refs)
    if not isinstance(schema, dict):
        return []
    while schema.get("type") == "array" and isinstance(schema.get("items"), dict):
        ref = schema["items"].get("$ref", ref)
        schema = _resolve(spec, schema["items"], resolve_refs)
        if not isinstance(schema, dict):
            return []
    if ref in stack or depth >= _MAX_SCHEMA_DEPTH:   # recursive schema or deep enough
        return []
    if ref:
        stack = stack + (ref,)

    props = dict(schema.get("properties") or {})
    for combinator in ("allOf", "oneOf", "anyOf"):
        for part in schema.get(combinator) or []:
            part = _resolve(spec, part, resolve_refs)
            if isinstance(part, dict):
                props.update(part.get("properties") or {})
    required = set(schema.get("required") or [])

    indent = "  " * depth
    lines = []
    for name, prop in props.items():
        resolved = _resolve(spec, prop, resolve_refs)
        desc = resolved.get("description", "") if isinstance(resolved, dict) else ""
        req = ", required" if name in required else ""
        line = f"{indent}- `{name}` ({_type_label(spec, prop, resolve_refs)}{req})"
        lines.append(f"{line}: {desc.strip()}" if desc else line)
        lines.extend(_schema_lines(spec, prop, resolve_refs, depth + 1, stack))
    if not lines and depth == 0 and label not in ("any", "object"):
        lines.append(f"- {label}")
    return lines


def _body_schemas(holder: dict) -> List[tuple]:
    """(media type, schema) pairs for an OpenAPI 3 requestBody/response or a Swagger 2 response."""
    if not isinstance(holder, dict):
        return []
    if isinstance(holder.get("content"), dict):
        return [(mt, (body or {}).get("schema")) for mt, body in holder["content"].items()]
    if "schema" in holder:
        return [("", holder["schema"])]
    return []


def _operation_md(spec: dict, api_title: str, method: str, path: str, op: dict,
                  shared_params: list, resolve_refs: bool) -> str:
    out = [f"# {method.upper()} {path}", "", f"API: {api_title}"]
    if op.get("summary"):
        out.append(f"Summary: {str(op['summary']).strip()}")
    if op.get("operationId"):
        out.append(f"Operation ID: {op['operationId']}")
    if op.get("tags"):
        out.append("Tags: " + ", ".join(str(t) for t in op["tags"]))
    if op.get("deprecated"):
        out.append("Deprecated: yes")
    if op.get("description"):
        out += ["", str(op["description"]).strip()]

    # Operation-level parameters override path-level ones with the same (name, in).
    params: Dict[tuple, dict] = {}
    for raw in list(shared_params or []) + list(op.get("parameters") or []):
        p = _resolve(spec, raw, resolve_refs)
        if isinstance(p, dict) and "name" in p:
            params[(p["name"], p.get("in"))] = p
    body_params = [p for p in params.values() if p.get("in") == "body"]   # Swagger 2
    plain = [p for p in params.values() if p.get("in") != "body"]
    if plain:
        out += ["", "## Parameters"]
        for p in plain:
            schema = p.get("schema") or {k: p[k] for k in ("type", "format", "enum", "items") if k in p}
            req = ", required" if p.get("required") else ""
            line = f"- `{p['name']}` (in {p.get('in', '?')}, {_type_label(spec, schema, resolve_refs)}{req})"
            desc = str(p.get("description") or "").strip()
            out.append(f"{line}: {desc}" if desc else line)

    bodies = _body_schemas(_resolve(spec, op.get("requestBody"), resolve_refs))
    bodies += [("", p.get("schema")) for p in body_params]
    if bodies:
        out += ["", "## Request body"]
        for media_type, schema in bodies:
            out.append(f"{media_type or 'body'}: {_type_label(spec, schema, resolve_refs)}")
            out.extend(_schema_lines(spec, schema, resolve_refs))

    responses = op.get("responses") or {}
    if responses:
        out += ["", "## Responses"]
        for code, raw in responses.items():
            resp = _resolve(spec, raw, resolve_refs)
            desc = str(resp.get("description") or "").strip() if isinstance(resp, dict) else ""
            out.append(f"- {code}: {desc}" if desc else f"- {code}")
            for media_type, schema in _body_schemas(resp):
                if schema is None:
                    continue
                out.append(f"  {media_type or 'body'}: {_type_label(spec, schema, resolve_refs)}")
                out.extend("  " + ln for ln in _schema_lines(spec, schema, resolve_refs))
    return "\n".join(out).strip()


def load_openapi(files: List[str], base_dir: Optional[Path] = None, resolve_refs: bool = True) -> Dict[str, str]:
    """Return {"<spec filename>#<METHOD> <path>": markdown} for every operation.

    Relative paths are tried against the working directory first, then base_dir.
    """
    out: Dict[str, str] = {}
    for f in files:
        p = Path(f)
        if not p.exists() and base_dir is not None and (Path(base_dir) / f).exists():
            p = Path(base_dir) / f
        if not p.exists():
            raise FileNotFoundError(f"OpenAPI spec not found: {f}")
        text = p.read_text(encoding="utf-8")
        spec = json.loads(text) if p.suffix.lower() == ".json" else yaml.safe_load(text)
        if not isinstance(spec, dict) or not isinstance(spec.get("paths"), dict):
            raise ValueError(f"{f} is not an OpenAPI/Swagger document (no 'paths' object)")
        title = str((spec.get("info") or {}).get("title") or p.name)
        for path, raw_item in spec["paths"].items():
            item = _resolve(spec, raw_item, resolve_refs)
            if not isinstance(item, dict):
                continue
            for method in HTTP_METHODS:
                op = item.get(method)
                if isinstance(op, dict):
                    out[f"{p.name}#{method.upper()} {path}"] = _operation_md(
                        spec, title, method, path, op, item.get("parameters") or [], resolve_refs)
    return out
