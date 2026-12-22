"""Generate the endpoint reference sections of the frontend handoff docs
from the OpenAPI spec (which carries real recorded examples).

    python scripts/gen_api_docs.py

Replaces the block between ``<!-- ENDPOINTS:<prefixes> -->`` and
``<!-- /ENDPOINTS -->`` in each docs/FRONTEND_*.md file.
"""
from __future__ import annotations

import json
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def _type(s: dict, comps: dict) -> str:
    if "$ref" in s:
        return s["$ref"].rsplit("/", 1)[-1]
    if "anyOf" in s:
        return " | ".join(_type(x, comps) for x in s["anyOf"])
    t = s.get("type", "object")
    if t == "array":
        return f"array[{_type(s.get('items', {}), comps)}]"
    if "enum" in s:
        return " / ".join(str(e) for e in s["enum"])
    if s.get("format"):
        return f"{t} ({s['format']})"
    return t


def _fields(schema: dict, comps: dict) -> list[str]:
    if "$ref" in schema:
        schema = comps[schema["$ref"].rsplit("/", 1)[-1]]
    req = set(schema.get("required", []))
    out = []
    for name, p in (schema.get("properties") or {}).items():
        desc = p.get("description") or ""
        out.append(f"| `{name}` | {_type(p, comps)} | {'yes' if name in req else ''} | {desc} |")
    return out


def _example(obj: object, max_lines: int = 30) -> str:
    txt = json.dumps(obj, indent=2, ensure_ascii=False)
    lines = txt.splitlines()
    if len(lines) > max_lines:
        lines = lines[:max_lines] + ["  ..."]
    return "\n".join(lines)


def render(spec: dict, prefixes: list[str]) -> str:
    comps = spec.get("components", {}).get("schemas", {})
    out = []
    for path, ops in spec["paths"].items():
        if not any(path.startswith(p) for p in prefixes):
            continue
        for method, op in ops.items():
            out.append(f"#### `{method.upper()} {path}`")
            if op.get("summary"):
                out.append(op["summary"] + ("" if op["summary"].endswith(".") else "."))
            params = [p for p in op.get("parameters", []) if p.get("in") in ("query", "path")]
            if params:
                out.append("")
                out.append("| param | in | type | required | notes |")
                out.append("|---|---|---|---|---|")
                for p in params:
                    out.append(f"| `{p['name']}` | {p['in']} | {_type(p.get('schema', {}), comps)} | "
                               f"{'yes' if p.get('required') else ''} | {p.get('description') or ''} |")
            body = op.get("requestBody", {}).get("content", {})
            jb = body.get("application/json")
            if jb:
                rows = _fields(jb.get("schema", {}), comps)
                if rows:
                    out += ["", "Body:", "", "| field | type | required | notes |", "|---|---|---|---|", *rows]
                ex = jb.get("example") or next(iter((jb.get("schema", {}).get("examples") or [])), None)
                if ex is None and "$ref" in jb.get("schema", {}):
                    ex = next(iter(comps[jb["schema"]["$ref"].rsplit("/", 1)[-1]].get("examples") or []), None)
                if ex is not None:
                    out += ["", "Request example:", "```json", _example(ex), "```"]
            elif "multipart/form-data" in body:
                rows = _fields(body["multipart/form-data"].get("schema", {}), comps)
                out += ["", "Multipart form:", "", "| field | type | required | notes |", "|---|---|---|---|",
                        *rows]
            for code, r in sorted(op.get("responses", {}).items()):
                if not code.startswith("2"):
                    continue
                content = r.get("content") or {}
                c = content.get("application/json") or content.get("text/html")
                if c and "example" in c:
                    out += ["", f"Response {code} example:", "```json" if "application/json" in content else "```html",
                            _example(c["example"]) if "application/json" in content else str(c["example"]), "```"]
                elif code == "204":
                    out += ["", "Response 204: no body."]
            errs = [f"`{c}`" for c in op.get("responses", {}) if c[:1] in "45"]
            if errs:
                out += ["", "Documented error statuses: " + ", ".join(errs) + " (envelope `{error:{code,message,details}}`)."]
            out.append("")
    return "\n".join(out)


def main() -> int:
    for line in open(os.path.join(ROOT, ".env.test")):
        if "=" in line and not line.startswith("#"):
            k, v = line.strip().split("=", 1)
            os.environ.setdefault(k, v)
    from app.main import app
    spec = app.openapi()
    docs = os.path.join(ROOT, "docs")
    pat = re.compile(r"(<!-- ENDPOINTS:([^ ]+) -->)(.*?)(<!-- /ENDPOINTS -->)", re.S)
    for name in sorted(os.listdir(docs)):
        if not name.startswith("FRONTEND_"):
            continue
        p = os.path.join(docs, name)
        text = open(p, encoding="utf-8").read()

        def repl(m: re.Match) -> str:
            return f"{m.group(1)}\n\n{render(spec, m.group(2).split(','))}\n{m.group(4)}"
        new = pat.sub(repl, text)
        open(p, "w", encoding="utf-8").write(new)
        print(f"updated {name}")
    with open(os.path.join(docs, "openapi.json"), "w", encoding="utf-8") as fh:
        json.dump(spec, fh, indent=1, ensure_ascii=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
