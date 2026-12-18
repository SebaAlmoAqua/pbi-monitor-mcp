"""Workspace capability checks and Microsoft Graph workbook access probe.

Workspace checks are read-only Fabric/Power BI GET calls. The Excel probe only
lists worksheets and, behind explicit opt-in, opens and closes a non-persistent
Graph workbook session to test write access; it never edits cells or content
and never returns or logs access tokens.
"""

from __future__ import annotations

import json
import urllib.parse
from typing import Any
from collections.abc import Mapping

from . import probes
from .fabric.client import FabClient
from .probes import AuthTokenError, classify_http_status, sanitize_message, sharepoint

PBI_WRITE_PROBE_ENV = "PBI_WRITE_PROBE"
HTTP_TIMEOUT = 30
_WRITE_ROLES = {"admin", "member", "contributor"}


def write_probe_allowed(environ: Mapping[str, str] | None = None) -> bool:
    from .contracts import explicit_switch

    return explicit_switch(environ, PBI_WRITE_PROBE_ENV)


def _error_code(exc: BaseException) -> str:
    code = getattr(exc, "code", None)
    if code:
        return str(code)
    status_code = getattr(exc, "status_code", None)
    if isinstance(status_code, int):
        return f"http_{status_code}"
    return "source_error"


def _inventory_workspaces(config: Any) -> list[tuple[str, str]] | None:
    path = getattr(config, "inventory_path", None)
    if path is None or not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    datasets = data.get("datasets")
    if not isinstance(datasets, list):
        return None
    entries: list[tuple[str, str]] = []
    seen: set[str] = set()
    for dataset in datasets:
        if not isinstance(dataset, dict):
            continue
        workspace_id = str(dataset.get("workspace_id") or "").strip()
        workspace_name = str(dataset.get("workspace_name") or "").strip()
        key = workspace_id or workspace_name
        if not key or key.casefold() in seen:
            continue
        seen.add(key.casefold())
        entries.append((workspace_id, workspace_name))
    return entries or None


def _groups_workspaces(client: Any) -> list[tuple[str, str]]:
    payload = client.api("/groups", audience="powerbi")
    raw = payload.get("value") if isinstance(payload, Mapping) else None
    entries: list[tuple[str, str]] = []
    seen: set[str] = set()
    for group in raw or []:
        if not isinstance(group, Mapping):
            continue
        workspace_id = str(group.get("id") or "").strip()
        workspace_name = str(group.get("name") or "").strip()
        key = workspace_id or workspace_name
        if not key or key.casefold() in seen:
            continue
        seen.add(key.casefold())
        entries.append((workspace_id, workspace_name))
    return entries


def _matches_filter(workspace_id: str, workspace_name: str, needle: str | None) -> bool:
    if not needle:
        return True
    return needle in workspace_id.casefold() or needle in workspace_name.casefold()


def _workspace_capability(
    client: Any, workspace_id: str, workspace_name: str, account: str
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "workspace_id": workspace_id or None,
        "workspace_name": workspace_name or None,
        "status": "ok",
        "isOnDedicatedCapacity": None,
        "capacityId": None,
        "role": None,
        "role_assignments_count": None,
        "update_definition_supported": False,
        "refresh_limit_per_day": None,
        "recommended_write_path": "desktop_publish",
    }
    if not workspace_id:
        item.update(status="error", error="workspace_id_missing")
        return item
    try:
        group = client.api(f"/groups/{workspace_id}", audience="powerbi")
        assignments = client.api(
            f"/workspaces/{workspace_id}/roleAssignments", audience="fabric"
        )
    except Exception as exc:
        item.update(status="error", error=_error_code(exc))
        return item
    if not isinstance(group, Mapping):
        group = {}
    dedicated = bool(group.get("isOnDedicatedCapacity"))
    capacity_id = group.get("capacityId") or None
    raw_assignments = (
        assignments.get("value") if isinstance(assignments, Mapping) else assignments
    )
    entries = raw_assignments if isinstance(raw_assignments, list) else []
    account_norm = str(account or "").strip().casefold()
    role: str | None = None
    if account_norm:
        for entry in entries:
            if not isinstance(entry, Mapping):
                continue
            principal = entry.get("principal")
            principal_map = principal if isinstance(principal, Mapping) else {}
            details = principal_map.get("userDetails")
            details_map = details if isinstance(details, Mapping) else {}
            upn = (
                details_map.get("userPrincipalName")
                or principal_map.get("userPrincipalName")
                or entry.get("userPrincipalName")
            )
            if isinstance(upn, str) and upn.strip().casefold() == account_norm:
                role = str(entry.get("role") or "").strip() or None
                break
    role_norm = (role or "").casefold()
    update_supported = dedicated and role_norm in _WRITE_ROLES
    item.update(
        isOnDedicatedCapacity=dedicated,
        capacityId=capacity_id,
        role=role,
        role_assignments_count=len(entries),
        update_definition_supported=update_supported,
        refresh_limit_per_day=48 if dedicated else 8,
        recommended_write_path=(
            "update_definition" if update_supported else "desktop_publish"
        ),
    )
    return item


def workspace_capabilities(
    config: Any,
    *,
    workspace: str | None = None,
    account: str | None = None,
    client: Any = None,
) -> dict[str, Any]:
    """Report Fabric capacity, role and write-path capabilities per workspace."""
    resolved_account = str(account or getattr(config, "account", "") or "")
    if client is None:
        try:
            client = FabClient(getattr(config, "fab_cmd", None))
        except Exception as exc:
            return {
                "status": "source_unavailable",
                "error": "client_unavailable",
                "account": resolved_account,
                "source": "unavailable",
                "count": 0,
                "workspaces": [],
                "detail": sanitize_message(exc, 240),
            }
    entries = _inventory_workspaces(config)
    source = "inventory"
    if entries is None:
        source = "groups"
        try:
            entries = _groups_workspaces(client)
        except Exception as exc:
            return {
                "status": "error",
                "error": _error_code(exc),
                "account": resolved_account,
                "source": source,
                "count": 0,
                "workspaces": [],
            }
    needle = str(workspace or "").strip().casefold() or None
    filtered = [
        (workspace_id, workspace_name)
        for workspace_id, workspace_name in entries
        if _matches_filter(workspace_id, workspace_name, needle)
    ]
    items = [
        _workspace_capability(client, workspace_id, workspace_name, resolved_account)
        for workspace_id, workspace_name in filtered
    ]
    return {
        "status": "ok",
        "account": resolved_account,
        "source": source,
        "count": len(items),
        "workspaces": items,
    }


def excel_access(
    url: str,
    *,
    probe_write: bool = False,
    token: str | None = None,
) -> dict[str, Any]:
    """Report read access (and optional write access) for one Excel URL."""
    target = str(url or "").strip()
    result: dict[str, Any] = {
        "status": "error",
        "url": target,
        "drive_id": None,
        "item_id": None,
        "item_name": None,
        "worksheets": [],
        "read_access": False,
        "write_access": None,
        "error_class": None,
        "message": "",
    }
    if not target:
        result.update(error_class="not_found", message="url is required")
        return result
    if token is None:
        try:
            token = probes.get_az_access_token("graph")
        except AuthTokenError as exc:
            result.update(
                error_class="auth",
                message=f"Microsoft Graph token unavailable: {sanitize_message(exc, 200)}",
            )
            return result
        except Exception as exc:
            result.update(
                error_class="auth",
                message=f"Microsoft Graph token unavailable: {sanitize_message(exc, 200)}",
            )
            return result
    try:
        resolved = sharepoint.resolve_drive_item(token, target)
    except Exception as exc:
        result.update(
            error_class="unknown",
            message=f"SharePoint resolution failed: {sanitize_message(exc, 200)}",
        )
        return result
    if not isinstance(resolved, Mapping) or not resolved.get("ok"):
        resolved = resolved if isinstance(resolved, Mapping) else {}
        result.update(
            error_class=resolved.get("error_class") or "unknown",
            message=sanitize_message(
                resolved.get("message") or "SharePoint item could not be resolved", 300
            ),
        )
        return result
    item = resolved.get("item") if isinstance(resolved.get("item"), Mapping) else {}
    parent = item.get("parentReference") if isinstance(item.get("parentReference"), Mapping) else {}
    drive_id = str(resolved.get("drive_id") or parent.get("driveId") or "")
    item_id = str(item.get("id") or "")
    result.update(
        drive_id=drive_id or None,
        item_id=item_id or None,
        item_name=item.get("name"),
    )
    if not drive_id or not item_id:
        result.update(
            error_class="not_found",
            message="Resolved drive item is missing drive_id or item_id",
        )
        return result
    base = (
        f"{sharepoint.GRAPH_BASE}/drives/{urllib.parse.quote(drive_id, safe='')}"
        f"/items/{urllib.parse.quote(item_id, safe='')}/workbook"
    )
    worksheets_result = sharepoint._http_json(f"{base}/worksheets", token)
    if not worksheets_result.get("ok"):
        result.update(
            error_class=worksheets_result.get("error_class") or "unknown",
            message=sanitize_message(
                worksheets_result.get("message")
                or "Graph workbook worksheets request failed",
                300,
            ),
        )
        return result
    data = worksheets_result.get("data") if isinstance(worksheets_result.get("data"), Mapping) else {}
    raw_sheets = data.get("value") if isinstance(data.get("value"), list) else []
    names = [
        str(sheet.get("name") or "")
        for sheet in raw_sheets
        if isinstance(sheet, Mapping) and sheet.get("name") is not None
    ]
    result.update(
        status="ok",
        read_access=True,
        worksheets=names,
        error_class=None,
        message="",
    )
    if not probe_write:
        return result
    create_result = sharepoint._http_json(
        f"{base}/createSession",
        token,
        method="POST",
        body={"persistChanges": False},
    )
    if not create_result.get("ok"):
        result.update(
            write_access=False,
            error_class=create_result.get("error_class") or "unknown",
            message=sanitize_message(
                create_result.get("message") or "Graph workbook createSession failed",
                300,
            ),
        )
        return result
    result.update(write_access=True, error_class=None, message="")
    session_id: str | None = None
    create_data = create_result.get("data") if isinstance(create_result.get("data"), Mapping) else {}
    if create_data.get("id"):
        session_id = str(create_data["id"])
    response_headers = (
        create_result.get("headers")
        if isinstance(create_result.get("headers"), Mapping)
        else {}
    )
    if not session_id:
        for key, value in response_headers.items():
            if str(key).lower() == "workbook-session-id" and value:
                session_id = str(value)
                break
    if session_id:
        try:
            sharepoint._http_json(
                f"{base}/closeSession",
                token,
                method="POST",
                headers={"workbook-session-id": session_id},
            )
        except Exception:
            pass
    return result
