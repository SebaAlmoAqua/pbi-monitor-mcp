"""Shared error types and environment switches for the PBI Monitor MCP server."""

from __future__ import annotations

import os
from collections.abc import Mapping

PBI_HOME_ENV = "PBI_MONITOR_HOME"
PBI_GRAPH_DB_ENV = "PBI_GRAPH_DB"
PBI_GRAPH_BUILD_ENV = "PBI_GRAPH_BUILD"
PBI_MEMORY_DB_ENV = "PBI_MEMORY_DB"
PBI_MEMORY_WRITE_ENV = "PBI_MEMORY_WRITE"
PBI_LIVE_PROBES_ENV = "PBI_LIVE_PROBES"

DEFAULT_HOME_DIRNAME = ".pbi-monitor-mcp"
DEFAULT_GRAPH_SUBPATH = ("graph", "current.json")
DEFAULT_MEMORY_SUBPATH = ("memory", "pbi_memory.db")


class _StoreError(Exception):
    code = "source_error"

    def __init__(self, code: str | None = None, message: str = "Store error"):
        self.code = code or type(self).code
        self.message = message
        super().__init__(message)

    def __str__(self) -> str:
        return self.message


class GraphStoreError(_StoreError):
    code = "source_error"


class GraphValidationError(_StoreError):
    code = "invalid_request"


class MemoryStoreError(_StoreError):
    code = "source_error"


class MemoryValidationError(_StoreError):
    code = "invalid_request"


class PlaybookStoreError(_StoreError):
    code = "source_error"


class PlaybookValidationError(_StoreError):
    code = "invalid_request"


class SourceUnavailable(_StoreError):
    code = "source_unavailable"


def _env(environ: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if environ is None else environ


def explicit_switch(environ: Mapping[str, str] | None, name: str) -> bool:
    """True only when the operator set the literal switch value ``1``."""
    raw = _env(environ).get(name)
    return isinstance(raw, str) and raw.strip() == "1"


def memory_write_allowed(environ: Mapping[str, str] | None = None) -> bool:
    return explicit_switch(environ, PBI_MEMORY_WRITE_ENV)


def live_probes_allowed(environ: Mapping[str, str] | None = None) -> bool:
    return explicit_switch(environ, PBI_LIVE_PROBES_ENV)


def graph_build_allowed(environ: Mapping[str, str] | None = None) -> bool:
    """Graph rebuilds write only derived local state; allowed unless explicitly disabled."""
    raw = _env(environ).get(PBI_GRAPH_BUILD_ENV)
    if raw is None:
        return True
    return isinstance(raw, str) and raw.strip() == "1"
