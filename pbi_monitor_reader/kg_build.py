"""Build the structural PBI Knowledge Graph from fabric_inventory.json (+ TMDL)."""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from collections.abc import Iterable, Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import Config
from .contracts import GraphStoreError
from .incident_memory import graph_out_dir
from .kg_model import (
    SCHEMA_VERSION,
    GraphEdge,
    GraphNode,
    GraphSnapshotMeta,
    canonical_graph_hash,
)
from .kg_sqlite import write_graph_snapshot

_SQL_REF_RE = re.compile(
    r"\b(?:FROM|JOIN)\s+("
    r"(?:\[[^\]]+\]|[A-Za-z_][A-Za-z0-9_]*)"
    r"(?:\s*\.\s*(?:\[[^\]]+\]|[A-Za-z_][A-Za-z0-9_]*)){0,2}"
    r")",
    re.IGNORECASE,
)
_SQL_KEYWORDS = frozenset(
    {
        "select",
        "from",
        "join",
        "where",
        "group",
        "order",
        "having",
        "union",
        "all",
        "lateral",
        "values",
        "openjson",
        "string_split",
        "generate_series",
        "dual",
        "on",
        "as",
    }
)
_NON_ALNUM_RE = re.compile(r"[^A-Za-z0-9]+")


def _utc_now() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _clean_identifier(value: str) -> str:
    return value.replace("[", "").replace("]", "").strip()


def extract_sql_objects(native_query: str | None) -> list[tuple[str | None, str | None, str]]:
    """Extract referenced table/view names after FROM/JOIN as (db, schema, object)."""
    if not isinstance(native_query, str) or not native_query.strip():
        return []
    found: list[tuple[str | None, str | None, str]] = []
    seen: set[tuple[str, str, str]] = set()
    for match in _SQL_REF_RE.finditer(native_query):
        raw = match.group(1)
        parts = [_clean_identifier(part) for part in raw.split(".")]
        parts = [part for part in parts if part]
        if not parts:
            continue
        obj = parts[-1]
        if not obj or not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", obj):
            continue
        if obj.casefold() in _SQL_KEYWORDS:
            continue
        db = parts[-3] if len(parts) >= 3 else None
        schema = parts[-2] if len(parts) >= 2 else None
        key = ((db or "").lower(), (schema or "").lower(), obj.lower())
        if key in seen:
            continue
        seen.add(key)
        found.append((db, schema, obj))
    return found


def _safe_node_part(value: str, limit: int = 120) -> str:
    cleaned = " ".join(str(value or "").split())
    return cleaned[:limit] if cleaned else "unknown"


def _slug(value: str) -> str:
    return _NON_ALNUM_RE.sub("-", str(value or "")).strip("-").lower() or "unknown"


def _site_from_url(site_url: str | None, url: str | None) -> str:
    candidate = str(site_url or "").strip()
    if candidate:
        parts = [part for part in candidate.rstrip("/").split("/") if part]
        if parts:
            return parts[-1]
    if url:
        parts = [part for part in str(url).split("/") if part]
        for index, part in enumerate(parts):
            if part.lower() == "sites" and index + 1 < len(parts):
                return parts[index + 1]
    return "local"


def _basename(path_or_url: str | None) -> str:
    text = str(path_or_url or "").strip()
    if not text:
        return ""
    text = text.split("?", 1)[0]
    parts = re.split(r"[\\/]", text)
    return parts[-1] if parts else text


def _model_dirs(dataset: Mapping[str, Any], definitions_root: Path | None) -> list[Path]:
    """Candidate model definition directories for a dataset (cached path first)."""
    raw_path = dataset.get("definition_path")
    candidates: list[Path] = []
    if isinstance(raw_path, str) and raw_path.strip():
        candidate = Path(raw_path)
        candidates.append(candidate)
        # Remap a stale absolute definition_path by its trailing segments.
        parts = candidate.parts
        if definitions_root is not None and len(parts) >= 2:
            candidates.append(definitions_root / parts[-2] / parts[-1])
    return candidates


def _definition_sources(dataset: dict[str, Any], definitions_root: Path | None) -> list[dict[str, Any]]:
    # Parsed local definitions win over stale inline inventory sources because
    # only they carry TMDL columns and measures.
    candidates = _model_dirs(dataset, definitions_root)
    if candidates:
        try:
            from .fabric.definitions import parse_model_definition
        except Exception:
            parse_model_definition = None  # type: ignore[assignment]
        if parse_model_definition is not None:
            for candidate in candidates:
                try:
                    if candidate.is_dir():
                        parsed = parse_model_definition(candidate)
                        if isinstance(parsed, list) and parsed:
                            return [item for item in parsed if isinstance(item, dict)]
                except Exception:
                    continue
    sources = dataset.get("sources")
    if isinstance(sources, list) and sources:
        return [item for item in sources if isinstance(item, dict)]
    return []


def _definition_relationships(
    dataset: dict[str, Any], definitions_root: Path | None
) -> list[dict[str, Any]]:
    candidates = _model_dirs(dataset, definitions_root)
    if not candidates:
        return []
    try:
        from .fabric.definitions import parse_model_relationships
    except Exception:
        return []
    for candidate in candidates:
        try:
            if candidate.is_dir():
                parsed = parse_model_relationships(candidate)
                if isinstance(parsed, list):
                    return [item for item in parsed if isinstance(item, dict)]
        except Exception:
            continue
    return []


def _model_column_id(dataset_id: str, table: str, column: str) -> str:
    return (
        f"model_column:{_safe_node_part(dataset_id)}:"
        f"{_safe_node_part(table, 120)}:{_safe_node_part(column, 120)}"
    )


def _measure_id(dataset_id: str, table: str, measure: str) -> str:
    return (
        f"measure:{_safe_node_part(dataset_id)}:"
        f"{_safe_node_part(table, 120)}:{_safe_node_part(measure, 120)}"
    )


_COLUMN_REF_RE = re.compile(
    r"^(?:'((?:[^']|'')+)'|([^\[]+?))\s*\[\s*([^\]]+?)\s*\]$"
)


def _split_column_ref(ref: str) -> tuple[str, str] | None:
    match = _COLUMN_REF_RE.match(str(ref or "").strip())
    if not match:
        return None
    table = match.group(1).replace("''", "'") if match.group(1) is not None else match.group(2)
    column = match.group(3)
    return (table.strip(), column.strip()) if table and column else None


class _GraphCollector:
    def __init__(self) -> None:
        self.nodes: dict[str, GraphNode] = {}
        self.edges: dict[tuple[str, str, str], GraphEdge] = {}

    def add_node(
        self,
        node_id: str,
        kind: str,
        name: str,
        *,
        schema_name: str | None = None,
        summary: str = "",
        attributes: Mapping[str, str] | None = None,
    ) -> str:
        attrs = tuple(sorted((str(k), str(v)) for k, v in (attributes or {}).items()))
        existing = self.nodes.get(node_id)
        if existing is not None:
            merged = dict(existing.attributes)
            for key, value in attrs:
                merged.setdefault(key, value)
            self.nodes[node_id] = GraphNode(
                node_id=existing.node_id,
                kind=existing.kind,
                name=existing.name,
                schema_name=existing.schema_name,
                summary=existing.summary or summary,
                attributes=tuple(sorted(merged.items())),
            )
            return node_id
        self.nodes[node_id] = GraphNode(
            node_id=node_id,
            kind=kind,
            name=name[:200],
            schema_name=schema_name,
            summary=summary[:600],
            attributes=attrs,
        )
        return node_id

    def add_edge(self, source_id: str, target_id: str, kind: str, *, confidence: str = "exact", detail: str = "") -> None:
        if source_id not in self.nodes or target_id not in self.nodes:
            return
        key = (source_id, target_id, kind)
        if key not in self.edges:
            self.edges[key] = GraphEdge(source_id, target_id, kind, confidence, detail[:300])


def build_graph(
    inventory: Mapping[str, Any],
    *,
    definitions_root: str | Path | None = None,
    source_mode: str = "live",
) -> tuple[list[GraphNode], list[GraphEdge], GraphSnapshotMeta]:
    """Build nodes, edges, and snapshot metadata from an inventory mapping."""
    collector = _GraphCollector()
    definitions_dir = Path(definitions_root) if definitions_root else None
    datasets = inventory.get("datasets") if isinstance(inventory, Mapping) else None
    if not isinstance(datasets, list):
        datasets = []

    for dataset in datasets:
        if not isinstance(dataset, Mapping):
            continue
        dataset_id = str(dataset.get("dataset_id") or "").strip()
        if not dataset_id:
            continue
        dataset_name = str(dataset.get("dataset_name") or dataset_id)
        workspace_name = str(dataset.get("workspace_name") or dataset.get("workspace_id") or "unknown")
        workspace_id = str(dataset.get("workspace_id") or "")

        ws_node = collector.add_node(
            f"workspace:{_safe_node_part(workspace_name)}",
            "workspace",
            workspace_name,
            summary=f"Power BI workspace {workspace_name}",
            attributes={"workspace_id": workspace_id} if workspace_id else None,
        )
        ds_node = collector.add_node(
            f"dataset:{_safe_node_part(dataset_id)}",
            "dataset",
            dataset_name,
            summary=(
                f"Power BI dataset {dataset_name} in workspace {workspace_name}; "
                f"refreshable={dataset.get('is_refreshable')}"
            ),
            attributes={
                "dataset_id": dataset_id,
                "dataset_name": dataset_name,
                "workspace_name": workspace_name,
                "workspace_id": workspace_id,
                "is_refreshable": str(dataset.get("is_refreshable")),
            },
        )
        collector.add_edge(ds_node, ws_node, "belongs_to_workspace")

        reports = dataset.get("reports")
        if isinstance(reports, list):
            for report_name in reports:
                if not isinstance(report_name, str) or not report_name.strip():
                    continue
                report_node = collector.add_node(
                    f"report:{_safe_node_part(workspace_name)}/{_safe_node_part(report_name)}",
                    "report",
                    report_name,
                    summary=f"Power BI report {report_name} in workspace {workspace_name}",
                    attributes={"workspace_name": workspace_name, "dataset_id": dataset_id},
                )
                collector.add_edge(report_node, ds_node, "uses_dataset")
                collector.add_edge(report_node, ws_node, "belongs_to_workspace")

        datasources = dataset.get("datasources")
        if isinstance(datasources, list):
            for datasource in datasources:
                if not isinstance(datasource, Mapping):
                    continue
                gateway_id = str(datasource.get("gatewayId") or "").strip()
                if not gateway_id:
                    continue
                gateway_node = collector.add_node(
                    f"gateway:{_safe_node_part(gateway_id)}",
                    "gateway",
                    gateway_id,
                    summary=f"On-premises data gateway {gateway_id}",
                    attributes={
                        "gateway_id": gateway_id,
                        "datasource_type": str(datasource.get("datasourceType") or ""),
                    },
                )
                collector.add_edge(
                    ds_node,
                    gateway_node,
                    "uses_gateway",
                    detail=str(datasource.get("datasourceType") or "datasource"),
                )

        measure_nodes: dict[str, str] = {}
        measure_refs: list[tuple[str, Mapping[str, Any]]] = []
        for source in _definition_sources(dict(dataset), definitions_dir):
            model_table = str(source.get("model_table") or "").strip()
            if not model_table:
                continue
            kind = str(source.get("kind") or "other").strip().lower()
            columns = source.get("columns") if isinstance(source.get("columns"), list) else []
            column_names = [str(col) for col in columns if isinstance(col, str)]
            columns_attr = ", ".join(column_names[:30])[:800]
            table_node = collector.add_node(
                f"model_table:{_safe_node_part(dataset_id)}:{_safe_node_part(model_table, 120)}",
                "model_table",
                model_table,
                summary=(
                    f"Model table {model_table} in dataset {dataset_name} "
                    f"(source_kind={kind}, columns={len(column_names)})"
                ),
                attributes={
                    "dataset_id": dataset_id,
                    "dataset_name": dataset_name,
                    "source_kind": kind,
                    "columns": columns_attr,
                },
            )
            collector.add_edge(ds_node, table_node, "has_table")

            for column in source.get("tmdl_columns") or []:
                if not isinstance(column, Mapping):
                    continue
                column_name = str(column.get("name") or "").strip()
                if not column_name:
                    continue
                column_id = collector.add_node(
                    _model_column_id(dataset_id, model_table, column_name),
                    "model_column",
                    column_name,
                    summary=(
                        f"Model column {model_table}[{column_name}] in dataset {dataset_name}"
                        + (f" (type={column.get('data_type')})" if column.get("data_type") else "")
                    ),
                    attributes={
                        "dataset_id": dataset_id,
                        "dataset_name": dataset_name,
                        "table": model_table,
                        "data_type": str(column.get("data_type") or ""),
                        "source_column": str(column.get("source_column") or ""),
                        "is_hidden": str(column.get("is_hidden")),
                        "expression": str(column.get("expression") or "")[:400],
                    },
                )
                collector.add_edge(table_node, column_id, "has_column")

            for measure in source.get("measures") or []:
                if not isinstance(measure, Mapping):
                    continue
                measure_name = str(measure.get("name") or "").strip()
                if not measure_name:
                    continue
                measure_node = collector.add_node(
                    _measure_id(dataset_id, model_table, measure_name),
                    "measure",
                    measure_name,
                    summary=(
                        f"DAX measure {measure_name} on table {model_table} in dataset {dataset_name}"
                    ),
                    attributes={
                        "dataset_id": dataset_id,
                        "dataset_name": dataset_name,
                        "table": model_table,
                        "format_string": str(measure.get("format_string") or ""),
                        "is_hidden": str(measure.get("is_hidden")),
                        "expression": str(measure.get("expression") or "")[:600],
                    },
                )
                collector.add_edge(table_node, measure_node, "has_measure")
                measure_nodes.setdefault(measure_name.casefold(), measure_node)
                measure_refs.append((measure_node, measure))

            if kind == "sql":
                server = str(source.get("server") or "").strip()
                database = str(source.get("database") or "").strip() or "unknown"
                if server:
                    collector.add_node(
                        f"sql_host:{_safe_node_part(server)}",
                        "sql_host",
                        server,
                        summary=f"SQL Server host {server}",
                        attributes={"server": server, "engine": "sql_server"},
                    )
                objects = extract_sql_objects(source.get("native_query"))
                if not objects:
                    objects = [(None, None, model_table)]
                    confidence = "inferred"
                else:
                    confidence = "exact"
                for _db, _schema, obj in objects:
                    object_id = f"sql_object:{_safe_node_part(database)}.{_safe_node_part(obj)}"
                    is_innova = database.casefold() == "historico_magallanes"
                    attributes = {
                        "database": database,
                        "table": obj,
                        "server": server,
                    }
                    if is_innova:
                        attributes["cross_kg_ref"] = f"innova:table:{obj.lower()}"
                    summary = (
                        f"SQL object {database}.{obj} on {server or 'unknown host'}"
                        + (
                            f"; cross_kg_ref=innova:table:{obj.lower()} (query innova-reader MCP)"
                            if is_innova
                            else ""
                        )
                    )
                    object_node = collector.add_node(
                        object_id,
                        "sql_object",
                        f"{database}.{obj}",
                        summary=summary,
                        attributes=attributes,
                    )
                    collector.add_edge(table_node, object_node, "reads_from", confidence=confidence)
                    if server:
                        collector.add_edge(object_node, f"sql_host:{_safe_node_part(server)}", "hosted_on")
                continue

            if kind == "synapse":
                server = str(source.get("server") or "").strip()
                database = str(source.get("database") or "").strip() or "ondemand"
                host_id = None
                if server:
                    host_id = collector.add_node(
                        f"sql_host:{_safe_node_part(server)}",
                        "sql_host",
                        server,
                        summary=f"Azure Synapse serverless endpoint {server}",
                        attributes={"server": server, "engine": "synapse_ondemand"},
                    )
                objects = extract_sql_objects(source.get("native_query"))
                if not objects:
                    objects = [("dbo", None, model_table)]
                    confidence = "inferred"
                else:
                    confidence = "exact"
                for _db, schema, obj in objects:
                    schema_name = schema or "dbo"
                    full_name = f"{schema_name}.{obj}"
                    view_id = f"synapse_view:{_safe_node_part(full_name)}"
                    view_node = collector.add_node(
                        view_id,
                        "synapse_view",
                        full_name,
                        schema_name=schema_name,
                        summary=(
                            f"Synapse view/table {full_name} on {server or 'unknown endpoint'} "
                            f"(database={database}); cross_kg_ref=synapse:view:{full_name} "
                            f"(query synapse-reader MCP)"
                        ),
                        attributes={
                            "schema": schema_name,
                            "object": obj,
                            "server": server,
                            "database": database,
                            "cross_kg_ref": f"synapse:view:{full_name}",
                        },
                    )
                    collector.add_edge(table_node, view_node, "reads_from", confidence=confidence)
                    if host_id:
                        collector.add_edge(view_node, host_id, "hosted_on")
                continue

            if kind in ("sharepoint_excel", "file"):
                site = _site_from_url(source.get("site_url"), source.get("url") or source.get("file_path"))
                file_ref = (
                    source.get("file_path")
                    or source.get("url")
                    or source.get("sheet_or_table")
                    or model_table
                )
                basename = _basename(str(file_ref)) or f"{model_table}.xlsx"
                file_id = f"sharepoint_file:{_safe_node_part(site)}/{_safe_node_part(basename)}"
                collector.add_node(
                    file_id,
                    "sharepoint_file",
                    basename,
                    summary=(
                        f"Excel workbook {basename} in site {site} "
                        f"(origin={kind}, url={source.get('url') or ''})"
                    ),
                    attributes={
                        "site": site,
                        "site_url": str(source.get("site_url") or ""),
                        "url": str(source.get("url") or ""),
                        "file_path": str(source.get("file_path") or ""),
                        "origin": kind,
                    },
                )
                collector.add_edge(table_node, file_id, "reads_from")
                sheet = str(source.get("sheet_or_table") or "").strip()
                if sheet:
                    sheet_id = f"excel_sheet:{_safe_node_part(site)}/{_safe_node_part(basename)}#{_safe_node_part(sheet)}"
                    collector.add_node(
                        sheet_id,
                        "excel_sheet",
                        sheet,
                        summary=f"Excel sheet/table {sheet} in {basename} ({site})",
                        attributes={
                            "file": basename,
                            "site": site,
                            "sheet_or_table": sheet,
                            "columns": columns_attr,
                        },
                    )
                    collector.add_edge(file_id, sheet_id, "contains_sheet")
                    collector.add_edge(table_node, sheet_id, "contains_sheet")
                continue

            if kind == "pbi_dataset":
                ref_name = str(source.get("database") or model_table).strip()
                ref_url = str(source.get("url") or "")
                ref_id = collector.add_node(
                    f"pbi_dataset:{_safe_node_part(ref_name)}",
                    "pbi_dataset",
                    ref_name,
                    summary=f"Referenced Power BI dataset {ref_name} ({ref_url})",
                    attributes={"database": ref_name, "url": ref_url},
                )
                collector.add_edge(table_node, ref_id, "reads_from")
                continue

            other_id = collector.add_node(
                f"other_source:{_safe_node_part(dataset_id)}:{_safe_node_part(model_table)}",
                "other_source",
                model_table,
                summary=f"Other data source for model table {model_table} in dataset {dataset_name}",
                attributes={"dataset_id": dataset_id, "model_table": model_table, "kind": kind},
            )
            collector.add_edge(table_node, other_id, "reads_from")

        for measure_node, measure in measure_refs:
            for target_name in measure.get("referenced_measures") or []:
                target_id = measure_nodes.get(str(target_name).casefold())
                if target_id and target_id != measure_node:
                    collector.add_edge(measure_node, target_id, "measure_references")
            for column_ref in measure.get("referenced_columns") or []:
                split = _split_column_ref(str(column_ref))
                if split is None:
                    continue
                target_id = _model_column_id(dataset_id, split[0], split[1])
                if target_id in collector.nodes:
                    collector.add_edge(measure_node, target_id, "measure_references")

        for relationship in _definition_relationships(dict(dataset), definitions_dir):
            from_table = str(relationship.get("from_table") or "").strip()
            from_column = str(relationship.get("from_column") or "").strip()
            to_table = str(relationship.get("to_table") or "").strip()
            to_column = str(relationship.get("to_column") or "").strip()
            if not (from_table and from_column and to_table and to_column):
                continue
            column_ids = (
                _model_column_id(dataset_id, from_table, from_column),
                _model_column_id(dataset_id, to_table, to_column),
            )
            if not all(column_id in collector.nodes for column_id in column_ids):
                continue
            label = f"{from_table}[{from_column}] -> {to_table}[{to_column}]"
            relationship_id = collector.add_node(
                f"relationship:{_safe_node_part(dataset_id)}:{_safe_node_part(label, 200)}",
                "relationship",
                label,
                summary=(
                    f"Model relationship {label}"
                    + (f" ({relationship['cross_filter_direction']})"
                       if relationship.get("cross_filter_direction") else "")
                    + ("" if relationship.get("is_active", True) else " [inactive]")
                ),
                attributes={
                    "dataset_id": dataset_id,
                    "dataset_name": dataset_name,
                    "from_table": from_table,
                    "from_column": from_column,
                    "to_table": to_table,
                    "to_column": to_column,
                    "cross_filter_direction": str(relationship.get("cross_filter_direction") or ""),
                    "is_active": str(bool(relationship.get("is_active", True))),
                },
            )
            for column_id in column_ids:
                collector.add_edge(relationship_id, column_id, "relates_columns")

    nodes = sorted(collector.nodes.values(), key=lambda item: item.node_id)
    edges = sorted(
        collector.edges.values(),
        key=lambda item: (item.source_id, item.target_id, item.kind),
    )
    node_counts = dict(sorted(Counter(node.kind for node in nodes).items()))
    edge_counts = dict(sorted(Counter(edge.kind for edge in edges).items()))
    meta = GraphSnapshotMeta(
        schema_version=SCHEMA_VERSION,
        graph_hash=canonical_graph_hash(nodes, edges),
        built_at=_utc_now(),
        source_mode=source_mode,
        node_count=len(nodes),
        edge_count=len(edges),
        counts_by_node_kind=node_counts,
        counts_by_edge_kind=edge_counts,
    )
    return nodes, edges, meta


def build_and_write(
    inventory_path: str | Path,
    out_dir: str | Path | None = None,
    *,
    definitions_root: str | Path | None = None,
    source_mode: str = "live",
) -> dict[str, Any]:
    path = Path(inventory_path).expanduser().resolve()
    if not path.exists():
        raise GraphStoreError("source_error", f"Inventory not found: {path}")
    inventory = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(inventory, dict):
        raise GraphStoreError("source_error", "Inventory JSON must be an object")
    nodes, edges, meta = build_graph(
        inventory, definitions_root=definitions_root, source_mode=source_mode
    )
    target_dir = Path(out_dir).expanduser().resolve() if out_dir else graph_out_dir()
    sqlite_path, manifest_path = write_graph_snapshot(target_dir, nodes, edges, meta)
    return {
        "status": "ok",
        "inventory": str(path),
        "sqlite_path": str(sqlite_path),
        "manifest_path": str(manifest_path),
        "schema_version": meta.schema_version,
        "graph_hash": meta.graph_hash,
        "built_at": meta.built_at,
        "node_count": meta.node_count,
        "edge_count": meta.edge_count,
        "counts_by_node_kind": meta.counts_by_node_kind,
        "counts_by_edge_kind": meta.counts_by_edge_kind,
    }


def _build_parser() -> argparse.ArgumentParser:
    config = Config.load()
    parser = argparse.ArgumentParser(
        prog="python -m pbi_monitor_reader.kg_build",
        description="Build the PBI structural Knowledge Graph snapshot from the inventory.",
    )
    parser.add_argument("--inventory", default=str(config.inventory_path))
    parser.add_argument("--out-dir", default=str(config.graph_dir))
    parser.add_argument("--definitions-dir", default=str(config.definitions_dir))
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        summary = build_and_write(
            args.inventory,
            args.out_dir,
            definitions_root=args.definitions_dir,
        )
    except (GraphStoreError, OSError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
