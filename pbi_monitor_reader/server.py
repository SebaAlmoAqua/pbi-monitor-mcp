"""MCP stdio server exposing the read-only Power BI refresh monitor.

Sixteen bounded tools cover three areas:

* Catalog / monitoring: ``pbi_catalog_status``, ``pbi_datasets_list``,
  ``pbi_dataset_360``, ``pbi_refresh_failures``, ``pbi_probe_dataset``,
  ``pbi_workspace_capabilities``, ``pbi_excel_access`` and ``pbi_run_monitor``.
* Knowledge Graph: ``pbi_graph_status``, ``pbi_graph_search``,
  ``pbi_graph_neighbors`` and ``pbi_graph_impact``.
* Append-only memory: ``pbi_memory_search``, ``pbi_memory_record``,
  ``pbi_playbook_search`` and ``pbi_playbook_record``.

The monitor never triggers Power BI refreshes, never publishes models, never
edits production sources or live TMDL definitions, and never writes secrets.
Live upstream probes require ``PBI_LIVE_PROBES=1``; the Excel temporary
workbook-session write probe additionally requires ``PBI_WRITE_PROBE=1``;
incident-memory and playbook writes require ``PBI_MEMORY_WRITE=1``. Runtime
state lives outside the repository under ``~/.pbi-monitor-mcp`` (override with
``PBI_MONITOR_HOME``).
"""

from __future__ import annotations

import argparse
import functools
import json
import sys
from collections.abc import Callable, Mapping, Sequence
from typing import Annotated, Any

from mcp.server.mcpserver import MCPServer
from mcp.types import CallToolResult, TextContent, ToolAnnotations
from pydantic import WithJsonSchema

from . import __version__
from .adapter import PBIMonitorAdapter
from .contracts import (
    GraphStoreError,
    GraphValidationError,
    MemoryStoreError,
    MemoryValidationError,
    PlaybookStoreError,
    PlaybookValidationError,
    memory_write_allowed,
)
from .incident_memory import (
    MEMORY_WARNING,
    PLAYBOOK_WARNING,
    graph_db_path,
    memory_db_path,
    parse_memory_record_request,
    parse_memory_search_request,
)
from .incident_memory_sqlite import (
    record_memory_revision,
    search_memory_readonly,
)
from .kg_model import EDGE_KINDS, NODE_KINDS
from .kg_query import (
    GRAPH_WARNING,
    graph_neighbors,
    graph_search,
    graph_status,
)
from .kg_traversal import graph_impact
from .playbook import (
    parse_playbook_record_request,
    parse_playbook_search_request,
)
from .playbook_sqlite import (
    record_playbook_revision,
    search_playbooks_readonly,
)
from .tool_meta import tool_annotations

INSTRUCTIONS = (
    "Read-only Power BI refresh monitor and incident triage server. Use "
    "pbi_refresh_failures for ranked failing/stale datasets with classified "
    "cause_code and resolution_code, and pbi_dataset_360 for one dataset "
    "dossier (workspace, reports, schedule, last refresh + parsed error, M "
    "sources, probe results, open incidents, staged fix path). Use "
    "pbi_catalog_status for inventory counts and pbi_datasets_list to filter "
    "published datasets. Measure blast radius with pbi_graph_impact (accepts "
    "a host like 172.18.121.125, SQL table like proc_packs, Synapse view like "
    "IND.vMB51Consumos, or Excel file name); pbi_graph_search and "
    "pbi_graph_neighbors inspect the structural graph; SQL objects in "
    "historico_magallanes carry cross_kg_ref=innova:table:<name> and Synapse "
    "views carry cross_kg_ref=synapse:view:<schema>.<name> so you can pivot "
    "to the innova-reader or synapse-reader MCP. Use pbi_memory_search and "
    "pbi_playbook_search for historical precedent and remediation playbooks; "
    "pbi_memory_record and pbi_playbook_record append revisions and require "
    "PBI_MEMORY_WRITE=1, with decided_by='human' required for confirmed or "
    "rejected entries. pbi_probe_dataset runs live read-only upstream probes "
    "only when PBI_LIVE_PROBES=1. pbi_workspace_capabilities reports per-"
    "workspace Fabric capacity, monitored-account role, updateDefinition "
    "support, refresh quota and recommended write path. pbi_excel_access "
    "checks Excel readability via Microsoft Graph and, only with "
    "PBI_LIVE_PROBES=1 plus probe_write=true and PBI_WRITE_PROBE=1, tests "
    "write access with a temporary non-persistent workbook session; it never "
    "edits cells or content. pbi_run_monitor skips external collection "
    "by default (skip_collect=true). Never trigger Power BI refreshes, never "
    "edit production sources, and treat memory/playbooks as historical "
    "precedent only, never proof of current root cause."
)

_ToolString = Annotated[Any, WithJsonSchema({"type": "string"})]
_OptionalString = Annotated[
    Any, WithJsonSchema({"anyOf": [{"type": "string"}, {"type": "null"}]})
]
_ToolInt = Annotated[Any, WithJsonSchema({"type": "integer"})]
_ToolBool = Annotated[Any, WithJsonSchema({"type": "boolean"})]
_OptionalTextList = Annotated[
    Any,
    WithJsonSchema(
        {
            "anyOf": [
                {"type": "string"},
                {"type": "array", "items": {"type": "string"}},
                {"type": "null"},
            ]
        }
    ),
]


# ponytail: annotations + payload-preserving isError only; add outputSchema/structuredContent only when a typed client requires it
_ERROR_STATUSES = frozenset(
    {"source_error", "source_timeout", "source_unavailable", "unavailable", "error"}
)


def _wrap_tool_result(payload: Any) -> Any:
    if not isinstance(payload, dict):
        return payload
    is_error = bool(payload.get("error")) or (
        payload.get("status") in _ERROR_STATUSES
    )
    if not is_error:
        return payload
    return CallToolResult(
        content=[
            TextContent(
                type="text",
                text=json.dumps(payload, indent=2, ensure_ascii=False),
            )
        ],
        is_error=True,
    )


def _tool_result(func: Callable[..., Any]) -> Callable[..., Any]:
    @functools.wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        return _wrap_tool_result(func(*args, **kwargs))

    return wrapper


def _reconfigure_stdio() -> None:
    """Force UTF-8 stdout/stderr when the host streams support it."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError, ValueError):
            pass


def _err(code: str, detail: str) -> dict[str, Any]:
    return {"error": code, "detail": detail}


def _validate_int_limit(value: Any, *, field: str, maximum: int = 200) -> int:
    if type(value) is not int or not 1 <= value <= maximum:
        raise GraphValidationError(
            "invalid_max_rows", f"{field} must be an integer between 1 and {maximum}"
        )
    return value


def _validate_optional_text(value: Any, *, field: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise MemoryValidationError("invalid_field", f"{field} must be a string")
    return value


def build_server(
    adapter: PBIMonitorAdapter | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> MCPServer:
    server_adapter = adapter or PBIMonitorAdapter(environ=environ)
    server = MCPServer(
        name="pbi-monitor-reader", version=__version__, instructions=INSTRUCTIONS
    )

    def env_map() -> Mapping[str, str]:
        return server_adapter.environ

    # -- Catalog / monitoring tools -------------------------------------

    @server.tool(
        description=(
            "Report PBI monitor catalog status: inventory timestamp, monitored "
            "account, workspace/dataset/source counts by kind, dataset health "
            "counts, incident counts, and auth/switch status."
        ),
        annotations=ToolAnnotations(**tool_annotations("pbi_catalog_status")),
    )
    @_tool_result
    def pbi_catalog_status() -> dict:
        try:
            return server_adapter.catalog_status()
        except Exception:
            return {"status": "source_error", "error": "source_error", "detail": "Catalog status failed."}

    @server.tool(
        description=(
            "List published Power BI datasets filterable by workspace, health "
            "status (failed, stale, never_refreshed, ok, all), and source_kind."
        ),
        annotations=ToolAnnotations(**tool_annotations("pbi_datasets_list")),
    )
    @_tool_result
    def pbi_datasets_list(
        workspace: _OptionalString = None,
        status: _ToolString = "all",
        source_kind: _OptionalString = None,
    ) -> dict:
        try:
            if workspace is not None and not isinstance(workspace, str):
                return _err("invalid_workspace", "workspace must be a string")
            if not isinstance(status, str):
                return _err("invalid_status", "status must be a string")
            if source_kind is not None and not isinstance(source_kind, str):
                return _err("invalid_source_kind", "source_kind must be a string")
        except Exception:
            return _err("invalid_request", "invalid request")
        try:
            return server_adapter.datasets_list(
                workspace=workspace, status=status, source_kind=source_kind
            )
        except Exception:
            return {"status": "source_error", "error": "source_error", "detail": "Dataset list failed."}

    @server.tool(
        description=(
            "Return a complete dossier for one dataset (name or id): workspace, "
            "reports, schedule, last refresh + parsed error, datasources, parsed "
            "M sources, latest probe results, open incidents, and staged fix path."
        ),
        annotations=ToolAnnotations(**tool_annotations("pbi_dataset_360")),
    )
    @_tool_result
    def pbi_dataset_360(dataset: _ToolString) -> dict:
        if not isinstance(dataset, str) or not dataset.strip():
            return _err("invalid_dataset", "dataset must be a non-empty dataset name or id")
        try:
            return server_adapter.dataset_360(dataset.strip())
        except Exception:
            return {"status": "source_error", "error": "source_error", "detail": "Dataset dossier failed."}

    @server.tool(
        description=(
            "Rank failing and stale datasets with classified cause_code, "
            "resolution_code, error details, staleness age, and probe failures."
        ),
        annotations=ToolAnnotations(**tool_annotations("pbi_refresh_failures")),
    )
    @_tool_result
    def pbi_refresh_failures(
        workspace: _OptionalString = None,
        max_rows: _ToolInt = 50,
    ) -> dict:
        if workspace is not None and not isinstance(workspace, str):
            return _err("invalid_workspace", "workspace must be a string")
        try:
            limit = _validate_int_limit(max_rows, field="max_rows")
        except GraphValidationError as exc:
            return _err(exc.code, str(exc))
        try:
            return server_adapter.refresh_failures(workspace=workspace, max_rows=limit)
        except Exception:
            return {"status": "source_error", "error": "source_error", "detail": "Refresh failure scan failed."}

    @server.tool(
        description=(
            "Run live read-only upstream probes on demand for one dataset "
            "(kind optional: sql, synapse, sharepoint_excel). Requires "
            "PBI_LIVE_PROBES=1; never writes to any production source."
        ),
        annotations=ToolAnnotations(**tool_annotations("pbi_probe_dataset")),
    )
    @_tool_result
    def pbi_probe_dataset(
        dataset: _ToolString,
        kind: _OptionalString = None,
    ) -> dict:
        if not isinstance(dataset, str) or not dataset.strip():
            return _err("invalid_dataset", "dataset must be a non-empty dataset name or id")
        if kind is not None and not isinstance(kind, str):
            return _err("invalid_kind", "kind must be a string")
        try:
            return server_adapter.probe_dataset(dataset.strip(), kind)
        except Exception:
            return {"status": "source_error", "error": "source_error", "detail": "Probe run failed."}

    @server.tool(
        description=(
            "Report per-workspace Power BI/Fabric capabilities: dedicated "
            "capacity flag and capacityId, monitored account role from role "
            "assignments, updateDefinition support, daily refresh limit, and "
            "recommended write path (update_definition or desktop_publish). "
            "Optional workspace filter matches name or id substring."
        ),
        annotations=ToolAnnotations(
            **tool_annotations("pbi_workspace_capabilities")
        ),
    )
    @_tool_result
    def pbi_workspace_capabilities(workspace: _OptionalString = None) -> dict:
        if workspace is not None and not isinstance(workspace, str):
            return _err("invalid_workspace", "workspace must be a string")
        try:
            return server_adapter.workspace_capabilities(workspace=workspace)
        except Exception:
            return {"status": "source_error", "error": "source_error", "detail": "Workspace capability check failed."}

    @server.tool(
        description=(
            "Check whether an Excel workbook URL is readable via Microsoft "
            "Graph (lists worksheet names). Optional probe_write=true opens and "
            "closes a temporary non-persistent workbook session to test write "
            "access; never edits cells or content. Requires PBI_LIVE_PROBES=1, "
            "and probe_write additionally requires PBI_WRITE_PROBE=1."
        ),
        annotations=ToolAnnotations(**tool_annotations("pbi_excel_access")),
    )
    @_tool_result
    def pbi_excel_access(
        url: _ToolString,
        probe_write: _ToolBool = False,
    ) -> dict:
        if not isinstance(url, str) or not url.strip():
            return _err("invalid_url", "url must be a non-empty string")
        if type(probe_write) is not bool:
            return _err("invalid_flag", "probe_write must be a boolean")
        try:
            return server_adapter.excel_access(url.strip(), probe_write=probe_write)
        except Exception:
            return {"status": "source_error", "error": "source_error", "detail": "Excel access probe failed."}

    @server.tool(
        description=(
            "Trigger a read-only monitor cycle: refresh pending incidents from "
            "existing inventory/probes, stage safe local fixes, regenerate "
            "reports, and rebuild the Knowledge Graph snapshot. External "
            "collection is skipped by default (skip_collect=true); probes run "
            "only when PBI_LIVE_PROBES=1."
        ),
        annotations=ToolAnnotations(**tool_annotations("pbi_run_monitor")),
    )
    @_tool_result
    def pbi_run_monitor(
        skip_collect: _ToolBool = True,
        workspace: _OptionalString = None,
    ) -> dict:
        if type(skip_collect) is not bool:
            return _err("invalid_flag", "skip_collect must be a boolean")
        if workspace is not None and not isinstance(workspace, str):
            return _err("invalid_workspace", "workspace must be a string")
        try:
            return server_adapter.run_monitor(
                skip_collect=skip_collect, workspace=workspace
            )
        except Exception:
            return {"status": "source_error", "error": "source_error", "detail": "Monitor run failed."}

    # -- Knowledge Graph tools -----------------------------------------

    def _graph_error(code: str, message: str) -> dict[str, Any]:
        return {
            "status": "error",
            "error": {"code": code, "message": message},
            "warning": GRAPH_WARNING,
            "warnings": [GRAPH_WARNING],
        }

    @server.tool(
        description=(
            "Report the local PBI Knowledge Graph snapshot status: schema "
            "version, graph hash, build time, node/edge counts by kind. "
            "Read-only; never creates store files."
        ),
        annotations=ToolAnnotations(**tool_annotations("pbi_graph_status")),
    )
    @_tool_result
    def pbi_graph_status() -> dict:
        try:
            payload = dict(graph_status(graph_db_path(env_map())))
        except GraphValidationError as exc:
            return _graph_error(exc.code, str(exc))
        except GraphStoreError as exc:
            return _graph_error(exc.code, str(exc))
        except Exception:
            return _graph_error("source_error", "Knowledge graph store is unreadable")
        payload.setdefault("warning", GRAPH_WARNING)
        return payload

    @server.tool(
        description=(
            "Search the PBI Knowledge Graph across workspaces, reports, "
            "datasets, model tables, SQL hosts/objects, Synapse views, "
            "SharePoint files, Excel sheets, PBI datasets, gateways, and other "
            "sources using FTS5 plus exact/substring matching."
        ),
        annotations=ToolAnnotations(**tool_annotations("pbi_graph_search")),
    )
    @_tool_result
    def pbi_graph_search(
        query: _ToolString,
        kind: _OptionalString = None,
        max_rows: _ToolInt = 25,
    ) -> dict:
        try:
            payload = dict(
                graph_search(
                    graph_db_path(env_map()),
                    query,
                    kind=kind,
                    max_rows=max_rows,
                )
            )
        except (GraphValidationError, GraphStoreError) as exc:
            return _graph_error(exc.code, str(exc))
        except Exception:
            return _graph_error("source_error", "Knowledge graph store is unreadable")
        payload.setdefault("warning", GRAPH_WARNING)
        return payload

    @server.tool(
        description=(
            "List direct incoming/outgoing Knowledge Graph edges for one node "
            "id with optional direction (in, out, both) and edge_kind filter."
        ),
        annotations=ToolAnnotations(**tool_annotations("pbi_graph_neighbors")),
    )
    @_tool_result
    def pbi_graph_neighbors(
        node_id: _ToolString,
        direction: _ToolString = "both",
        edge_kind: _OptionalString = None,
        max_rows: _ToolInt = 50,
    ) -> dict:
        try:
            payload = dict(
                graph_neighbors(
                    graph_db_path(env_map()),
                    node_id,
                    direction=direction,
                    edge_kind=edge_kind,
                    max_rows=max_rows,
                )
            )
        except (GraphValidationError, GraphStoreError) as exc:
            return _graph_error(exc.code, str(exc))
        except Exception:
            return _graph_error("source_error", "Knowledge graph store is unreadable")
        payload.setdefault("warning", GRAPH_WARNING)
        return payload

    @server.tool(
        description=(
            "Compute bounded blast radius (reverse), lineage (forward), both, "
            "or shortest_path impact in the PBI Knowledge Graph. Accepts an "
            "exact node_id or a selector such as 172.18.121.125, proc_packs, "
            "IND.vMB51Consumos, or CONTRASTACION BALANZAS DINAMICAS MAGALLANES.xlsx. "
            "Returns impacted model_table, dataset, report, workspace, and "
            "cross_kg_ref metadata for Innova/Synapse pivots."
        ),
        annotations=ToolAnnotations(**tool_annotations("pbi_graph_impact")),
    )
    @_tool_result
    def pbi_graph_impact(
        node_id: _ToolString,
        mode: _ToolString = "reverse",
        target_node_id: _OptionalString = None,
        max_depth: _ToolInt = 4,
        max_nodes: _ToolInt = 200,
        include_hubs: _ToolBool = False,
    ) -> dict:
        try:
            payload = dict(
                graph_impact(
                    graph_db_path(env_map()),
                    node_id,
                    mode=mode,
                    target_node_id=target_node_id,
                    max_depth=max_depth,
                    max_nodes=max_nodes,
                    include_hubs=include_hubs,
                )
            )
        except (GraphValidationError, GraphStoreError) as exc:
            return _graph_error(exc.code, str(exc))
        except Exception:
            return _graph_error("source_error", "Knowledge graph store is unreadable")
        payload.setdefault("warning", GRAPH_WARNING)
        return payload

    # -- Incident memory tools -----------------------------------------

    def _memory_path():
        try:
            return memory_db_path(env_map()), None
        except MemoryValidationError as exc:
            return None, _err(exc.code, str(exc))

    @server.tool(
        description=(
            "Search historical PBI refresh incidents by dataset, cause_code, "
            "status, case_id, or text, with optional full case history "
            "(include_history requires case_id). Historical precedent only; "
            "never proves current root cause."
        ),
        annotations=ToolAnnotations(**tool_annotations("pbi_memory_search")),
    )
    @_tool_result
    def pbi_memory_search(
        case_id: _OptionalString = None,
        dataset: _OptionalString = None,
        cause_code: _OptionalString = None,
        status: _OptionalString = None,
        query: _OptionalString = None,
        include_history: _ToolBool = False,
        max_rows: _ToolInt = 50,
    ) -> dict:
        try:
            request = parse_memory_search_request(
                case_id=case_id,
                dataset=dataset,
                cause_code=cause_code,
                status=status,
                query=query,
                include_history=include_history,
                max_rows=max_rows,
            )
        except MemoryValidationError as exc:
            return _err(exc.code, str(exc))
        db_path, error = _memory_path()
        if error is not None:
            return error
        try:
            payload = dict(search_memory_readonly(db_path, request))
        except MemoryStoreError as exc:
            return {
                "status": "source_error",
                "error": exc.code,
                "items": [],
                "history": [],
                "truncated": False,
                "warning": MEMORY_WARNING,
            }
        except Exception:
            return {
                "status": "source_error",
                "error": "source_error",
                "items": [],
                "history": [],
                "truncated": False,
                "warning": MEMORY_WARNING,
            }
        payload["warning"] = MEMORY_WARNING
        return payload

    @server.tool(
        description=(
            "Append one structured incident revision (pending, confirmed, or "
            "rejected). Confirmed and rejected revisions require snake_case "
            "cause_code/resolution_code and decided_by='human'; pending "
            "revisions leave them NULL. Requires PBI_MEMORY_WRITE=1."
        ),
        annotations=ToolAnnotations(**tool_annotations("pbi_memory_record")),
    )
    @_tool_result
    def pbi_memory_record(
        case_id: _ToolString,
        status: _ToolString,
        component: _ToolString,
        operation: _ToolString,
        error_code: _ToolString,
        evidence_ref: _ToolString,
        cause_code: _OptionalString = None,
        resolution_code: _OptionalString = None,
        decided_by: _OptionalString = None,
        dataset_id: _OptionalString = None,
        dataset_name: _OptionalString = None,
        workspace: _OptionalString = None,
        detected_at: _OptionalString = None,
        refresh_request_id: _OptionalString = None,
        error_message: _OptionalString = None,
        probe_summary_json: _OptionalString = None,
        diagnosis_md: _OptionalString = None,
        fix_applied: _OptionalString = None,
        last_refresh_time: _OptionalString = None,
        age_hours: Any = None,
        schedule_summary: _OptionalString = None,
    ) -> dict:
        try:
            request = parse_memory_record_request(
                case_id=case_id,
                status=status,
                component=component,
                operation=operation,
                error_code=error_code,
                evidence_ref=evidence_ref,
                cause_code=cause_code,
                resolution_code=resolution_code,
                decided_by=decided_by,
                dataset_id=dataset_id,
                dataset_name=dataset_name,
                workspace=workspace,
                detected_at=detected_at,
                refresh_request_id=refresh_request_id,
                error_message=error_message,
                probe_summary_json=probe_summary_json,
                diagnosis_md=diagnosis_md,
                fix_applied=fix_applied,
                last_refresh_time=last_refresh_time,
                age_hours=age_hours,
                schedule_summary=schedule_summary,
            )
        except MemoryValidationError as exc:
            return _err(exc.code, str(exc))
        db_path, error = _memory_path()
        if error is not None:
            return error
        if db_path is None or not memory_write_allowed(env_map()):
            return {
                "status": "source_unavailable",
                "error": "memory_write_disabled",
                "detail": "Set PBI_MEMORY_WRITE=1 to append to incident memory.",
                "warning": MEMORY_WARNING,
            }
        try:
            record = record_memory_revision(db_path, request)
        except MemoryStoreError as exc:
            return {"status": "source_error", "error": exc.code, "warning": MEMORY_WARNING}
        except Exception:
            return {"status": "source_error", "error": "source_error", "warning": MEMORY_WARNING}
        return {
            "status": "ok",
            "record": record,
            "warning": MEMORY_WARNING,
        }

    # -- Playbook tools ------------------------------------------------

    def _playbook_path():
        try:
            return memory_db_path(env_map()), None
        except MemoryValidationError as exc:
            return None, _err(exc.code, str(exc))

    @server.tool(
        description=(
            "Search local PBI remediation playbooks (latest confirmed "
            "revisions) by cause_code, source_kind, or keyword. Playbooks are "
            "routing hints only; never prove live state or authorize writes to "
            "production sources or Power BI Service."
        ),
        annotations=ToolAnnotations(**tool_annotations("pbi_playbook_search")),
    )
    @_tool_result
    def pbi_playbook_search(
        cause_code: _OptionalString = None,
        source_kind: _OptionalString = None,
        keyword: _OptionalString = None,
        max_rows: _ToolInt = 50,
    ) -> dict:
        try:
            parsed = parse_playbook_search_request(
                cause_code=cause_code,
                source_kind=source_kind,
                keyword=keyword,
                max_rows=max_rows,
            )
        except (PlaybookValidationError, MemoryValidationError) as exc:
            return _err(exc.code, str(exc))
        db_path, error = _playbook_path()
        if error is not None:
            return error
        try:
            payload = dict(search_playbooks_readonly(db_path, parsed))
        except PlaybookStoreError as exc:
            return {
                "status": "source_error",
                "error": exc.code,
                "items": [],
                "truncated": False,
                "warning": PLAYBOOK_WARNING,
            }
        except Exception:
            return {
                "status": "source_error",
                "error": "source_error",
                "items": [],
                "truncated": False,
                "warning": PLAYBOOK_WARNING,
            }
        payload["warning"] = PLAYBOOK_WARNING
        return payload

    @server.tool(
        description=(
            "Append one remediation playbook revision (pending, confirmed, or "
            "rejected). Pending revisions use decided_by='agent'; confirmed "
            "and rejected require decided_by='human'. Requires "
            "PBI_MEMORY_WRITE=1."
        ),
        annotations=ToolAnnotations(**tool_annotations("pbi_playbook_record")),
    )
    @_tool_result
    def pbi_playbook_record(
        playbook_key: _ToolString,
        title: _ToolString,
        source_kind: _ToolString,
        summary: _ToolString,
        body_md: _ToolString,
        evidence_ref: _ToolString,
        cause_codes: _OptionalTextList = None,
        status: _ToolString = "pending",
        decided_by: _OptionalString = None,
    ) -> dict:
        try:
            request = parse_playbook_record_request(
                playbook_key=playbook_key,
                title=title,
                source_kind=source_kind,
                summary=summary,
                body_md=body_md,
                evidence_ref=evidence_ref,
                cause_codes=cause_codes,
                status=status,
                decided_by=decided_by,
            )
        except (PlaybookValidationError, MemoryValidationError) as exc:
            return _err(exc.code, str(exc))
        db_path, error = _playbook_path()
        if error is not None:
            return error
        if not memory_write_allowed(env_map()):
            return {
                "status": "source_unavailable",
                "error": "memory_write_disabled",
                "detail": "Set PBI_MEMORY_WRITE=1 to append to the playbook store.",
                "warning": PLAYBOOK_WARNING,
            }
        try:
            revision = record_playbook_revision(db_path, request)
        except PlaybookStoreError as exc:
            return {"status": "source_error", "error": exc.code, "warning": PLAYBOOK_WARNING}
        except Exception:
            return {"status": "source_error", "error": "source_error", "warning": PLAYBOOK_WARNING}
        return {
            "status": "ok",
            "record": revision,
            "warning": PLAYBOOK_WARNING,
        }

    return server


def main(argv: Sequence[str] | None = None) -> int:
    _reconfigure_stdio()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--version",
        action="version",
        version=f"pbi-monitor-reader {__version__}",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="print catalog status JSON and exit without starting the MCP stdio loop",
    )
    parser.add_argument(
        "--demo",
        action="store_true",
        help="run with a deterministic offline synthetic catalog (no credentials or live calls)",
    )
    args = parser.parse_args(argv if argv is not None else None)
    if args.demo:
        import tempfile
        from pathlib import Path

        from .demo import build_demo_adapter

        with tempfile.TemporaryDirectory(prefix="pbi-monitor-demo-") as tmp_dir:
            adapter = build_demo_adapter(Path(tmp_dir))
            if args.check:
                status = adapter.catalog_status()
                print(json.dumps(status, ensure_ascii=False, indent=2))
                return 0 if status.get("status") == "ok" else 1
            build_server(adapter=adapter).run()
            return 0
    if args.check:
        status = PBIMonitorAdapter().catalog_status()
        print(json.dumps(status, ensure_ascii=False, indent=2))
        return 0 if status.get("status") == "ok" else 1
    build_server().run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
