"""Validation, path gates, and pure helpers for PBI incident memory and playbooks."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .contracts import (
    PBI_GRAPH_DB_ENV,
    PBI_MEMORY_DB_ENV,
    MemoryValidationError,
)
from .incidents.fixer import scrub_secrets

PBI_MONITOR_HOME_DEFAULT = ".pbi-monitor-mcp"
MAX_PATH_LENGTH = 1024
MAX_ID_LENGTH = 200
MAX_TEXT_LENGTH = 8000
MAX_DIAGNOSIS_LENGTH = 40000
MAX_ROWS_LIMIT = 200
DEFAULT_MAX_ROWS = 50
STATUSES = ("pending", "confirmed", "rejected")
MEMORY_WARNING = (
    "Incident memory is historical precedent only. It never proves the current "
    "root cause and never authorizes automatic remediation."
)
PLAYBOOK_WARNING = (
    "PBI playbooks are local operational routing hints only. They never prove live "
    "Power BI, SQL, Synapse, or SharePoint state and never authorize writes to "
    "production sources or Power BI Service."
)

_SNAKE_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_SAFE_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/@ -]{0,199}$")
_CASE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}$")
_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
_PLACEHOLDER_RE = re.compile(r"(?i)^(?:[a-z0-9_]*:[a-z0-9_]*:*|undefined|null|none|n/a|unknown)$")


def _has_control(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def pbi_home(environ: Mapping[str, str] | None = None) -> Path:
    source = os.environ if environ is None else environ
    raw = source.get("PBI_MONITOR_HOME") or source.get("PBIMON_ROOT")
    if raw:
        return Path(raw).expanduser().resolve()
    return (Path.home() / PBI_MONITOR_HOME_DEFAULT).resolve()


def validate_store_path_str(raw: object, *, field: str = "PBI_MEMORY_DB") -> Path:
    """Validate an absolute, non-traversing store path string without touching disk."""
    if not isinstance(raw, (str, Path)):
        raise MemoryValidationError("invalid_store_path", f"{field} must be a filesystem path")
    text = str(raw)
    if not text.strip() or len(text) > MAX_PATH_LENGTH or _has_control(text):
        raise MemoryValidationError(
            "invalid_store_path", f"{field} must be a safe absolute filesystem path"
        )
    if ".." in Path(text).parts:
        raise MemoryValidationError(
            "invalid_store_path", f"{field} must not contain parent directory traversal"
        )
    path = Path(text).expanduser()
    if not path.is_absolute():
        raise MemoryValidationError(
            "invalid_store_path", f"{field} must be an absolute filesystem path"
        )
    return path


def memory_db_path(environ: Mapping[str, str] | None = None) -> Path | None:
    """Resolve the memory SQLite path from the environment or the default home."""
    source = os.environ if environ is None else environ
    raw = source.get(PBI_MEMORY_DB_ENV) or source.get("PBIMON_DB_PATH")
    if raw:
        return validate_store_path_str(raw, field=PBI_MEMORY_DB_ENV)
    return pbi_home(source) / "memory" / "pbi_memory.db"


def graph_db_path(environ: Mapping[str, str] | None = None) -> Path:
    """Resolve the Knowledge Graph SQLite/manifest path (read target)."""
    source = os.environ if environ is None else environ
    raw = source.get(PBI_GRAPH_DB_ENV)
    if raw:
        return validate_store_path_str(raw, field=PBI_GRAPH_DB_ENV)
    return pbi_home(source) / "graph" / "current.json"


def graph_out_dir(environ: Mapping[str, str] | None = None) -> Path:
    """Directory where derived graph snapshots/manifests are written."""
    source = os.environ if environ is None else environ
    raw = source.get(PBI_GRAPH_DB_ENV)
    if raw:
        path = validate_store_path_str(raw, field=PBI_GRAPH_DB_ENV)
        return path.parent if path.suffix.lower() == ".json" else path.parent
    return pbi_home(source) / "graph"


def now_utc_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _scrub_json_strings(value: Any) -> Any:
    """Recursively scrub secrets from strings before a payload is serialized."""
    if isinstance(value, str):
        return scrub_secrets(value)
    if isinstance(value, dict):
        return {key: _scrub_json_strings(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_scrub_json_strings(item) for item in value]
    return value


def _require_text(value: Any, *, field: str, max_length: int = MAX_TEXT_LENGTH) -> str:
    if not isinstance(value, str):
        raise MemoryValidationError("invalid_field", f"{field} must be a string")
    cleaned = scrub_secrets(value.replace("\x00", ""))
    cleaned = cleaned.strip()
    if _has_control(cleaned):
        cleaned = "".join(ch for ch in cleaned if ord(ch) >= 32 and ord(ch) != 127)
    if len(cleaned) > max_length:
        cleaned = cleaned[:max_length]
    return cleaned


def _optional_text(value: Any, *, field: str, max_length: int = MAX_TEXT_LENGTH) -> str | None:
    if value is None:
        return None
    text = _require_text(value, field=field, max_length=max_length)
    return text if text else None


def _require_marker(value: Any, *, field: str, pattern: re.Pattern[str]) -> str:
    if not isinstance(value, str) or not pattern.fullmatch(value.strip()):
        raise MemoryValidationError("invalid_field", f"{field} has an invalid format")
    return value.strip()


def _validate_status(value: Any, *, allow_all: bool = False) -> str | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise MemoryValidationError("invalid_status", "status must be a string")
    lowered = value.strip().lower()
    if allow_all and lowered == "all":
        return None
    if lowered not in STATUSES:
        raise MemoryValidationError(
            "invalid_status", f"status must be one of: {', '.join(STATUSES)}"
        )
    return lowered


def validate_max_rows(value: Any) -> int:
    if type(value) is not int or not 1 <= value <= MAX_ROWS_LIMIT:
        raise MemoryValidationError(
            "invalid_max_rows", f"max_rows must be an integer between 1 and {MAX_ROWS_LIMIT}"
        )
    return value


def validate_flag(value: Any, *, field: str) -> bool:
    if type(value) is not bool:
        raise MemoryValidationError("invalid_flag", f"{field} must be a boolean")
    return value


def parse_memory_search_request(
    *,
    case_id: Any = None,
    dataset: Any = None,
    cause_code: Any = None,
    status: Any = None,
    query: Any = None,
    include_history: Any = False,
    max_rows: Any = DEFAULT_MAX_ROWS,
) -> dict[str, Any]:
    parsed: dict[str, Any] = {
        "case_id": None,
        "dataset": None,
        "cause_code": None,
        "status": _validate_status(status, allow_all=True),
        "query": None,
        "include_history": validate_flag(include_history, field="include_history"),
        "max_rows": validate_max_rows(max_rows),
    }
    if case_id is not None:
        parsed["case_id"] = _require_marker(case_id, field="case_id", pattern=_CASE_ID_RE)
    if dataset is not None:
        text = _require_text(dataset, field="dataset", max_length=200)
        parsed["dataset"] = text or None
    if cause_code is not None:
        parsed["cause_code"] = _require_marker(cause_code, field="cause_code", pattern=_SNAKE_RE)
    if query is not None:
        text = _require_text(query, field="query", max_length=160)
        parsed["query"] = text or None
    if parsed["include_history"] and not parsed["case_id"]:
        raise MemoryValidationError(
            "invalid_case_id", "include_history requires case_id"
        )
    return parsed


def parse_memory_record_request(
    *,
    case_id: Any,
    status: Any,
    component: Any,
    operation: Any,
    error_code: Any,
    evidence_ref: Any,
    cause_code: Any = None,
    resolution_code: Any = None,
    decided_by: Any = None,
    dataset_id: Any = None,
    dataset_name: Any = None,
    workspace: Any = None,
    detected_at: Any = None,
    refresh_request_id: Any = None,
    error_message: Any = None,
    probe_summary_json: Any = None,
    diagnosis_md: Any = None,
    fix_applied: Any = None,
    last_refresh_time: Any = None,
    age_hours: Any = None,
    schedule_summary: Any = None,
) -> dict[str, Any]:
    case_key = _require_marker(case_id, field="case_id", pattern=_CASE_ID_RE)
    if not isinstance(status, str) or status.strip().lower() not in STATUSES:
        raise MemoryValidationError(
            "invalid_status", f"status must be one of: {', '.join(STATUSES)}"
        )
    normalized_status = status.strip().lower()
    component_value = _require_marker(component, field="component", pattern=_SNAKE_RE)
    operation_value = _require_marker(operation, field="operation", pattern=_SAFE_REF_RE)
    error_code_value = _require_text(error_code, field="error_code", max_length=200)
    evidence_value = _require_marker(evidence_ref, field="evidence_ref", pattern=_SAFE_REF_RE)

    cause_value = None if cause_code is None else _require_marker(
        cause_code, field="cause_code", pattern=_SNAKE_RE
    )
    resolution_value = None if resolution_code is None else _require_marker(
        resolution_code, field="resolution_code", pattern=_SNAKE_RE
    )
    decided_value = None if decided_by is None else _require_text(
        decided_by, field="decided_by", max_length=32
    )

    if normalized_status == "pending":
        if cause_value or resolution_value or decided_value:
            raise MemoryValidationError(
                "invalid_pending_record",
                "pending revisions must not set cause_code, resolution_code, or decided_by",
            )
    else:
        if not cause_value or not resolution_value:
            raise MemoryValidationError(
                "missing_decision_fields",
                "confirmed and rejected revisions require cause_code and resolution_code",
            )
        if decided_value != "human":
            raise MemoryValidationError(
                "human_decision_required",
                "confirmed and rejected revisions require decided_by='human'",
            )

    age_value: float | None = None
    if age_hours is not None:
        if isinstance(age_hours, bool) or not isinstance(age_hours, (int, float)):
            raise MemoryValidationError("invalid_age_hours", "age_hours must be numeric")
        age_value = float(age_hours)

    probe_json: str | None = None
    if probe_summary_json is not None:
        if isinstance(probe_summary_json, (list, dict)):
            probe_json = json.dumps(_scrub_json_strings(probe_summary_json), ensure_ascii=False)
        else:
            probe_json = _require_text(
                probe_summary_json, field="probe_summary_json", max_length=MAX_DIAGNOSIS_LENGTH
            ) or None

    return {
        "case_id": case_key,
        "revision": 0,
        "status": normalized_status,
        "component": component_value,
        "operation": operation_value,
        "error_code": error_code_value,
        "evidence_ref": evidence_value,
        "cause_code": cause_value,
        "resolution_code": resolution_value,
        "decided_by": decided_value,
        "dataset_id": _optional_text(dataset_id, field="dataset_id", max_length=200),
        "dataset_name": _optional_text(dataset_name, field="dataset_name", max_length=200),
        "workspace": _optional_text(workspace, field="workspace", max_length=200),
        "detected_at": _optional_text(detected_at, field="detected_at", max_length=64),
        "refresh_request_id": _optional_text(
            refresh_request_id, field="refresh_request_id", max_length=200
        ),
        "error_message": _optional_text(error_message, field="error_message"),
        "probe_summary_json": probe_json,
        "diagnosis_md": _optional_text(
            diagnosis_md, field="diagnosis_md", max_length=MAX_DIAGNOSIS_LENGTH
        ),
        "fix_applied": _optional_text(fix_applied, field="fix_applied"),
        "last_refresh_time": _optional_text(
            last_refresh_time, field="last_refresh_time", max_length=64
        ),
        "age_hours": age_value,
        "schedule_summary": _optional_text(schedule_summary, field="schedule_summary", max_length=400),
    }


def validate_snake_code(value: Any, *, field: str) -> str:
    if not isinstance(value, str) or not _SNAKE_RE.fullmatch(value.strip()):
        raise MemoryValidationError("invalid_field", f"{field} must be snake_case")
    return value.strip()

