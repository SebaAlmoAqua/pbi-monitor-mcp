"""Bounded, cycle-safe Knowledge Graph impact analysis and lineage traversal."""

from __future__ import annotations

from collections import Counter, deque
from pathlib import Path
from typing import Any

from .contracts import GraphValidationError
from .kg_query import (
    GRAPH_WARNING,
    GraphData,
    load_graph_data,
    resolve_node_selector,
    validate_max_rows,
    validate_node_id,
)

MODES = ("reverse", "forward", "both", "shortest_path")
MAX_DEPTH_LIMIT = 6
DEFAULT_MAX_DEPTH = 4
DEFAULT_MAX_NODES = 200
MAX_NODES_LIMIT = 300
HUB_KINDS = frozenset({"workspace", "gateway", "sql_host", "model_column"})
DEFAULT_HUB_DEGREE_THRESHOLD = 20


def is_hub_node(
    kind: str,
    traversal_degree: int,
    *,
    degree_threshold: int = DEFAULT_HUB_DEGREE_THRESHOLD,
) -> bool:
    """Return whether a node is a hub kind or has high traversal degree."""
    return kind in HUB_KINDS or traversal_degree >= degree_threshold


def validate_mode(mode: object) -> str:
    if not isinstance(mode, str) or mode not in MODES:
        raise GraphValidationError(
            "invalid_mode", f"mode must be one of: {', '.join(MODES)}"
        )
    return mode


def validate_max_depth(value: object) -> int:
    if type(value) is not int or not 1 <= value <= MAX_DEPTH_LIMIT:
        raise GraphValidationError(
            "invalid_max_depth",
            f"max_depth must be an integer between 1 and {MAX_DEPTH_LIMIT}",
        )
    return value


def validate_max_nodes(value: object) -> int:
    if type(value) is not int or not 1 <= value <= MAX_NODES_LIMIT:
        raise GraphValidationError(
            "invalid_max_nodes",
            f"max_nodes must be an integer between 1 and {MAX_NODES_LIMIT}",
        )
    return value


def validate_include_hubs(value: object) -> bool:
    if type(value) is not bool:
        raise GraphValidationError("invalid_include_hubs", "include_hubs must be a boolean")
    return value


def validate_target_node_id(target: object, mode: str) -> str | None:
    if mode != "shortest_path":
        if target is not None:
            raise GraphValidationError(
                "invalid_target_node_id",
                "target_node_id is only allowed when mode is 'shortest_path'",
            )
        return None
    if target is None:
        raise GraphValidationError(
            "invalid_target_node_id",
            "target_node_id is required when mode is 'shortest_path'",
        )
    return validate_node_id(target, field="target_node_id")


def _adjacency(
    data: GraphData,
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, list[dict[str, Any]]]]:
    outgoing: dict[str, list[dict[str, Any]]] = {node_id: [] for node_id in data.nodes}
    incoming: dict[str, list[dict[str, Any]]] = {node_id: [] for node_id in data.nodes}
    for edge in data.edges:
        outgoing.setdefault(edge["source_id"], []).append(edge)
        incoming.setdefault(edge["target_id"], []).append(edge)
    return outgoing, incoming


def _impact_summary(nodes: list[dict[str, Any]]) -> dict[str, int]:
    return dict(sorted(Counter(node["kind"] for node in nodes).items()))


def _traversal_degree(
    outgoing: dict[str, list[dict[str, Any]]],
    incoming: dict[str, list[dict[str, Any]]],
    node_id: str,
) -> int:
    neighbors = {edge["target_id"] for edge in outgoing.get(node_id, ())}
    neighbors.update(edge["source_id"] for edge in incoming.get(node_id, ()))
    neighbors.discard(node_id)
    return len(neighbors)


def _empty(
    status: str,
    *,
    mode: str,
    selector: str,
    start_node_id: str | None,
    target_node_id: str | None,
    depth: int,
    nodes_limit: int,
    include_hubs: bool,
    candidates: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "status": status,
        "mode": mode,
        "selector": selector,
        "node_id": start_node_id,
        "target_node_id": target_node_id,
        "node": None,
        "nodes": [],
        "edges": [],
        "path": [],
        "steps": [],
        "impact_summary": {},
        "candidates": candidates or [],
        "truncated": False,
        "hub_skipped": [],
        "edges_examined": 0,
        "max_depth": depth,
        "max_nodes": nodes_limit,
        "include_hubs": include_hubs,
        "warning": GRAPH_WARNING,
    }


def _traverse(
    data: GraphData,
    start_id: str,
    mode: str,
    max_depth: int,
    max_nodes: int,
    include_hubs: bool,
) -> dict[str, Any]:
    outgoing, incoming = _adjacency(data)
    visited: set[str] = {start_id}
    nodes: dict[str, dict[str, Any]] = {start_id: data.nodes[start_id]}
    edges: dict[tuple[str, str, str], dict[str, Any]] = {}
    hub_skipped: set[str] = set()
    edges_examined = 0
    truncated = False
    queue: deque[tuple[str, int]] = deque([(start_id, 0)])

    def add_edge(edge: dict[str, Any]) -> None:
        edges.setdefault(
            (edge["source_id"], edge["target_id"], edge["kind"]), edge
        )

    def try_visit(neighbor_id: str, depth: int, edge: dict[str, Any]) -> None:
        nonlocal truncated
        if neighbor_id not in data.nodes or neighbor_id == start_id:
            return
        if depth + 1 > max_depth:
            return
        if neighbor_id in visited:
            add_edge(edge)
            return
        if len(visited) >= max_nodes:
            truncated = True
            return
        visited.add(neighbor_id)
        nodes[neighbor_id] = data.nodes[neighbor_id]
        add_edge(edge)
        queue.append((neighbor_id, depth + 1))

    while queue:
        current, depth = queue.popleft()
        if depth >= max_depth:
            continue
        if (
            current != start_id
            and not include_hubs
            and is_hub_node(
                data.nodes[current]["kind"],
                _traversal_degree(outgoing, incoming, current),
            )
        ):
            hub_skipped.add(current)
            continue
        steps: list[tuple[str, dict[str, Any]]] = []
        if mode in ("forward", "both"):
            for edge in outgoing.get(current, ()):
                steps.append((edge["target_id"], edge))
        if mode in ("reverse", "both"):
            for edge in incoming.get(current, ()):
                steps.append((edge["source_id"], edge))
        for neighbor_id, edge in sorted(
            steps, key=lambda item: (item[0], item[1]["kind"])
        ):
            edges_examined += 1
            try_visit(neighbor_id, depth, edge)
        if mode == "reverse":
            for edge in outgoing.get(current, ()):
                if edge["kind"] == "belongs_to_workspace":
                    edges_examined += 1
                    try_visit(edge["target_id"], depth, edge)

    ordered_nodes = [nodes[node_id] for node_id in sorted(nodes)]
    ordered_edges = [edges[key] for key in sorted(edges)]
    return {
        "status": "ok",
        "nodes": ordered_nodes,
        "edges": ordered_edges,
        "path": [],
        "steps": [],
        "impact_summary": _impact_summary(ordered_nodes),
        "truncated": truncated,
        "hub_skipped": sorted(hub_skipped),
        "edges_examined": edges_examined,
    }


def _shortest_path(
    data: GraphData,
    start_id: str,
    target_id: str,
    max_depth: int,
    max_nodes: int,
    include_hubs: bool,
) -> dict[str, Any]:
    outgoing, incoming = _adjacency(data)
    if start_id == target_id:
        node = data.nodes[start_id]
        return {
            "status": "ok",
            "nodes": [node],
            "edges": [],
            "path": [start_id],
            "steps": [],
            "impact_summary": _impact_summary([node]),
            "truncated": False,
            "hub_skipped": [],
            "edges_examined": 0,
        }
    visited: set[str] = {start_id}
    queue: deque[tuple[str, int, list[str], list[dict[str, Any]]]] = deque(
        [(start_id, 0, [start_id], [])]
    )
    hub_skipped: set[str] = set()
    edges_examined = 0
    truncated = False
    while queue:
        current, depth, path_nodes, path_steps = queue.popleft()
        if depth >= max_depth:
            continue
        steps: list[dict[str, Any]] = []
        for edge in outgoing.get(current, ()):
            steps.append(
                {
                    "neighbor_id": edge["target_id"],
                    "direction": "out",
                    "edge": edge,
                }
            )
        for edge in incoming.get(current, ()):
            steps.append(
                {
                    "neighbor_id": edge["source_id"],
                    "direction": "in",
                    "edge": edge,
                }
            )
        for step in sorted(
            steps, key=lambda item: (item["neighbor_id"], item["edge"]["kind"])
        ):
            neighbor_id = step["neighbor_id"]
            edge = step["edge"]
            edges_examined += 1
            if neighbor_id in visited or neighbor_id not in data.nodes:
                continue
            if len(visited) >= max_nodes:
                truncated = True
                continue
            new_step = {
                "from_node_id": current,
                "to_node_id": neighbor_id,
                "direction": step["direction"],
                "edge_kind": edge["kind"],
                "confidence": edge["confidence"],
                "detail": edge["detail"],
            }
            new_nodes = [*path_nodes, neighbor_id]
            new_steps = [*path_steps, new_step]
            if neighbor_id == target_id:
                edge_payloads = [
                    {
                        "source_id": item["from_node_id"]
                        if item["direction"] == "out"
                        else item["to_node_id"],
                        "target_id": item["to_node_id"]
                        if item["direction"] == "out"
                        else item["from_node_id"],
                        "kind": item["edge_kind"],
                        "confidence": item["confidence"],
                        "detail": item["detail"],
                    }
                    for item in new_steps
                ]
                nodes_payload = [data.nodes[node_id] for node_id in new_nodes]
                return {
                    "status": "ok",
                    "nodes": nodes_payload,
                    "edges": edge_payloads,
                    "path": new_nodes,
                    "steps": new_steps,
                    "impact_summary": _impact_summary(nodes_payload),
                    "truncated": truncated,
                    "hub_skipped": sorted(hub_skipped),
                    "edges_examined": edges_examined,
                }
            if not include_hubs and is_hub_node(
                data.nodes[neighbor_id]["kind"],
                _traversal_degree(outgoing, incoming, neighbor_id),
            ):
                visited.add(neighbor_id)
                hub_skipped.add(neighbor_id)
                continue
            visited.add(neighbor_id)
            queue.append((neighbor_id, depth + 1, new_nodes, new_steps))
    return {
        "status": "no_path",
        "nodes": [],
        "edges": [],
        "path": [],
        "steps": [],
        "impact_summary": {},
        "truncated": truncated,
        "hub_skipped": sorted(hub_skipped),
        "edges_examined": edges_examined,
    }


def graph_impact(
    configured_path: Path,
    node_id: object,
    *,
    mode: object = "reverse",
    target_node_id: object = None,
    max_depth: object = DEFAULT_MAX_DEPTH,
    max_nodes: object = DEFAULT_MAX_NODES,
    include_hubs: object = False,
) -> dict[str, Any]:
    """Compute bounded blast radius, lineage, or shortest path.

    ``node_id`` accepts an exact graph node_id or a friendly selector such as a
    host (``172.18.121.125``), SQL table (``proc_packs``), Synapse view
    (``IND.vMB51Consumos``), or SharePoint Excel file name.
    """
    selector = validate_node_id(node_id, field="node_id")
    normalized_mode = validate_mode(mode)
    normalized_target = validate_target_node_id(target_node_id, normalized_mode)
    depth_limit = validate_max_depth(max_depth)
    node_limit = validate_max_nodes(max_nodes)
    hubs_flag = validate_include_hubs(include_hubs)

    status, data = load_graph_data(configured_path)
    if status != "ok" or data is None:
        return _empty(
            status,
            mode=normalized_mode,
            selector=selector,
            start_node_id=None,
            target_node_id=normalized_target,
            depth=depth_limit,
            nodes_limit=node_limit,
            include_hubs=hubs_flag,
        )
    resolved = resolve_node_selector(data, selector)
    if resolved["status"] != "ok":
        return _empty(
            resolved["status"],
            mode=normalized_mode,
            selector=selector,
            start_node_id=None,
            target_node_id=normalized_target,
            depth=depth_limit,
            nodes_limit=node_limit,
            include_hubs=hubs_flag,
            candidates=resolved.get("candidates") or [],
        )
    start_id = str(resolved["node_id"])
    if normalized_mode == "shortest_path":
        assert normalized_target is not None
        target_resolved = resolve_node_selector(data, normalized_target)
        if target_resolved["status"] != "ok":
            return _empty(
                "not_found" if target_resolved["status"] == "not_found" else target_resolved["status"],
                mode=normalized_mode,
                selector=selector,
                start_node_id=start_id,
                target_node_id=normalized_target,
                depth=depth_limit,
                nodes_limit=node_limit,
                include_hubs=hubs_flag,
                candidates=target_resolved.get("candidates") or [],
            )
        result = _shortest_path(
            data,
            start_id,
            str(target_resolved["node_id"]),
            depth_limit,
            node_limit,
            hubs_flag,
        )
    else:
        result = _traverse(
            data, start_id, normalized_mode, depth_limit, node_limit, hubs_flag
        )
    return {
        "status": result["status"],
        "mode": normalized_mode,
        "selector": selector,
        "matched_by": resolved.get("matched_by"),
        "node_id": start_id,
        "target_node_id": normalized_target,
        "node": data.nodes[start_id],
        "nodes": result["nodes"],
        "edges": result["edges"],
        "path": result["path"],
        "steps": result["steps"],
        "impact_summary": result["impact_summary"],
        "candidates": [],
        "truncated": result["truncated"],
        "hub_skipped": result["hub_skipped"],
        "edges_examined": result["edges_examined"],
        "max_depth": depth_limit,
        "max_nodes": node_limit,
        "include_hubs": hubs_flag,
        "warning": GRAPH_WARNING,
    }
