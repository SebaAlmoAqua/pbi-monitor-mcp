"""Build the read-only Fabric inventory for published Power BI semantic models."""

from __future__ import annotations

import json
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .client import FabApiError, FabClient
from .definitions import collect_definition_sources, sanitize_path_segment

DEFAULT_ACCOUNT = "reportes.magallanes@aquachile.com"
DEFAULT_TOP = 10
_OPTIONAL_ERROR_STATUSES = {400, 404, 409, 415}


def now_utc_iso() -> str:
    """Current UTC timestamp as an ISO-8601 string with ``Z`` suffix."""
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _empty_schedule() -> dict[str, Any]:
    return {"enabled": False, "days": [], "times": [], "timezone": None}


def _get_optional(client: Any, path: str, default: Any) -> Any:
    """GET an optional endpoint, treating expected unsupported errors as default."""
    try:
        payload = client.api(path)
    except FabApiError as exc:
        if exc.status_code in _OPTIONAL_ERROR_STATUSES:
            if callable(default):
                return default()
            return default
        raise
    if payload is None:
        if callable(default):
            return default()
        return default
    return payload


def parse_refresh_error(raw: Any) -> tuple[str | None, str | None]:
    """Parse ``serviceExceptionJson`` into ``(error_code, error_message)``.

    Handles both outer ``errorCode``/``errorDescription`` envelopes and nested
    structured error JSON embedded in ``errorDescription``. The raw string is
    preserved separately as ``error_raw``.
    """
    if raw is None:
        return None, None
    if isinstance(raw, str):
        raw_str = raw.strip()
    else:
        try:
            raw_str = json.dumps(raw, ensure_ascii=False)
        except (TypeError, ValueError):
            raw_str = str(raw)
    if not raw_str:
        return None, None

    try:
        outer = json.loads(raw_str)
    except ValueError:
        return None, raw_str
    if not isinstance(outer, dict):
        return None, raw_str

    code: str | None = None
    message: str | None = None
    description = outer.get("errorDescription")

    if outer.get("errorCode"):
        code = str(outer["errorCode"])
    err = outer.get("error")
    if isinstance(err, dict):
        if not code and err.get("code"):
            code = str(err["code"])
        if isinstance(err.get("message"), str) and err["message"]:
            message = err["message"]
    elif not code and outer.get("code"):
        code = str(outer["code"])

    if isinstance(description, str) and description.strip():
        desc_str = description.strip()
        json_start = desc_str.find("{")
        if json_start >= 0:
            nested: Any = None
            trailing = ""
            try:
                nested, end = json.JSONDecoder().raw_decode(desc_str[json_start:])
                trailing = desc_str[json_start + end :].strip()
            except ValueError:
                nested = None
            if isinstance(nested, dict):
                nerr = nested.get("error") if isinstance(nested.get("error"), dict) else nested
                if not isinstance(nerr, dict):
                    nerr = {}
                pbi_error = nerr.get("pbi.error") if isinstance(nerr.get("pbi.error"), dict) else {}
                nested_code = nerr.get("code") or pbi_error.get("code")
                if nested_code:
                    code = str(nested_code)
                underlying = None
                details = pbi_error.get("details")
                if isinstance(details, list):
                    for detail in details:
                        if not isinstance(detail, dict):
                            continue
                        detail_code = str(detail.get("code") or "")
                        if detail_code == "DM_ErrorDetailNameCode_UnderlyingErrorMessage" or detail_code.endswith(
                            "UnderlyingErrorMessage"
                        ):
                            value = (detail.get("detail") or {}).get("value")
                            if value:
                                underlying = str(value)
                                break
                nested_message = nerr.get("message") or underlying
                if nested_message:
                    message = str(nested_message)
                if trailing:
                    if message:
                        if trailing not in message:
                            message = f"{message} {trailing}"
                    else:
                        message = trailing
            elif json_start == 0:
                message = None
            elif message is None:
                message = desc_str
        elif message is None:
            message = desc_str

    return (code if code else None, message if message else None)


def _parse_schedule(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        return _empty_schedule()
    days = payload.get("days")
    times = payload.get("times")
    return {
        "enabled": bool(payload.get("enabled", False)),
        "days": list(days) if isinstance(days, list) else [],
        "times": list(times) if isinstance(times, list) else [],
        "timezone": payload.get("localTimeZoneId"),
    }


def _fetch_refresh_detail(
    client: Any,
    workspace_id: str,
    dataset_id: str,
    request_id: str,
) -> dict[str, Any] | None:
    path = f"/groups/{workspace_id}/datasets/{dataset_id}/refreshes/{request_id}"
    try:
        payload = client.api(path)
    except FabApiError as exc:
        if exc.status_code == 401:
            raise
        return None
    return payload if isinstance(payload, dict) else None


def _parse_refresh_history(
    client: Any,
    workspace_id: str,
    dataset_id: str,
    raw_history: list[Any],
) -> list[dict[str, Any]]:
    parsed: list[dict[str, Any]] = []
    for raw in raw_history:
        if not isinstance(raw, dict):
            continue
        raw_error = raw.get("serviceExceptionJson")
        if raw_error is not None and not isinstance(raw_error, str):
            raw_error = json.dumps(raw_error, ensure_ascii=False)
        entry: dict[str, Any] = {
            "status": raw.get("status"),
            "start": raw.get("startTime"),
            "end": raw.get("endTime"),
            "refresh_type": raw.get("refreshType"),
            "request_id": raw.get("requestId"),
            "error_code": None,
            "error_message": None,
            "error_raw": raw_error,
        }
        code, message = parse_refresh_error(raw_error)

        status_text = str(entry.get("status") or "").strip().lower()
        if status_text == "failed" and entry.get("request_id"):
            detail = _fetch_refresh_detail(client, workspace_id, dataset_id, str(entry["request_id"]))
            if isinstance(detail, dict):
                detail_error = detail.get("serviceExceptionJson")
                if detail_error is not None and not isinstance(detail_error, str):
                    detail_error = json.dumps(detail_error, ensure_ascii=False)
                if detail_error:
                    detail_code, detail_message = parse_refresh_error(detail_error)
                    if entry["error_raw"] is None:
                        entry["error_raw"] = detail_error
                    code = code or detail_code
                    message = message or detail_message

        entry["error_code"] = code
        entry["error_message"] = message
        parsed.append(entry)
    return parsed


def _collect_reports_map(client: Any, workspace_id: str) -> dict[str, list[str]]:
    payload = _get_optional(client, f"/groups/{workspace_id}/reports", {"value": []})
    reports = payload.get("value") if isinstance(payload, dict) else None
    mapping: dict[str, list[str]] = {}
    if not isinstance(reports, list):
        return mapping
    for report in reports:
        if not isinstance(report, dict):
            continue
        dataset_id = report.get("datasetId")
        name = report.get("name")
        if not dataset_id or not name:
            continue
        bucket = mapping.setdefault(str(dataset_id), [])
        if str(name) not in bucket:
            bucket.append(str(name))
    for names in mapping.values():
        names.sort(key=str.casefold)
    return mapping


def _matches_workspace(workspace: dict[str, Any], wanted: str) -> bool:
    needle = wanted.strip().lower()
    identifier = str(workspace.get("id") or "").strip().lower()
    name = str(workspace.get("name") or "").strip().lower()
    return needle in {identifier, name}


def collect_inventory(
    client: Any,
    *,
    workspace: str | None = None,
    top: int = DEFAULT_TOP,
    skip_definitions: bool = False,
    definitions_dir: str | Path | None = None,
    account: str = DEFAULT_ACCOUNT,
    collected_at: str | None = None,
) -> dict[str, Any]:
    """Collect the inventory for all workspaces visible to the signed-in account."""
    top = max(1, int(top))
    timestamp = collected_at or now_utc_iso()
    groups_payload = client.api("/groups")
    workspaces = groups_payload.get("value") if isinstance(groups_payload, dict) else None
    if not isinstance(workspaces, list):
        workspaces = []
    workspaces = [ws for ws in workspaces if isinstance(ws, dict) and ws.get("id")]

    if workspace:
        filtered = [ws for ws in workspaces if _matches_workspace(ws, workspace)]
        if not filtered:
            available = ", ".join(sorted(str(w.get("name") or "").strip() for w in workspaces))
            raise ValueError(f"Workspace not found: {workspace!r} (available: {available})")
        workspaces = filtered

    workspaces.sort(key=lambda w: (str(w.get("name") or "").strip().casefold(), str(w.get("id"))))
    definitions_root = Path(definitions_dir) if definitions_dir is not None else None
    datasets_out: list[dict[str, Any]] = []

    for ws in workspaces:
        workspace_id = str(ws.get("id"))
        workspace_name = str(ws.get("name") or "")
        ws_raw = workspace_name.strip() or workspace_id
        reports_map = _collect_reports_map(client, workspace_id)
        datasets_payload = _get_optional(
            client, f"/groups/{workspace_id}/datasets", {"value": []}
        )
        datasets = datasets_payload.get("value") if isinstance(datasets_payload, dict) else None
        if not isinstance(datasets, list):
            datasets = []
        datasets = [ds for ds in datasets if isinstance(ds, dict) and ds.get("id")]
        datasets.sort(key=lambda d: (str(d.get("name") or "").strip().casefold(), str(d.get("id"))))

        for ds in datasets:
            dataset_id = str(ds.get("id"))
            dataset_name = str(ds.get("name") or "")
            is_refreshable = bool(ds.get("isRefreshable", False))

            if is_refreshable:
                schedule_payload = _get_optional(
                    client,
                    f"/groups/{workspace_id}/datasets/{dataset_id}/refreshSchedule",
                    _empty_schedule,
                )
                schedule = _parse_schedule(schedule_payload)
                refreshes_payload = _get_optional(
                    client,
                    f"/groups/{workspace_id}/datasets/{dataset_id}/refreshes?$top={top}",
                    {"value": []},
                )
                raw_history = refreshes_payload.get("value") if isinstance(refreshes_payload, dict) else None
                if not isinstance(raw_history, list):
                    raw_history = []
            else:
                schedule = _empty_schedule()
                raw_history = []

            history = _parse_refresh_history(client, workspace_id, dataset_id, raw_history)
            last_refresh = history[0] if history else None

            datasources_payload = _get_optional(
                client,
                f"/groups/{workspace_id}/datasets/{dataset_id}/datasources",
                {"value": []},
            )
            datasources = (
                datasources_payload.get("value")
                if isinstance(datasources_payload, dict) and isinstance(datasources_payload.get("value"), list)
                else []
            )

            sources: list[dict[str, Any]] = []
            definition_path: str | None = None
            if not skip_definitions and definitions_root is not None:
                ws_dir = definitions_root / sanitize_path_segment(ws_raw, workspace_id)
                ds_dir = ws_dir / sanitize_path_segment(dataset_name.strip() or dataset_id, dataset_id)
                sources, definition_path = collect_definition_sources(
                    client, workspace_name, dataset_name, ds_dir
                )

            datasets_out.append(
                {
                    "workspace_id": workspace_id,
                    "workspace_name": workspace_name,
                    "dataset_id": dataset_id,
                    "dataset_name": dataset_name,
                    "configured_by": ds.get("configuredBy"),
                    "is_refreshable": is_refreshable,
                    "reports": list(reports_map.get(dataset_id, [])),
                    "schedule": schedule,
                    "datasources": datasources,
                    "sources": sources,
                    "last_refresh": last_refresh,
                    "refresh_history": history,
                    "definition_path": definition_path,
                }
            )

    return {"collected_at": timestamp, "account": account, "datasets": datasets_out}


def summarize_inventory(inventory: dict[str, Any]) -> dict[str, Any]:
    """Return small summary counters for CLI output."""
    datasets = [ds for ds in inventory.get("datasets") or [] if isinstance(ds, dict)]
    failed = 0
    no_history = 0
    by_kind: Counter[str] = Counter()
    total_sources = 0
    for ds in datasets:
        last = ds.get("last_refresh")
        if not isinstance(last, dict) or not last:
            no_history += 1
        elif str(last.get("status") or "").strip().lower() == "failed":
            failed += 1
        for source in ds.get("sources") or []:
            if isinstance(source, dict):
                total_sources += 1
                by_kind[str(source.get("kind") or "other")] += 1
    workspaces = {(ds.get("workspace_id") or "") for ds in datasets}
    return {
        "workspaces": len(workspaces),
        "datasets": len(datasets),
        "failed": failed,
        "no_history": no_history,
        "sources": total_sources,
        "by_kind": dict(sorted(by_kind.items())),
    }
