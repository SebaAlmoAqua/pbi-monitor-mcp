"""Pure domain types and canonical IDs for the PBI structural Knowledge Graph."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from .incident_memory import graph_db_path, graph_out_dir, pbi_home

SCHEMA_VERSION = "1.1"
READABLE_SCHEMA_VERSIONS = frozenset({"1.0", "1.1"})
CONFIDENCE_LEVELS = ("exact", "inferred", "hint")

NODE_KINDS = (
    "workspace",
    "report",
    "dataset",
    "model_table",
    "sql_host",
    "sql_object",
    "synapse_view",
    "sharepoint_file",
    "excel_sheet",
    "pbi_dataset",
    "gateway",
    "other_source",
    "model_column",
    "measure",
    "relationship",
)

EDGE_KINDS = (
    "belongs_to_workspace",
    "uses_dataset",
    "has_table",
    "reads_from",
    "contains_sheet",
    "hosted_on",
    "uses_gateway",
    "has_column",
    "has_measure",
    "measure_references",
    "relates_columns",
)

# Direction flags used by impact analysis:
# impact_forward  -> traversed when following dependencies downstream (dataset -> upstream)
# impact_reverse  -> traversed when propagating failure upstream -> dependents
EDGE_IMPACT_FLAGS: dict[str, dict[str, bool]] = {
    "belongs_to_workspace": {"impact_forward": True, "impact_reverse": True},
    "uses_dataset": {"impact_forward": True, "impact_reverse": True},
    "has_table": {"impact_forward": True, "impact_reverse": True},
    "reads_from": {"impact_forward": True, "impact_reverse": True},
    "contains_sheet": {"impact_forward": True, "impact_reverse": True},
    "hosted_on": {"impact_forward": True, "impact_reverse": True},
    "uses_gateway": {"impact_forward": True, "impact_reverse": True},
    "has_column": {"impact_forward": True, "impact_reverse": True},
    "has_measure": {"impact_forward": True, "impact_reverse": True},
    "measure_references": {"impact_forward": True, "impact_reverse": True},
    "relates_columns": {"impact_forward": True, "impact_reverse": True},
}


@dataclass(frozen=True)
class GraphNode:
    node_id: str
    kind: str
    name: str
    schema_name: str | None = None
    summary: str = ""
    attributes: tuple[tuple[str, str], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "kind": self.kind,
            "name": self.name,
            "schema_name": self.schema_name,
            "summary": self.summary,
            "attributes": {key: value for key, value in self.attributes},
            "impact_follow": "reverse",
        }


@dataclass(frozen=True)
class GraphEdge:
    source_id: str
    target_id: str
    kind: str
    confidence: str = "exact"
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        flags = EDGE_IMPACT_FLAGS.get(self.kind, {"impact_forward": True, "impact_reverse": True})
        return {
            "source_id": self.source_id,
            "target_id": self.target_id,
            "kind": self.kind,
            "confidence": self.confidence,
            "detail": self.detail,
            "impact_forward": flags["impact_forward"],
            "impact_reverse": flags["impact_reverse"],
        }


@dataclass(frozen=True)
class GraphSnapshotMeta:
    schema_version: str
    graph_hash: str
    built_at: str
    source_mode: str
    node_count: int
    edge_count: int
    counts_by_node_kind: dict[str, int]
    counts_by_edge_kind: dict[str, int]


def canonical_graph_hash(nodes: list[GraphNode], edges: list[GraphEdge]) -> str:
    """Deterministic SHA-256 digest over canonically ordered graph data."""
    payload = {
        "nodes": [
            {
                "node_id": node.node_id,
                "kind": node.kind,
                "name": node.name,
                "schema_name": node.schema_name,
                "summary": node.summary,
                "attributes": sorted([first, second] for first, second in node.attributes),
            }
            for node in sorted(nodes, key=lambda item: item.node_id)
        ],
        "edges": [
            {
                "source_id": edge.source_id,
                "target_id": edge.target_id,
                "kind": edge.kind,
                "confidence": edge.confidence,
                "detail": edge.detail,
                "impact_forward": EDGE_IMPACT_FLAGS.get(edge.kind, {}).get("impact_forward", True),
                "impact_reverse": EDGE_IMPACT_FLAGS.get(edge.kind, {}).get("impact_reverse", True),
            }
            for edge in sorted(
                edges, key=lambda item: (item.source_id, item.target_id, item.kind)
            )
        ],
    }
    encoded = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


__all__ = [
    "CONFIDENCE_LEVELS",
    "EDGE_IMPACT_FLAGS",
    "EDGE_KINDS",
    "NODE_KINDS",
    "READABLE_SCHEMA_VERSIONS",
    "SCHEMA_VERSION",
    "GraphEdge",
    "GraphNode",
    "GraphSnapshotMeta",
    "canonical_graph_hash",
    "graph_db_path",
    "graph_out_dir",
    "pbi_home",
]
