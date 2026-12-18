"""Detection rules over the Fabric inventory.

Flags failed/unknown refreshes, stale completed refreshes, never-refreshed
datasets, and disabled schedules on refreshable datasets.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

COMPLETED_STATUSES = {"completed", "succeeded", "success", "done"}
FAILED_STATUSES = {"failed", "failure", "error"}
UNKNOWN_STATUSES = {"unknown", "cancelled", "canceled", "inprogress", "in progress", "queued"}
NEVER_STATUSES = {"", "none", "notrefreshed", "neverrefreshed", "not refreshed"}
DISABLED_STATUSES = {"disabled"}


@dataclass
class Issue:
    dataset_id: str
    dataset_name: str
    workspace_id: str
    workspace_name: str
    kind: str
    detected_at: str
    error_code: str | None = None
    error_message: str | None = None
    error_raw: str | None = None
    refresh_request_id: str | None = None
    last_refresh_time: str | None = None
    schedule: dict[str, Any] = field(default_factory=dict)
    sources: list[dict[str, Any]] = field(default_factory=list)
    definition_path: str | None = None
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "dataset_id": self.dataset_id,
            "dataset_name": self.dataset_name,
            "workspace_id": self.workspace_id,
            "workspace_name": self.workspace_name,
            "kind": self.kind,
            "detected_at": self.detected_at,
            "error_code": self.error_code,
            "error_message": self.error_message,
            "error_raw": self.error_raw,
            "refresh_request_id": self.refresh_request_id,
            "last_refresh_time": self.last_refresh_time,
            "schedule": self.schedule,
            "sources": self.sources,
            "definition_path": self.definition_path,
            "details": self.details,
        }


_FRACTION_RE = re.compile(r"(\.\d{6})\d+")


def parse_timestamp(value: Any) -> datetime | None:
    """Parse ISO-8601 timestamps (including 7-digit fractional seconds and Z)."""
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value).strip()
        if not text:
            return None
        text = _FRACTION_RE.sub(r"\1", text)
        text = text.replace("Z", "+00:00").replace("z", "+00:00")
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _status(value: Any) -> str:
    return str(value).strip().lower() if value is not None else ""


def _latest_completed(dataset: dict[str, Any]) -> datetime | None:
    candidates: list[datetime] = []
    last = dataset.get("last_refresh") or {}
    if isinstance(last, dict) and _status(last.get("status")) in COMPLETED_STATUSES:
        ts = parse_timestamp(last.get("end") or last.get("start"))
        if ts:
            candidates.append(ts)
    history = dataset.get("refresh_history") or []
    if isinstance(history, list):
        for entry in history:
            if not isinstance(entry, dict):
                continue
            if _status(entry.get("status")) in COMPLETED_STATUSES:
                ts = parse_timestamp(
                    entry.get("end")
                    or entry.get("completed_at")
                    or entry.get("refresh_time")
                    or entry.get("start")
                )
                if ts:
                    candidates.append(ts)
    return max(candidates) if candidates else None


def _pick_error_fields(last: dict[str, Any]) -> tuple[str | None, str | None, str | None]:
    raw = last.get("error_raw")
    if raw is not None and not isinstance(raw, str):
        raw = str(raw)
    code = last.get("error_code")
    message = last.get("error_message")
    if not message and raw:
        message = raw
    return (
        str(code) if code not in (None, "") else None,
        str(message) if message not in (None, "") else None,
        raw if raw not in (None, "") else None,
    )


def _matches_workspace(dataset: dict[str, Any], workspace: str | None) -> bool:
    if not workspace:
        return True
    needle = workspace.strip().lower()
    return (
        str(dataset.get("workspace_id", "")).strip().lower() == needle
        or str(dataset.get("workspace_name", "")).strip().lower() == needle
    )


def detect_inventory(
    inventory: dict[str, Any],
    *,
    stale_hours: float = 36.0,
    workspace: str | None = None,
    now: datetime | str | None = None,
) -> list[Issue]:
    """Return detected issues for all refreshable datasets in the inventory."""
    now_dt = parse_timestamp(now) if now is not None else datetime.now(timezone.utc)
    if now_dt is None:
        now_dt = datetime.now(timezone.utc)
    detected_at = _iso(now_dt)
    stale_delta = timedelta(hours=stale_hours)
    issues: list[Issue] = []

    for dataset in inventory.get("datasets") or []:
        if not isinstance(dataset, dict):
            continue
        if dataset.get("is_refreshable") is False:
            continue
        if not _matches_workspace(dataset, workspace):
            continue

        dataset_id = str(dataset.get("dataset_id") or "")
        dataset_name = str(dataset.get("dataset_name") or dataset_id)
        workspace_id = str(dataset.get("workspace_id") or "")
        workspace_name = str(dataset.get("workspace_name") or "")
        last = dataset.get("last_refresh") or {}
        if not isinstance(last, dict):
            last = {}
        schedule = dataset.get("schedule") or {}
        if not isinstance(schedule, dict):
            schedule = {}
        sources = dataset.get("sources") or []
        if not isinstance(sources, list):
            sources = []
        definition_path = dataset.get("definition_path")

        def make(kind: str, **extra: Any) -> Issue:
            base = dict(
                dataset_id=dataset_id,
                dataset_name=dataset_name,
                workspace_id=workspace_id,
                workspace_name=workspace_name,
                kind=kind,
                detected_at=detected_at,
                schedule=dict(schedule),
                sources=list(sources),
                definition_path=str(definition_path) if definition_path else None,
            )
            base.update(extra)
            return Issue(**base)

        status = _status(last.get("status"))
        error_code, error_message, error_raw = _pick_error_fields(last)
        request_id = last.get("request_id")
        last_time = last.get("end") or last.get("start")

        flagged_failure = False
        if status in FAILED_STATUSES:
            flagged_failure = True
            issues.append(
                make(
                    "refresh_failed",
                    error_code=error_code,
                    error_message=error_message,
                    error_raw=error_raw,
                    refresh_request_id=str(request_id) if request_id else None,
                    last_refresh_time=str(last_time) if last_time else None,
                    details={"refresh_status": last.get("status")},
                )
            )
        elif status in UNKNOWN_STATUSES:
            flagged_failure = True
            issues.append(
                make(
                    "refresh_unknown",
                    error_code=error_code,
                    error_message=error_message,
                    error_raw=error_raw,
                    refresh_request_id=str(request_id) if request_id else None,
                    last_refresh_time=str(last_time) if last_time else None,
                    details={"refresh_status": last.get("status")},
                )
            )
        elif status in NEVER_STATUSES or not last:
            flagged_failure = True
            issues.append(
                make(
                    "never_refreshed",
                    refresh_request_id=str(request_id) if request_id else None,
                    last_refresh_time=str(last_time) if last_time else None,
                    details={"refresh_status": last.get("status")},
                )
            )
        elif status in DISABLED_STATUSES:
            flagged_failure = True
            issues.append(
                make(
                    "schedule_disabled",
                    last_refresh_time=str(last_time) if last_time else None,
                    details={"refresh_status": last.get("status")},
                )
            )

        schedule_disabled = schedule.get("enabled") is False
        if schedule_disabled and status not in DISABLED_STATUSES:
            issues.append(
                make(
                    "schedule_disabled",
                    last_refresh_time=str(last_time) if last_time else None,
                    details={"refresh_status": last.get("status")},
                )
            )

        if not flagged_failure and status in COMPLETED_STATUSES:
            completed_at = _latest_completed(dataset)
            if completed_at is None:
                issues.append(
                    make(
                        "stale_refresh",
                        error_code=error_code,
                        error_message=error_message or "Completed refresh has no timestamp.",
                        details={"reason": "missing_completion_timestamp"},
                    )
                )
            else:
                age = now_dt - completed_at
                if age > stale_delta:
                    issues.append(
                        make(
                            "stale_refresh",
                            error_code=error_code,
                            error_message=error_message,
                            last_refresh_time=_iso(completed_at),
                            details={
                                "age_hours": round(age.total_seconds() / 3600.0, 2),
                                "stale_hours": stale_hours,
                            },
                        )
                    )

    return issues
