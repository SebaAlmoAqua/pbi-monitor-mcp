"""Tests for workspace capability checks and Excel Graph access probe."""

from __future__ import annotations

import json

import pytest

from pbi_monitor_reader import capabilities
from pbi_monitor_reader.adapter import PBIMonitorAdapter
from pbi_monitor_reader.config import Config
from pbi_monitor_reader.fabric.client import FabApiError
from pbi_monitor_reader.probes import AuthTokenError

ACCOUNT = "reportes.magallanes@aquachile.com"


def make_config(tmp_path, *, inventory=None, account=ACCOUNT) -> Config:
    state = tmp_path / "state"
    state.mkdir(parents=True, exist_ok=True)
    inventory_path = state / "fabric_inventory.json"
    if inventory is not None:
        inventory_path.write_text(json.dumps(inventory), encoding="utf-8")
    return Config(
        root=tmp_path,
        state_dir=state,
        incidents_dir=tmp_path / "incidents",
        fixes_dir=state / "fixes",
        db_path=tmp_path / "memory" / "pbi_memory.db",
        inventory_path=inventory_path,
        probes_dir=state / "probes",
        fab_cmd="fab.cmd",
        account=account,
        stale_hours=36.0,
        schedule_grace_hours=2.0,
    )


def inventory_with(workspaces):
    datasets = []
    for index, (workspace_id, workspace_name) in enumerate(workspaces):
        datasets.append(
            {
                "workspace_id": workspace_id,
                "workspace_name": workspace_name,
                "dataset_id": f"ds-{index}",
                "dataset_name": f"Dataset {index}",
            }
        )
    return {"account": ACCOUNT, "datasets": datasets}


class FakeFabClient:
    def __init__(self, responses):
        self.responses = responses
        self.calls: list[tuple[str, str]] = []

    def api(self, path, *, audience="powerbi", method="GET", body=None, timeout=None):
        assert method == "GET"
        self.calls.append((path, audience))
        key = (path, audience)
        if key in self.responses:
            value = self.responses[key]
        elif path in self.responses:
            value = self.responses[path]
        else:
            raise AssertionError(f"unexpected Fabric API call: {path} ({audience})")
        if isinstance(value, BaseException):
            raise value
        if callable(value):
            value = value(path, audience)
        return value


def role_assignments(entries):
    return {"value": entries}


def assignment(role, upn, principal_type="User"):
    # Real Fabric roleAssignments shape: principal.userDetails.userPrincipalName
    principal = {"type": principal_type}
    if upn:
        principal["userDetails"] = {"userPrincipalName": upn}
    return {"role": role, "principal": principal}


def test_workspace_capabilities_dedicated_admin_is_update_definition_capable(tmp_path):
    config = make_config(
        tmp_path,
        inventory=inventory_with(
            [
                ("ws-aq", "AQ_IND_MAG_Reportes"),
                ("ws-aq", "AQ_IND_MAG_Reportes"),
            ]
        ),
    )
    fake = FakeFabClient(
        {
            ("/groups/ws-aq", "powerbi"): {
                "isOnDedicatedCapacity": True,
                "capacityId": "97E37F08-3C3B-404D-AEA6-D446CAB1BA0E",
            },
            ("/workspaces/ws-aq/roleAssignments", "fabric"): role_assignments(
                [
                    assignment("Admin", ACCOUNT.upper()),
                    assignment("Viewer", "someone@aquachile.com"),
                ]
            ),
        }
    )

    result = capabilities.workspace_capabilities(config, client=fake)

    assert result["status"] == "ok"
    assert result["account"] == ACCOUNT
    assert result["source"] == "inventory"
    assert result["count"] == 1
    item = result["workspaces"][0]
    assert item["workspace_id"] == "ws-aq"
    assert item["workspace_name"] == "AQ_IND_MAG_Reportes"
    assert item["status"] == "ok"
    assert item["isOnDedicatedCapacity"] is True
    assert item["capacityId"] == "97E37F08-3C3B-404D-AEA6-D446CAB1BA0E"
    assert item["role"] == "Admin"
    assert item["role_assignments_count"] == 2
    assert item["update_definition_supported"] is True
    assert item["refresh_limit_per_day"] == 48
    assert item["recommended_write_path"] == "update_definition"
    assert ("/groups/ws-aq", "powerbi") in fake.calls
    assert ("/workspaces/ws-aq/roleAssignments", "fabric") in fake.calls


def test_workspace_capabilities_shared_workspace_falls_back_to_desktop_publish(tmp_path):
    config = make_config(
        tmp_path, inventory=inventory_with([("ws-cp", "Control Produccion Informes")])
    )
    fake = FakeFabClient(
        {
            ("/groups/ws-cp", "powerbi"): {
                "isOnDedicatedCapacity": False,
                "capacityId": None,
            },
            ("/workspaces/ws-cp/roleAssignments", "fabric"): role_assignments(
                [assignment("Admin", ACCOUNT)]
            ),
        }
    )

    result = capabilities.workspace_capabilities(config, client=fake)

    item = result["workspaces"][0]
    assert item["status"] == "ok"
    assert item["isOnDedicatedCapacity"] is False
    assert item["capacityId"] is None
    assert item["role"] == "Admin"
    assert item["update_definition_supported"] is False
    assert item["refresh_limit_per_day"] == 8
    assert item["recommended_write_path"] == "desktop_publish"


def test_workspace_capabilities_group_assignment_does_not_grant_user_role(tmp_path):
    config = make_config(tmp_path, inventory=inventory_with([("ws-aq", "AQ_IND_MAG_Reportes")]))
    fake = FakeFabClient(
        {
            ("/groups/ws-aq", "powerbi"): {
                "isOnDedicatedCapacity": True,
                "capacityId": "cap-1",
            },
            ("/workspaces/ws-aq/roleAssignments", "fabric"): role_assignments(
                [
                    assignment("Admin", None, principal_type="Group"),
                    assignment("Contributor", "other@aquachile.com"),
                ]
            ),
        }
    )

    result = capabilities.workspace_capabilities(config, client=fake)

    item = result["workspaces"][0]
    assert item["role"] is None
    assert item["role_assignments_count"] == 2
    assert item["update_definition_supported"] is False
    assert item["refresh_limit_per_day"] == 48
    assert item["recommended_write_path"] == "desktop_publish"


def test_workspace_capabilities_filter_matches_name_or_id_case_insensitively(tmp_path):
    config = make_config(
        tmp_path,
        inventory=inventory_with(
            [
                ("ws-aq", "AQ_IND_MAG_Reportes"),
                ("ws-cp", "Control Produccion Informes"),
            ]
        ),
    )
    responses = {
        ("/groups/ws-aq", "powerbi"): {"isOnDedicatedCapacity": True, "capacityId": "cap-aq"},
        ("/workspaces/ws-aq/roleAssignments", "fabric"): role_assignments(
            [assignment("Member", ACCOUNT)]
        ),
        ("/groups/ws-cp", "powerbi"): {"isOnDedicatedCapacity": False, "capacityId": None},
        ("/workspaces/ws-cp/roleAssignments", "fabric"): role_assignments([]),
    }
    fake = FakeFabClient(responses)

    by_name = capabilities.workspace_capabilities(config, workspace="CONTROL", client=fake)
    assert by_name["count"] == 1
    assert by_name["workspaces"][0]["workspace_id"] == "ws-cp"
    assert {call[0] for call in fake.calls} == {
        "/groups/ws-cp",
        "/workspaces/ws-cp/roleAssignments",
    }

    fake_by_id = FakeFabClient(responses)
    by_id = capabilities.workspace_capabilities(config, workspace="ws-aq", client=fake_by_id)
    assert by_id["count"] == 1
    assert by_id["workspaces"][0]["workspace_name"] == "AQ_IND_MAG_Reportes"
    assert by_id["workspaces"][0]["role"] == "Member"


def test_workspace_capabilities_isolates_per_workspace_api_errors(tmp_path):
    config = make_config(
        tmp_path,
        inventory=inventory_with(
            [
                ("ws-bad", "Broken Workspace"),
                ("ws-good", "Good Workspace"),
            ]
        ),
    )
    fake = FakeFabClient(
        {
            ("/groups/ws-bad", "powerbi"): FabApiError(
                "Fabric API error 403",
                status_code=403,
                path="/groups/ws-bad",
                code="Forbidden",
            ),
            ("/groups/ws-good", "powerbi"): {
                "isOnDedicatedCapacity": True,
                "capacityId": "cap-good",
            },
            ("/workspaces/ws-good/roleAssignments", "fabric"): role_assignments(
                [assignment("Contributor", ACCOUNT)]
            ),
        }
    )

    result = capabilities.workspace_capabilities(config, client=fake)

    assert result["status"] == "ok"
    assert result["count"] == 2
    by_id = {item["workspace_id"]: item for item in result["workspaces"]}
    assert by_id["ws-bad"]["status"] == "error"
    assert by_id["ws-bad"]["error"] == "Forbidden"
    assert by_id["ws-good"]["status"] == "ok"
    assert by_id["ws-good"]["update_definition_supported"] is True


def test_workspace_capabilities_falls_back_to_groups_when_inventory_missing(tmp_path):
    config = make_config(tmp_path)
    fake = FakeFabClient(
        {
            ("/groups", "powerbi"): {"value": [{"id": "ws-g", "name": "Group Workspace"}]},
            ("/groups/ws-g", "powerbi"): {
                "isOnDedicatedCapacity": True,
                "capacityId": "cap-g",
            },
            ("/workspaces/ws-g/roleAssignments", "fabric"): role_assignments(
                [assignment("Member", ACCOUNT)]
            ),
        }
    )

    result = capabilities.workspace_capabilities(config, client=fake)

    assert result["status"] == "ok"
    assert result["source"] == "groups"
    assert result["count"] == 1
    item = result["workspaces"][0]
    assert item["workspace_name"] == "Group Workspace"
    assert item["role"] == "Member"
    assert item["update_definition_supported"] is True


def fake_resolve_ok(token, url):
    return {
        "ok": True,
        "item": {
            "id": "ITEM1",
            "name": "CONTRASTACION.xlsx",
            "webUrl": url,
        },
        "method": "shares_u",
        "drive_id": "DRIVE1",
        "error_class": None,
        "message": "",
    }


def make_http_fake(handler):
    calls: list[dict] = []

    def fake_http(url, token, *, method="GET", body=None, headers=None, timeout=None):
        call = {
            "url": url,
            "token": token,
            "method": method,
            "body": body,
            "headers": dict(headers or {}),
        }
        calls.append(call)
        return handler(call)

    return fake_http, calls


def test_excel_access_read_lists_worksheets_and_never_returns_token(monkeypatch):
    monkeypatch.setattr(capabilities.sharepoint, "resolve_drive_item", fake_resolve_ok)
    fake_http, calls = make_http_fake(
        lambda call: {
            "ok": True,
            "status": 200,
            "data": {"value": [{"name": "MAREL"}, {"name": "Datos"}]},
            "headers": {},
            "error_class": None,
            "message": "",
        }
    )
    monkeypatch.setattr(capabilities.sharepoint, "_http_json", fake_http)

    result = capabilities.excel_access(
        "https://aquachile.sharepoint.com/sites/X/CONTRASTACION.xlsx",
        token="secret-token-value",
    )

    assert result["status"] == "ok"
    assert result["read_access"] is True
    assert result["write_access"] is None
    assert result["error_class"] is None
    assert result["worksheets"] == ["MAREL", "Datos"]
    assert result["item_id"] == "ITEM1"
    assert result["drive_id"] == "DRIVE1"
    assert len(calls) == 1
    assert calls[0]["method"] == "GET"
    assert calls[0]["url"].endswith("/drives/DRIVE1/items/ITEM1/workbook/worksheets")
    assert "secret-token-value" not in json.dumps(result)


def test_excel_access_uses_graph_token_from_az(monkeypatch):
    seen: list[str] = []
    monkeypatch.setattr(
        capabilities.probes,
        "get_az_access_token",
        lambda kind: seen.append(kind) or "token-from-az",
    )
    monkeypatch.setattr(capabilities.sharepoint, "resolve_drive_item", fake_resolve_ok)
    fake_http, calls = make_http_fake(
        lambda call: {
            "ok": True,
            "status": 200,
            "data": {"value": [{"name": "Sheet1"}]},
            "headers": {},
            "error_class": None,
            "message": "",
        }
    )
    monkeypatch.setattr(capabilities.sharepoint, "_http_json", fake_http)

    result = capabilities.excel_access("https://aquachile.sharepoint.com/sites/X/f.xlsx")

    assert result["status"] == "ok"
    assert seen == ["graph"]
    assert calls[0]["token"] == "token-from-az"


def test_excel_access_write_probe_201_reports_true_and_closes_session(monkeypatch):
    monkeypatch.setattr(capabilities.sharepoint, "resolve_drive_item", fake_resolve_ok)
    close_attempted = {"value": False}

    def handler(call):
        if call["url"].endswith("/workbook/worksheets"):
            return {
                "ok": True,
                "status": 200,
                "data": {"value": [{"name": "MAREL"}]},
                "headers": {},
                "error_class": None,
                "message": "",
            }
        if call["url"].endswith("/workbook/createSession"):
            return {
                "ok": True,
                "status": 201,
                "data": {"id": "session-123"},
                "headers": {"workbook-session-id": "session-123"},
                "error_class": None,
                "message": "",
            }
        if call["url"].endswith("/workbook/closeSession"):
            close_attempted["value"] = True
            raise RuntimeError("close failed")
        raise AssertionError(f"unexpected URL: {call['url']}")

    fake_http, calls = make_http_fake(handler)
    monkeypatch.setattr(capabilities.sharepoint, "_http_json", fake_http)

    result = capabilities.excel_access(
        "https://aquachile.sharepoint.com/sites/X/CONTRASTACION.xlsx",
        probe_write=True,
        token="tok",
    )

    assert result["status"] == "ok"
    assert result["read_access"] is True
    assert result["write_access"] is True
    assert result["error_class"] is None
    create_calls = [c for c in calls if c["url"].endswith("/workbook/createSession")]
    close_calls = [c for c in calls if c["url"].endswith("/workbook/closeSession")]
    assert len(create_calls) == 1
    assert create_calls[0]["method"] == "POST"
    assert create_calls[0]["body"] == {"persistChanges": False}
    assert close_attempted["value"] is True
    assert len(close_calls) == 1
    assert close_calls[0]["method"] == "POST"
    assert close_calls[0]["headers"].get("workbook-session-id") == "session-123"


def test_excel_access_write_probe_403_reports_false_access_denied(monkeypatch):
    monkeypatch.setattr(capabilities.sharepoint, "resolve_drive_item", fake_resolve_ok)

    def handler(call):
        if call["url"].endswith("/workbook/worksheets"):
            return {
                "ok": True,
                "status": 200,
                "data": {"value": []},
                "headers": {},
                "error_class": None,
                "message": "",
            }
        if call["url"].endswith("/workbook/createSession"):
            return {
                "ok": False,
                "status": 403,
                "data": None,
                "headers": {},
                "error_class": "access_denied",
                "message": "access denied (HTTP 403)",
            }
        raise AssertionError(f"unexpected URL: {call['url']}")

    fake_http, calls = make_http_fake(handler)
    monkeypatch.setattr(capabilities.sharepoint, "_http_json", fake_http)

    result = capabilities.excel_access(
        "https://aquachile.sharepoint.com/sites/X/CONTRASTACION.xlsx",
        probe_write=True,
        token="tok",
    )

    assert result["status"] == "ok"
    assert result["read_access"] is True
    assert result["write_access"] is False
    assert result["error_class"] == "access_denied"
    assert not any(c["url"].endswith("/workbook/closeSession") for c in calls)


def test_excel_access_item_not_found(monkeypatch):
    monkeypatch.setattr(
        capabilities.sharepoint,
        "resolve_drive_item",
        lambda token, url: {
            "ok": False,
            "item": None,
            "method": "shares_u",
            "drive_id": "",
            "error_class": "not_found",
            "message": "not found (HTTP 404)",
        },
    )

    result = capabilities.excel_access(
        "https://aquachile.sharepoint.com/sites/X/MISSING.xlsx",
        token="tok",
    )

    assert result["status"] == "error"
    assert result["read_access"] is False
    assert result["write_access"] is None
    assert result["error_class"] == "not_found"


def test_excel_access_token_failure_reports_auth(monkeypatch):
    def fail_token(kind):
        assert kind == "graph"
        raise AuthTokenError("Azure CLI (az) is not available on PATH")

    monkeypatch.setattr(capabilities.probes, "get_az_access_token", fail_token)
    monkeypatch.setattr(
        capabilities.sharepoint,
        "resolve_drive_item",
        lambda token, url: (_ for _ in ()).throw(AssertionError("resolve should not run")),
    )

    result = capabilities.excel_access(
        "https://aquachile.sharepoint.com/sites/X/f.xlsx"
    )

    assert result["status"] == "error"
    assert result["read_access"] is False
    assert result["write_access"] is None
    assert result["error_class"] == "auth"
    assert "az" in result["message"]


def test_adapter_excel_access_env_gates(tmp_path, monkeypatch):
    config = make_config(tmp_path)
    blocked = PBIMonitorAdapter(config=config, environ={})
    result = blocked.excel_access("https://aquachile.sharepoint.com/sites/X/f.xlsx")
    assert result["status"] == "source_unavailable"
    assert result["error"] == "live_probes_disabled"

    write_blocked = PBIMonitorAdapter(
        config=config, environ={"PBI_LIVE_PROBES": "1"}
    )
    result = write_blocked.excel_access(
        "https://aquachile.sharepoint.com/sites/X/f.xlsx", probe_write=True
    )
    assert result["status"] == "source_unavailable"
    assert result["error"] == "write_probe_disabled"

    calls = []

    def fake_excel_access(url, *, probe_write=False, token=None):
        calls.append((url, probe_write, token))
        return {"status": "ok", "read_access": True, "write_access": True}

    import pbi_monitor_reader.adapter as adapter_module

    monkeypatch.setattr(adapter_module, "run_excel_access", fake_excel_access)
    allowed = PBIMonitorAdapter(
        config=config,
        environ={"PBI_LIVE_PROBES": "1", "PBI_WRITE_PROBE": "1"},
    )
    result = allowed.excel_access("https://example/x.xlsx", probe_write=True)
    assert result["status"] == "ok"
    assert calls == [("https://example/x.xlsx", True, None)]


def test_adapter_workspace_capabilities_delegates(tmp_path, monkeypatch):
    config = make_config(tmp_path)
    seen = {}

    def fake_workspace_capabilities(cfg, *, workspace=None, account=None, client=None):
        seen["config"] = cfg
        seen["workspace"] = workspace
        seen["account"] = account
        return {"status": "ok", "workspaces": []}

    import pbi_monitor_reader.adapter as adapter_module

    monkeypatch.setattr(
        adapter_module, "run_workspace_capabilities", fake_workspace_capabilities
    )
    adapter = PBIMonitorAdapter(config=config, environ={})
    result = adapter.workspace_capabilities("Control")

    assert result["status"] == "ok"
    assert seen["config"] is config
    assert seen["workspace"] == "Control"
    assert seen["account"] == ACCOUNT
