"""Read-only local .pbip analyzer and semantic model diff.

Pure stdlib, read-only: never executes anything, never writes. All parsing
failures degrade into error entries instead of exceptions.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .fabric.definitions import parse_model_definition

_ANALYSIS_SCHEMA = "pbi.pbip-analysis/v1"
_DIFF_SCHEMA = "pbi.pbip-diff/v1"
_MAX_DEPTH = 3
_MAX_FIELD_DEPTH = 64


def _strip_suffix(name: str, suffix: str) -> str:
    return name[: -len(suffix)] if name.endswith(suffix) else name


def _load_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, ValueError):
        return None


def _find_item_dirs(root: Path, suffix: str, max_depth: int = _MAX_DEPTH) -> list[Path]:
    """Find child dirs whose name ends with ``suffix``, recursively, depth-limited."""
    found: list[Path] = []

    def walk(dirpath: Path, depth: int) -> None:
        try:
            children = sorted(dirpath.iterdir())
        except OSError:
            return
        for child in children:
            if not child.is_dir():
                continue
            if child.name.endswith(suffix):
                found.append(child)
            elif depth < max_depth:
                walk(child, depth + 1)

    walk(root, 1)
    return found


def _name_list(items: Any) -> list[str]:
    """Flatten a list of names, name dicts, or name-keyed entries into names."""
    out: list[str] = []
    for item in items or []:
        if isinstance(item, str) and item:
            name = item
        elif isinstance(item, dict):
            name = item.get("name")
            if not (isinstance(name, str) and name):
                continue
        else:
            continue
        if name not in out:
            out.append(name)
    return out


def _tables_from_raw(raw: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Normalize parser entries (table or connector shape) into table dicts."""
    tables: dict[str, dict[str, Any]] = {}
    for entry in raw:
        name = entry.get("table_name") or entry.get("model_table")
        if not name:
            continue
        # TMDL column names when available, else raw source column names.
        columns = _name_list(entry.get("tmdl_columns")) or _name_list(entry.get("columns"))
        measures = _name_list(entry.get("measures"))
        table = tables.setdefault(
            name, {"table_name": name, "columns": [], "measures": []}
        )
        for column in columns:
            if column not in table["columns"]:
                table["columns"].append(column)
        for measure in measures:
            if measure not in table["measures"]:
                table["measures"].append(measure)
    return [tables[key] for key in sorted(tables)]


def _semantic_models(root: Path) -> list[dict[str, Any]]:
    models: list[dict[str, Any]] = []
    for model_dir in _find_item_dirs(root, ".SemanticModel"):
        error: str | None = None
        try:
            raw = parse_model_definition(model_dir)
        except Exception as exc:  # read-only module: never raise
            raw = []
            error = f"model parse failed: {exc}"
        tables = _tables_from_raw(raw)
        entry: dict[str, Any] = {
            "name": _strip_suffix(model_dir.name, ".SemanticModel"),
            "path": str(model_dir),
            "tables": tables,
        }
        if not tables:
            entry["error"] = error or "no parseable table definitions"
        models.append(entry)
    return models


def _resolve_entity(node: Any) -> str | None:
    current = node
    for _ in range(3):
        if not isinstance(current, dict):
            return None
        entity = current.get("Entity")
        if isinstance(entity, str) and entity:
            return entity
        source_ref = current.get("SourceRef")
        if isinstance(source_ref, dict):
            entity = source_ref.get("Entity")
            if isinstance(entity, str) and entity:
                return entity
        current = current.get("Expression")
    return None


def _walk_fields(node: Any, out: list[dict[str, Any]], seen: set[tuple[str | None, str]], depth: int = 0) -> None:
    if depth > _MAX_FIELD_DEPTH:
        return
    if isinstance(node, dict):
        prop = node.get("Property")
        if isinstance(prop, str) and prop:
            table = _resolve_entity(node)
            key = (table, prop)
            if key not in seen:
                seen.add(key)
                out.append({"table": table, "name": prop})
        for value in node.values():
            _walk_fields(value, out, seen, depth + 1)
    elif isinstance(node, list):
        for value in node:
            _walk_fields(value, out, seen, depth + 1)


def _find_containers(data: Any) -> list[dict[str, Any]]:
    containers: list[dict[str, Any]] = []

    def walk(node: Any, depth: int = 0) -> None:
        if depth > _MAX_FIELD_DEPTH:
            return
        if isinstance(node, dict):
            if "visualType" in node or "visualGroupType" in node:
                containers.append(node)
            for value in node.values():
                walk(value, depth + 1)
        elif isinstance(node, list):
            for value in node:
                walk(value, depth + 1)

    walk(data)
    return containers


def _page_visuals(page_dir: Path, page_json: Any) -> list[dict[str, Any]]:
    visuals: list[dict[str, Any]] = []
    try:
        json_paths = [page_dir / "page.json"] + sorted(page_dir.rglob("visual.json"))
    except OSError:
        json_paths = [page_dir / "page.json"]
    for path in json_paths:
        data = _load_json(path)
        if data is None:
            continue
        for container in _find_containers(data):
            fields: list[dict[str, Any]] = []
            _walk_fields(container, fields, set())
            visuals.append(
                {
                    "visual_type": container.get("visualType")
                    or container.get("visualGroupType")
                    or "",
                    "fields": fields,
                }
            )
    return visuals


def _report_pages(report_dir: Path) -> list[dict[str, Any]]:
    pages_dir = report_dir / "definition" / "pages"
    if not pages_dir.is_dir():
        return []
    pages: list[dict[str, Any]] = []
    try:
        page_dirs = sorted(p for p in pages_dir.iterdir() if p.is_dir())
    except OSError:
        return []
    for page_dir in page_dirs:
        page_json = _load_json(page_dir / "page.json")
        if page_json is None:
            continue
        page_name = page_json.get("name") or page_dir.name
        pages.append(
            {
                "page_id": page_name,
                "display_name": page_json.get("displayName") or page_name,
                "visuals": _page_visuals(page_dir, page_json),
            }
        )
    return pages


def analyze_pbip(root: str | Path) -> dict[str, Any]:
    """Analyze a local .pbip folder tree read-only."""
    root_path = Path(root)
    return {
        "schema": _ANALYSIS_SCHEMA,
        "root": str(root_path),
        "semantic_models": _semantic_models(root_path),
        "reports": [
            {
                "name": _strip_suffix(report_dir.name, ".Report"),
                "path": str(report_dir),
                "pages": _report_pages(report_dir),
            }
            for report_dir in _find_item_dirs(root_path, ".Report")
        ],
    }


def diff_models(base_tables: list[dict[str, Any]], target_tables: list[dict[str, Any]]) -> dict[str, Any]:
    """Diff two lists of table dicts ({"table_name", "columns", "measures"})."""

    def index(tables: list[dict[str, Any]]) -> dict[str, tuple[list[str], list[str]]]:
        result: dict[str, tuple[list[str], list[str]]] = {}
        for table in tables:
            name = table.get("table_name") or ""
            columns = list(dict.fromkeys(table.get("columns") or []))
            measures = list(dict.fromkeys(table.get("measures") or []))
            result[name] = (columns, measures)
        return result

    base = index(base_tables)
    target = index(target_tables)
    tables: dict[str, dict[str, list[str]]] = {}
    for name in sorted(set(base) & set(target)):
        base_columns, base_measures = base[name]
        target_columns, target_measures = target[name]
        diff = {
            "added_columns": sorted(set(target_columns) - set(base_columns)),
            "removed_columns": sorted(set(base_columns) - set(target_columns)),
            "added_measures": sorted(set(target_measures) - set(base_measures)),
            "removed_measures": sorted(set(base_measures) - set(target_measures)),
        }
        if any(diff.values()):
            tables[name] = diff
    return {
        "schema": _DIFF_SCHEMA,
        "added_tables": sorted(set(target) - set(base)),
        "removed_tables": sorted(set(base) - set(target)),
        "tables": tables,
    }


def _resolve_remote_model_dir(definitions_dir: Path) -> Path:
    if (definitions_dir / "definition" / "tables").is_dir():
        return definitions_dir

    def walk(dirpath: Path, depth: int) -> Path | None:
        try:
            children = sorted(dirpath.iterdir())
        except OSError:
            return None
        for child in children:
            if child.is_dir() and (child / "definition" / "tables").is_dir():
                return child
            if child.is_dir() and depth < 2:
                found = walk(child, depth + 1)
                if found is not None:
                    return found
        return None

    found = walk(definitions_dir, 0)
    return found if found is not None else definitions_dir


def diff_pbip_dirs(local_pbip_root: str | Path, definitions_dir: str | Path) -> dict[str, Any]:
    """Diff a local .pbip against an exported remote definitions folder."""
    analysis = analyze_pbip(local_pbip_root)
    local_tables = [table for model in analysis["semantic_models"] for table in model["tables"]]
    local_model = analysis["semantic_models"][0]["name"] if analysis["semantic_models"] else ""
    remote_dir = _resolve_remote_model_dir(Path(definitions_dir))
    try:
        remote_raw = parse_model_definition(remote_dir)
    except Exception as exc:  # read-only module: never raise
        remote_raw = []
        remote_error = f"remote parse failed: {exc}"
    result = diff_models(local_tables, _tables_from_raw(remote_raw))
    if not remote_raw and "remote_error" in locals():
        result["error"] = remote_error
    result["local_model"] = local_model
    result["remote_model"] = _strip_suffix(remote_dir.name, ".SemanticModel")
    return result
