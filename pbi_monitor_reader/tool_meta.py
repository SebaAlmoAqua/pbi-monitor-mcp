"""Static MCP tool annotation hints.

Stdlib-only metadata so tool annotations stay independent of the MCP SDK.
"""

from __future__ import annotations

_LOCAL_READ_ONLY_HINT = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}
_LIVE_READ_ONLY_HINT = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": True,
}
_LOCAL_APPEND_HINT = {
    "readOnlyHint": False,
    "destructiveHint": False,
    "idempotentHint": False,
    "openWorldHint": False,
}
_MONITOR_CYCLE_HINT = {
    "readOnlyHint": False,
    "destructiveHint": False,
    "idempotentHint": False,
    "openWorldHint": True,
}

_LOCAL_READ_ONLY_TOOLS = (
    "pbi_catalog_status",
    "pbi_datasets_list",
    "pbi_dataset_360",
    "pbi_refresh_failures",
    "pbi_graph_status",
    "pbi_graph_search",
    "pbi_graph_neighbors",
    "pbi_graph_impact",
    "pbi_memory_search",
    "pbi_playbook_search",
)
_LIVE_READ_ONLY_TOOLS = (
    "pbi_probe_dataset",
    "pbi_workspace_capabilities",
    "pbi_excel_access",
)
_LOCAL_APPEND_TOOLS = (
    "pbi_memory_record",
    "pbi_playbook_record",
)

TOOL_ANNOTATIONS: dict[str, dict[str, bool]] = {
    **{name: dict(_LOCAL_READ_ONLY_HINT) for name in _LOCAL_READ_ONLY_TOOLS},
    **{name: dict(_LIVE_READ_ONLY_HINT) for name in _LIVE_READ_ONLY_TOOLS},
    **{name: dict(_LOCAL_APPEND_HINT) for name in _LOCAL_APPEND_TOOLS},
    "pbi_run_monitor": dict(_MONITOR_CYCLE_HINT),
}


def tool_annotations(name: str) -> dict[str, bool]:
    """Return a copy of the annotation hints for one registered tool.

    Raises:
        KeyError: If ``name`` is not a known tool.
    """
    return dict(TOOL_ANNOTATIONS[name])
