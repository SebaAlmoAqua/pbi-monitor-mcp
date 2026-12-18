"""Pure validators and seed metadata for the PBI remediation playbooks."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from .contracts import PlaybookValidationError
from .incident_memory import (
    DEFAULT_MAX_ROWS,
    MAX_DIAGNOSIS_LENGTH,
    MAX_ROWS_LIMIT,
    PLAYBOOK_WARNING,
    _optional_text,
    _require_text,
    validate_max_rows,
)

_PLAYBOOK_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
_SOURCE_KIND_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_CAUSE_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_STATUSES = ("pending", "confirmed", "rejected")

PLAYBOOK_SEED_META: tuple[dict[str, Any], ...] = (
    {
        "playbook_key": "sql_historico_magallanes",
        "title": "SQL historico_magallanes (innova-reader MCP)",
        "source_kind": "sql_historico_magallanes",
        "cause_codes": (
            "source_unreachable",
            "source_authentication_failed",
            "source_access_denied",
            "source_object_missing",
            "source_column_missing",
            "source_column_mismatch",
            "source_stale_data",
            "query_timeout",
        ),
        "summary": (
            "Refresh failures backed by SQL Server historico_magallanes on the on-prem "
            "gateway: pivot to innova-reader read-only MCP tools and the Innova graph/memory."
        ),
        "file": "sql_historico_magallanes.md",
    },
    {
        "playbook_key": "synapse_ondemand",
        "title": "Azure Synapse ondemand (synapse-reader MCP)",
        "source_kind": "synapse_ondemand",
        "cause_codes": (
            "query_timeout",
            "source_object_missing",
            "source_column_mismatch",
            "source_stale_data",
            "source_authentication_failed",
        ),
        "summary": (
            "Refresh failures backed by Azure Synapse serverless ondemand views: pivot to "
            "synapse-reader read-only MCP tools and the Synapse graph/memory."
        ),
        "file": "synapse_ondemand.md",
    },
    {
        "playbook_key": "sharepoint_excel",
        "title": "SharePoint / OneDrive Excel (Graph probes + cell hygiene)",
        "source_kind": "sharepoint_excel",
        "cause_codes": (
            "source_column_missing",
            "source_sheet_or_table_missing",
            "data_format_error",
            "source_column_mismatch",
            "source_bad_values",
            "source_access_denied",
        ),
        "summary": (
            "Refresh failures against SharePoint/OneDrive Excel workbooks: use read-only "
            "Graph probes and workbook structure checks without editing production files."
        ),
        "file": "sharepoint_excel.md",
    },
    {
        "playbook_key": "gateway_credentials",
        "title": "Gateway, credentials, auth, and IP mismatch",
        "source_kind": "gateway_credentials",
        "cause_codes": (
            "credentials_expired",
            "gateway_refresh_failure",
            "gateway_timeout",
            "source_authentication_failed",
            "source_access_denied",
            "source_unreachable",
            "source_connectivity_error",
        ),
        "summary": (
            "Gateway path, credential expiry, authentication rejection, or network/IP "
            "allowlist mismatch behind Power BI refresh failures."
        ),
        "file": "gateway_credentials.md",
    },
)


def _assets_dir() -> Path:
    return Path(__file__).resolve().parent / "assets" / "playbooks"


def seed_playbook_body(file_name: str) -> str:
    """Load one bundled playbook markdown body; empty string when missing."""
    path = _assets_dir() / file_name
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return ""


def seed_requests() -> list[dict[str, Any]]:
    requests: list[dict[str, Any]] = []
    for meta in PLAYBOOK_SEED_META:
        body = seed_playbook_body(str(meta["file"]))
        requests.append(
            {
                "playbook_key": meta["playbook_key"],
                "title": meta["title"],
                "source_kind": meta["source_kind"],
                "cause_codes": list(meta["cause_codes"]),
                "summary": meta["summary"],
                "body_md": body or str(meta["summary"]),
                "evidence_ref": f"playbook:seed:{meta['playbook_key']}",
                "status": "confirmed",
            }
        )
    return requests


def validate_playbook_key(value: Any) -> str:
    if not isinstance(value, str) or not _PLAYBOOK_KEY_RE.fullmatch(value.strip().lower()):
        raise PlaybookValidationError(
            "invalid_playbook_key",
            "playbook_key must be lowercase snake_case, dotted, or hyphenated",
        )
    return value.strip().lower()


def validate_source_kind(value: Any) -> str:
    if not isinstance(value, str) or not _SOURCE_KIND_RE.fullmatch(value.strip().lower()):
        raise PlaybookValidationError(
            "invalid_source_kind", "source_kind must be lowercase snake_case"
        )
    return value.strip().lower()


def normalize_cause_codes(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        raw_items = [part.strip() for part in value.replace(";", ",").split(",")]
    elif isinstance(value, (list, tuple)):
        raw_items = [str(part).strip() for part in value]
    else:
        raise PlaybookValidationError(
            "invalid_cause_codes", "cause_codes must be a list or comma-separated string"
        )
    codes: list[str] = []
    for item in raw_items:
        if not item:
            continue
        lowered = item.lower()
        if not _CAUSE_RE.fullmatch(lowered):
            raise PlaybookValidationError(
                "invalid_cause_codes",
                f"cause code {item!r} must be snake_case",
            )
        if lowered not in codes:
            codes.append(lowered)
    if len(codes) > 40:
        raise PlaybookValidationError(
            "invalid_cause_codes", "cause_codes must contain at most 40 entries"
        )
    return codes


def parse_playbook_search_request(
    *,
    cause_code: Any = None,
    source_kind: Any = None,
    keyword: Any = None,
    max_rows: Any = DEFAULT_MAX_ROWS,
) -> dict[str, Any]:
    parsed: dict[str, Any] = {
        "cause_code": None,
        "source_kind": None,
        "keyword": None,
        "max_rows": 0,
    }
    if cause_code is not None:
        if not isinstance(cause_code, str) or not _CAUSE_RE.fullmatch(cause_code.strip().lower()):
            raise PlaybookValidationError(
                "invalid_cause_code", "cause_code must be lowercase snake_case"
            )
        parsed["cause_code"] = cause_code.strip().lower()
    if source_kind is not None:
        parsed["source_kind"] = validate_source_kind(source_kind)
    if keyword is not None:
        text = _require_text(keyword, field="keyword", max_length=160)
        parsed["keyword"] = text or None
    try:
        parsed["max_rows"] = validate_max_rows(max_rows)
    except Exception:
        raise PlaybookValidationError(
            "invalid_max_rows", f"max_rows must be an integer between 1 and {MAX_ROWS_LIMIT}"
        ) from None
    return parsed


def parse_playbook_record_request(
    *,
    playbook_key: Any,
    title: Any,
    source_kind: Any,
    summary: Any,
    body_md: Any,
    evidence_ref: Any,
    cause_codes: Any = None,
    status: Any = "pending",
    decided_by: Any = None,
) -> dict[str, Any]:
    key = validate_playbook_key(playbook_key)
    status_text = status.strip().lower() if isinstance(status, str) else ""
    if status_text not in _STATUSES:
        raise PlaybookValidationError(
            "invalid_status", f"status must be one of: {', '.join(_STATUSES)}"
        )
    title_text = _require_text(title, field="title", max_length=200)
    if not title_text:
        raise PlaybookValidationError("invalid_title", "title must not be empty")
    summary_text = _require_text(summary, field="summary", max_length=600)
    if not summary_text:
        raise PlaybookValidationError("invalid_summary", "summary must not be empty")
    body_text = _require_text(body_md, field="body_md", max_length=MAX_DIAGNOSIS_LENGTH)
    if not body_text:
        raise PlaybookValidationError("invalid_body_md", "body_md must not be empty")
    evidence_text = _require_text(evidence_ref, field="evidence_ref", max_length=200)
    if not evidence_text:
        raise PlaybookValidationError("invalid_evidence_ref", "evidence_ref must not be empty")
    decided_text = None if decided_by is None else _require_text(
        decided_by, field="decided_by", max_length=32
    )
    if status_text == "pending":
        if decided_text not in (None, "", "agent"):
            raise PlaybookValidationError(
                "invalid_pending_record", "pending playbook revisions must use decided_by='agent'"
            )
        decided_text = "agent"
    else:
        if decided_text != "human":
            raise PlaybookValidationError(
                "human_decision_required",
                "confirmed and rejected playbook revisions require decided_by='human'",
            )
    return {
        "playbook_key": key,
        "status": status_text,
        "title": title_text,
        "source_kind": validate_source_kind(source_kind),
        "cause_codes": normalize_cause_codes(cause_codes),
        "summary": summary_text,
        "body_md": body_text,
        "evidence_ref": evidence_text,
        "decided_by": decided_text,
    }


def search_match(item: dict[str, Any], parsed: dict[str, Any]) -> bool:
    if parsed["cause_code"] and parsed["cause_code"] not in item["cause_codes"]:
        return False
    if parsed["source_kind"] and parsed["source_kind"] != item["source_kind"]:
        return False
    keyword = parsed.get("keyword")
    if keyword:
        haystack = " ".join(
            [
                item.get("playbook_key", ""),
                item.get("title", ""),
                item.get("source_kind", ""),
                " ".join(item.get("cause_codes") or []),
                item.get("summary", ""),
                item.get("body_md", ""),
            ]
        ).lower()
        if keyword.lower() not in haystack:
            return False
    return True


__all__ = [
    "PLAYBOOK_SEED_META",
    "PLAYBOOK_WARNING",
    "parse_playbook_record_request",
    "parse_playbook_search_request",
    "seed_requests",
    "search_match",
    "validate_playbook_key",
]
