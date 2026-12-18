"""Read-only Knowledge Graph queries, validators, and flexible selector resolution."""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .contracts import GraphStoreError, GraphValidationError
from .kg_model import EDGE_KINDS, NODE_KINDS
from .kg_sqlite import open_graph_readonly

GRAPH_WARNING = (
    "Structural Knowledge Graph edges reflect fabric inventory metadata, parsed M "
    "sources, and naming conventions; they do not verify live rows or prove a "
    "current runtime relationship or root cause. Cross-KG refs point to the Innova "
    "and Synapse reader MCPs for upstream evidence."
)
GRAPH_STORE_UNREADABLE = "Knowledge graph store is unreadable"
MAX_QUERY_LENGTH = 120
MAX_NODE_ID_LENGTH = 180
MAX_ROWS_LIMIT = 200
DEFAULT_SEARCH_MAX_ROWS = 25
DEFAULT_NEIGHBORS_MAX_ROWS = 50
DIRECTIONS = ("in", "out", "both")
_TOKEN_RE = re.compile(r"[A-Za-z0-9_\u00c0-\u024f]+")


@dataclass
class GraphData:
    nodes: dict[str, dict[str, Any]]
    edges: list[dict[str, Any]]


def _has_control(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def validate_query(query: object) -> str:
    if not isinstance(query, str) or _has_control(query):
        raise GraphValidationError(
            "invalid_query", "query must be a text string without control characters"
        )
    stripped = query.strip()
    if not stripped:
        raise GraphValidationError("invalid_query", "query must not be empty")
    if len(stripped) > MAX_QUERY_LENGTH:
        raise GraphValidationError(
            "invalid_query", f"query must be at most {MAX_QUERY_LENGTH} characters"
        )
    return stripped


def validate_kind(kind: object) -> str | None:
    if kind is None or kind == "" or kind == "all":
        return None
    if not isinstance(kind, str) or kind not in NODE_KINDS:
        raise GraphValidationError(
            "invalid_kind", f"kind must be one of: {', '.join(NODE_KINDS)}"
        )
    return kind


def validate_edge_kind(edge_kind: object) -> str | None:
    if edge_kind is None or edge_kind == "" or edge_kind == "all":
        return None
    if not isinstance(edge_kind, str) or edge_kind not in EDGE_KINDS:
        raise GraphValidationError(
            "invalid_edge_kind", f"edge_kind must be one of: {', '.join(EDGE_KINDS)}"
        )
    return edge_kind


def validate_node_id(node_id: object, *, field: str = "node_id") -> str:
    if not isinstance(node_id, str) or _has_control(node_id):
        raise GraphValidationError(
            "invalid_node_id", f"{field} must be a text string without control characters"
        )
    if not node_id.strip():
        raise GraphValidationError("invalid_node_id", f"{field} must not be empty")
    if len(node_id) > MAX_NODE_ID_LENGTH:
        raise GraphValidationError(
            "invalid_node_id", f"{field} must be at most {MAX_NODE_ID_LENGTH} characters"
        )
    return node_id.strip()


def validate_direction(direction: object) -> str:
    if not isinstance(direction, str) or direction not in DIRECTIONS:
        raise GraphValidationError(
            "invalid_direction", f"direction must be one of: {', '.join(DIRECTIONS)}"
        )
    return direction


def validate_max_rows(value: object, *, field: str = "max_rows") -> int:
    if type(value) is not int or not 1 <= value <= MAX_ROWS_LIMIT:
        raise GraphValidationError(
            "invalid_max_rows",
            f"{field} must be an integer between 1 and {MAX_ROWS_LIMIT}",
        )
    return value


def _node_payload(row: sqlite3.Row) -> dict[str, Any]:
    raw = row["attributes_json"]
    try:
        parsed = json.loads(raw) if raw else []
    except (TypeError, ValueError):
        parsed = []
    attributes: dict[str, str] = {}
    if isinstance(parsed, list):
        for item in parsed:
            if isinstance(item, list) and len(item) == 2:
                attributes[str(item[0])] = str(item[1])
    return {
        "node_id": row["node_id"],
        "kind": row["kind"],
        "name": row["name"],
        "schema_name": row["schema_name"],
        "summary": row["summary"],
        "attributes": attributes,
    }


def _edge_payload(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "source_id": row["source_id"],
        "target_id": row["target_id"],
        "kind": row["kind"],
        "confidence": row["confidence"],
        "detail": row["detail"],
        "impact_forward": bool(row["impact_forward"]),
        "impact_reverse": bool(row["impact_reverse"]),
    }


def load_graph_data(configured_path: Path) -> tuple[str, GraphData | None]:
    """Load the immutable snapshot into memory. Never creates files."""
    with open_graph_readonly(configured_path) as opened:
        if opened is None:
            return "source_unavailable", None
        db, _sqlite_path, _meta = opened
        node_rows = db.execute(
            "SELECT node_id, kind, name, schema_name, summary, attributes_json FROM kg_nodes"
        ).fetchall()
        edge_rows = db.execute(
            "SELECT source_id, target_id, kind, confidence, detail, impact_forward, "
            "impact_reverse FROM kg_edges"
        ).fetchall()
        nodes: dict[str, dict[str, Any]] = {}
        for row in node_rows:
            payload = _node_payload(row)
            nodes[payload["node_id"]] = payload
        edges: list[dict[str, Any]] = []
        for row in edge_rows:
            payload = _edge_payload(row)
            if payload["source_id"] in nodes and payload["target_id"] in nodes:
                edges.append(payload)
        return "ok", GraphData(nodes=nodes, edges=edges)


def graph_status(configured_path: Path) -> dict[str, Any]:
    with open_graph_readonly(configured_path) as opened:
        if opened is None:
            return {
                "status": "source_unavailable",
                "error": "source_unavailable",
                "mode": "live",
                "detail": (
                    "Knowledge Graph snapshot not found; build it with "
                    "python -m pbi_monitor_reader.kg_build"
                ),
                "warning": GRAPH_WARNING,
            }
        _db, _sqlite_path, meta = opened
        counts_nodes = json.loads(meta.get("counts_by_node_kind") or "{}")
        counts_edges = json.loads(meta.get("counts_by_edge_kind") or "{}")
        return {
            "status": "ok",
            "mode": "live",
            "schema_version": meta.get("schema_version"),
            "graph_hash": meta.get("graph_hash"),
            "built_at": meta.get("built_at"),
            "source_mode": meta.get("source_mode"),
            "node_count": int(meta.get("node_count") or 0),
            "edge_count": int(meta.get("edge_count") or 0),
            "counts_by_node_kind": counts_nodes,
            "counts_by_edge_kind": counts_edges,
            "warning": GRAPH_WARNING,
        }


def _fts_query(query: str) -> str:
    tokens = _TOKEN_RE.findall(query)
    cleaned = [token.casefold() for token in tokens if token]
    if not cleaned:
        return ""
    return " AND ".join(f'"{token}"*' for token in cleaned)


def graph_search(
    configured_path: Path,
    query: object,
    *,
    kind: object = None,
    max_rows: object = DEFAULT_SEARCH_MAX_ROWS,
) -> dict[str, Any]:
    text = validate_query(query)
    canonical_kind = validate_kind(kind)
    limit = validate_max_rows(max_rows)
    with open_graph_readonly(configured_path) as opened:
        if opened is None:
            return {
                "status": "source_unavailable",
                "error": "source_unavailable",
                "query": text,
                "items": [],
                "count": 0,
                "truncated": False,
                "warning": GRAPH_WARNING,
            }
        db, _sqlite_path, _meta = opened
        ordered: list[dict[str, Any]] = []
        seen: set[str] = set()

        def add(row: sqlite3.Row, matched_by: str) -> None:
            node_id = row["node_id"]
            if node_id in seen:
                return
            if canonical_kind and row["kind"] != canonical_kind:
                return
            seen.add(node_id)
            item = _node_payload(row)
            item["matched_by"] = matched_by
            ordered.append(item)

        lowered = text.casefold()
        exact_rows = db.execute(
            "SELECT node_id, kind, name, schema_name, summary, attributes_json "
            "FROM kg_nodes WHERE lower(node_id) = ? OR lower(name) = ? "
            "ORDER BY node_id ASC LIMIT 50",
            (lowered, lowered),
        ).fetchall()
        for row in exact_rows:
            add(row, "exact")

        fts = _fts_query(text)
        if fts:
            try:
                fts_rows = db.execute(
                    "SELECT n.node_id, n.kind, n.name, n.schema_name, n.summary, "
                    "n.attributes_json FROM kg_nodes_fts f JOIN kg_nodes n "
                    "ON n.node_id = f.node_id WHERE kg_nodes_fts MATCH ? "
                    "ORDER BY bm25(kg_nodes_fts), n.node_id LIMIT 100",
                    (fts,),
                ).fetchall()
            except sqlite3.Error:
                fts_rows = []
            for row in fts_rows:
                add(row, "fts")

        like = "%" + lowered.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        like_rows = db.execute(
            "SELECT node_id, kind, name, schema_name, summary, attributes_json "
            "FROM kg_nodes WHERE lower(node_id) LIKE ? ESCAPE '\\' "
            "OR lower(name) LIKE ? ESCAPE '\\' "
            "OR lower(summary) LIKE ? ESCAPE '\\' "
            "OR lower(COALESCE(schema_name, '')) LIKE ? ESCAPE '\\' "
            "ORDER BY kind, name, node_id LIMIT 100",
            (like, like, like, like),
        ).fetchall()
        for row in like_rows:
            add(row, "substring")

        truncated = len(ordered) > limit
        return {
            "status": "ok" if ordered else "no_matching_evidence",
            "query": text,
            "kind": canonical_kind,
            "items": ordered[:limit],
            "count": len(ordered),
            "truncated": truncated,
            "warning": GRAPH_WARNING,
        }


def graph_neighbors(
    configured_path: Path,
    node_id: object,
    *,
    direction: object = "both",
    edge_kind: object = None,
    max_rows: object = DEFAULT_NEIGHBORS_MAX_ROWS,
) -> dict[str, Any]:
    canonical_id = validate_node_id(node_id)
    canonical_direction = validate_direction(direction)
    canonical_edge_kind = validate_edge_kind(edge_kind)
    limit = validate_max_rows(max_rows)
    status, data = load_graph_data(configured_path)
    if status != "ok" or data is None:
        return {
            "status": status,
            "error": status,
            "node_id": canonical_id,
            "node": None,
            "neighbors": [],
            "edges": [],
            "truncated": False,
            "warning": GRAPH_WARNING,
        }
    node = data.nodes.get(canonical_id)
    if node is None:
        return {
            "status": "not_found",
            "node_id": canonical_id,
            "node": None,
            "neighbors": [],
            "edges": [],
            "truncated": False,
            "warning": GRAPH_WARNING,
        }
    entries: list[dict[str, Any]] = []
    for edge in data.edges:
        if canonical_edge_kind and edge["kind"] != canonical_edge_kind:
            continue
        if edge["source_id"] == canonical_id and canonical_direction in ("out", "both"):
            neighbor = data.nodes.get(edge["target_id"])
            if neighbor:
                entries.append(
                    {"direction": "out", "edge": edge, "neighbor": neighbor}
                )
        if edge["target_id"] == canonical_id and canonical_direction in ("in", "both"):
            neighbor = data.nodes.get(edge["source_id"])
            if neighbor:
                entries.append({"direction": "in", "edge": edge, "neighbor": neighbor})
    entries.sort(
        key=lambda item: (
            item["neighbor"]["node_id"],
            item["edge"]["kind"],
            item["direction"],
        )
    )
    truncated = len(entries) > limit
    bounded = entries[:limit]
    return {
        "status": "ok",
        "node_id": canonical_id,
        "node": node,
        "direction": canonical_direction,
        "edge_kind": canonical_edge_kind,
        "neighbors": [item["neighbor"] for item in bounded],
        "edges": [
            {**item["edge"], "direction": item["direction"], "neighbor_id": item["neighbor"]["node_id"]}
            for item in bounded
        ],
        "count": len(entries),
        "truncated": truncated,
        "warning": GRAPH_WARNING,
    }


def resolve_node_selector(
    data: GraphData, selector: str
) -> dict[str, Any]:
    """Resolve an exact node_id or a human-friendly name/attribute selector."""
    cleaned = selector.strip()
    if cleaned in data.nodes:
        return {"status": "ok", "node_id": cleaned, "matched_by": "node_id", "candidates": []}
    lowered = cleaned.casefold()
    by_id = [node_id for node_id in data.nodes if node_id.casefold() == lowered]
    if len(by_id) == 1:
        return {"status": "ok", "node_id": by_id[0], "matched_by": "node_id", "candidates": []}
    by_name = [
        node_id
        for node_id, node in data.nodes.items()
        if str(node["name"]).casefold() == lowered
    ]
    if len(by_name) == 1:
        return {"status": "ok", "node_id": by_name[0], "matched_by": "name", "candidates": []}
    by_attr = [
        node_id
        for node_id, node in data.nodes.items()
        if any(str(value).casefold() == lowered for value in node["attributes"].values())
    ]
    if len(by_attr) == 1:
        return {"status": "ok", "node_id": by_attr[0], "matched_by": "attribute", "candidates": []}
    suffix_matches = [
        node_id
        for node_id, node in data.nodes.items()
        if node_id.casefold().endswith(":" + lowered)
        or node_id.casefold().endswith("/" + lowered)
        or str(node["name"]).casefold().endswith("." + lowered)
    ]
    if len(suffix_matches) == 1:
        return {
            "status": "ok",
            "node_id": suffix_matches[0],
            "matched_by": "suffix",
            "candidates": [],
        }
    substring_matches = [
        {
            "node_id": node_id,
            "kind": node["kind"],
            "name": node["name"],
        }
        for node_id, node in data.nodes.items()
        if lowered in node_id.casefold() or lowered in str(node["name"]).casefold()
    ]
    for pool in (by_id, by_name, by_attr, suffix_matches):
        if len(pool) > 1:
            return {
                "status": "ambiguous",
                "node_id": None,
                "matched_by": None,
                "candidates": [
                    {
                        "node_id": node_id,
                        "kind": data.nodes[node_id]["kind"],
                        "name": data.nodes[node_id]["name"],
                    }
                    for node_id in sorted(pool)
                ],
            }
    if len(substring_matches) == 1:
        match = substring_matches[0]
        return {
            "status": "ok",
            "node_id": match["node_id"],
            "matched_by": "substring",
            "candidates": [],
        }
    if len(substring_matches) > 1:
        return {
            "status": "ambiguous",
            "node_id": None,
            "matched_by": None,
            "candidates": sorted(substring_matches, key=lambda item: item["node_id"])[:25],
        }
    return {"status": "not_found", "node_id": None, "matched_by": None, "candidates": []}
