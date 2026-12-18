"""Tests for pbimon.fabric.collector and the fabric CLI."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from pbi_monitor_reader.fabric.__main__ import build_parser, run_collect
from pbi_monitor_reader.fabric.collector import (
    collect_inventory,
    parse_refresh_error,
    summarize_inventory,
)
from pbi_monitor_reader.fabric.client import FabApiError

DATASET_KEYS = {
    "workspace_id",
    "workspace_name",
    "dataset_id",
    "dataset_name",
    "configured_by",
    "is_refreshable",
    "reports",
    "schedule",
    "datasources",
    "sources",
    "last_refresh",
    "refresh_history",
    "definition_path",
}

REFRESH_KEYS = {
    "status",
    "start",
    "end",
    "refresh_type",
    "request_id",
    "error_code",
    "error_message",
    "error_raw",
}


class FakeClient:
    def __init__(self):
        self.calls: list[str] = []
        self.export_calls: list[str] = []
        self.responses = {
            "/groups": {
                "value": [
                    {"id": "w1", "name": "Control Producción Informes ", "type": "Workspace"},
                    {"id": "w2", "name": "Reportes Analista CP", "type": "Workspace"},
                ]
            },
            "/groups/w1/reports": {
                "value": [
                    {"name": "Reporte B", "datasetId": "d1"},
                    {"name": "Reporte A", "datasetId": "d1"},
                    {"name": "Sin modelo", "datasetId": None},
                ]
            },
            "/groups/w2/reports": {"value": []},
            "/groups/w1/datasets": {
                "value": [
                    {
                        "id": "d1",
                        "name": "Modelo Uno",
                        "configuredBy": "reportes.magallanes@aquachile.com",
                        "isRefreshable": True,
                    },
                    {
                        "id": "d2",
                        "name": "Push Model",
                        "configuredBy": "reportes.magallanes@aquachile.com",
                        "isRefreshable": False,
                    },
                ]
            },
            "/groups/w2/datasets": {
                "value": [
                    {
                        "id": "d3",
                        "name": "Modelo Dos",
                        "configuredBy": "other@aquachile.com",
                        "isRefreshable": True,
                    }
                ]
            },
            "/groups/w1/datasets/d1/refreshSchedule": {
                "enabled": True,
                "days": ["Monday"],
                "times": ["06:00"],
                "localTimeZoneId": "UTC",
            },
            "/groups/w1/datasets/d1/datasources": {
                "value": [{"datasourceType": "Sql", "connectionDetails": {"server": "srv", "database": "db"}}]
            },
            "/groups/w1/datasets/d1/refreshes?$top=10": {
                "value": [
                    {
                        "requestId": "req-fail",
                        "refreshType": "Scheduled",
                        "startTime": "2026-12-18T10:00:00Z",
                        "endTime": "2026-12-18T10:05:00Z",
                        "status": "Failed",
                        "serviceExceptionJson": json.dumps(
                            {
                                "errorCode": "ModelRefresh_ShortMessage_ProcessingError",
                                "errorDescription": (
                                    '{"error":{"code":"DM_GWPipeline_Gateway_InvalidConnectionCredentials",'
                                    '"pbi.error":{"details":[{"code":"DM_ErrorDetailNameCode_UnderlyingErrorMessage",'
                                    '"detail":{"value":"Las credenciales no son válidas."}}]}}}'
                                    " Table: Ventas."
                                ),
                            },
                            ensure_ascii=False,
                        ),
                    },
                    {
                        "requestId": "req-ok",
                        "refreshType": "Scheduled",
                        "startTime": "2026-12-17T10:00:00Z",
                        "endTime": "2026-12-17T10:05:00Z",
                        "status": "Completed",
                    },
                ]
            },
            "/groups/w1/datasets/d1/refreshes/req-fail": {
                "status": "Failed",
                "serviceExceptionJson": '{"error":{"code":"DM_GWPipeline_Gateway_InvalidConnectionCredentials"}}',
            },
            "/groups/w1/datasets/d2/datasources": {
                "value": [{"datasourceType": "Web", "connectionDetails": {"url": "https://example.com"}}]
            },
            "/groups/w2/datasets/d3/refreshSchedule": {
                "enabled": False,
                "days": [],
                "times": [],
                "localTimeZoneId": "UTC",
            },
            "/groups/w2/datasets/d3/datasources": {"value": []},
            "/groups/w2/datasets/d3/refreshes?$top=10": {"value": []},
        }

    def api(self, path, **kwargs):
        self.calls.append(path)
        if path not in self.responses:
            raise FabApiError(f"unexpected path {path}", status_code=404, path=path)
        return self.responses[path]

    def export_item(self, item_path, out_dir, *, fmt="TMDL", timeout=None):
        self.export_calls.append(item_path)
        name = item_path.split("/", 1)[1][: -len(".SemanticModel")]
        model_dir = Path(out_dir) / f"{name}.SemanticModel"
        tables_dir = model_dir / "definition" / "tables"
        tables_dir.mkdir(parents=True, exist_ok=True)
        (tables_dir / "Ventas.tmdl").write_text(
            "table Ventas\n\tcolumn Lote\n\t\tsourceColumn: Lote\n"
            "\tpartition Ventas = m\n\t\tmode: import\n\t\tsource =\n"
            "\t\t\tlet Origen = Sql.Database(\"172.18.121.125\", \"historico_magallanes\") in Origen\n",
            encoding="utf-8",
        )
        return Path(out_dir)


def test_parse_refresh_error_outer_and_nested():
    code, message = parse_refresh_error(
        '{"errorCode":"Gateway_Offline","errorDescription":"EnterpriseGateway_LongMessage_Gateway_Offline"}'
    )
    assert code == "Gateway_Offline"
    assert message == "EnterpriseGateway_LongMessage_Gateway_Offline"

    nested = json.dumps(
        {
            "errorCode": "ModelRefresh_ShortMessage_ProcessingError",
            "errorDescription": (
                '{"error":{"code":"DM_GWPipeline_Gateway_MashupDataAccessError",'
                '"pbi.error":{"details":[{"code":"DM_ErrorDetailNameCode_UnderlyingErrorMessage",'
                '"detail":{"value":"Credentials expired"}},{"code":"Other","detail":{"value":"x"}}]}}}'
                " Table: X."
            ),
        }
    )
    code, message = parse_refresh_error(nested)
    assert code == "DM_GWPipeline_Gateway_MashupDataAccessError"
    assert message == "Credentials expired Table: X."

    assert parse_refresh_error(None) == (None, None)
    assert parse_refresh_error("plain failure") == (None, "plain failure")


def test_collect_inventory_contract_and_exports(tmp_path):
    client = FakeClient()
    defs_dir = tmp_path / "state" / "definitions"
    inventory = collect_inventory(
        client,
        definitions_dir=defs_dir,
        account="reportes.magallanes@aquachile.com",
        collected_at="2026-12-18T12:00:00.000Z",
    )
    assert set(inventory) == {"collected_at", "account", "datasets"}
    assert inventory["collected_at"] == "2026-12-18T12:00:00.000Z"
    assert inventory["account"] == "reportes.magallanes@aquachile.com"
    datasets = {ds["dataset_id"]: ds for ds in inventory["datasets"]}
    assert list(datasets) == ["d1", "d2", "d3"]
    assert all(set(ds) == DATASET_KEYS for ds in datasets.values())

    d1 = datasets["d1"]
    assert d1["workspace_name"] == "Control Producción Informes "
    assert d1["reports"] == ["Reporte A", "Reporte B"]
    assert d1["schedule"] == {
        "enabled": True,
        "days": ["Monday"],
        "times": ["06:00"],
        "timezone": "UTC",
    }
    assert d1["datasources"][0]["connectionDetails"]["server"] == "srv"
    assert len(d1["refresh_history"]) == 2
    assert all(set(entry) == REFRESH_KEYS for entry in d1["refresh_history"])
    last = d1["last_refresh"]
    assert last["status"] == "Failed"
    assert last["error_code"] == "DM_GWPipeline_Gateway_InvalidConnectionCredentials"
    assert last["error_message"] == "Las credenciales no son válidas. Table: Ventas."
    assert "error_raw" in last and "InvalidConnectionCredentials" in last["error_raw"]
    assert d1["refresh_history"][1]["error_code"] is None
    assert "/groups/w1/datasets/d1/refreshes/req-fail" in client.calls

    assert d1["definition_path"] == str((defs_dir / "Control Producción Informes" / "Modelo Uno").resolve())
    assert Path(d1["definition_path"]).is_dir()
    assert len(d1["sources"]) == 1
    assert d1["sources"][0]["kind"] == "sql"
    assert d1["sources"][0]["sheet_or_table"] is None

    d2 = datasets["d2"]
    assert d2["is_refreshable"] is False
    assert d2["schedule"] == {"enabled": False, "days": [], "times": [], "timezone": None}
    assert d2["refresh_history"] == []
    assert d2["last_refresh"] is None
    assert d2["datasources"][0]["datasourceType"] == "Web"
    # Non-refreshable datasets skip schedule/refresh calls.
    assert "/groups/w1/datasets/d2/refreshSchedule" not in client.calls
    assert "/groups/w1/datasets/d2/refreshes?$top=10" not in client.calls

    d3 = datasets["d3"]
    assert d3["last_refresh"] is None
    assert d3["reports"] == []
    assert d3["sources"][0]["kind"] == "sql"

    summary = summarize_inventory(inventory)
    assert summary["workspaces"] == 2
    assert summary["datasets"] == 3
    assert summary["failed"] == 1
    assert summary["no_history"] == 2
    assert summary["by_kind"] == {"sql": 3}


def test_collect_inventory_skip_definitions(tmp_path):
    client = FakeClient()
    inventory = collect_inventory(
        client,
        skip_definitions=True,
        definitions_dir=tmp_path / "defs",
    )
    assert client.export_calls == []
    for ds in inventory["datasets"]:
        assert ds["sources"] == []
        assert ds["definition_path"] is None


def test_collect_inventory_top_and_workspace_filter(tmp_path):
    client = FakeClient()
    inventory = collect_inventory(
        client,
        workspace="Reportes Analista CP",
        top=2,
        skip_definitions=True,
    )
    assert [ds["dataset_id"] for ds in inventory["datasets"]] == ["d3"]
    assert "/groups/w2/datasets/d3/refreshes?$top=2" in client.calls
    with pytest.raises(ValueError):
        collect_inventory(client, workspace="No Existe", skip_definitions=True)


def test_collect_inventory_optional_endpoint_400_415_graceful(tmp_path):
    client = FakeClient()

    def fake_api(path, **kwargs):
        client.calls.append(path)
        if path.endswith("/refreshSchedule") or "/refreshes?" in path:
            raise FabApiError("Invalid dataset", status_code=415, path=path, code="InvalidRequest")
        return client.responses[path]

    client.api = fake_api
    inventory = collect_inventory(client, skip_definitions=True)
    d1 = next(ds for ds in inventory["datasets"] if ds["dataset_id"] == "d1")
    assert d1["schedule"]["enabled"] is False
    assert d1["refresh_history"] == []
    assert d1["last_refresh"] is None


def test_cli_parser_accepts_contract_and_root_flags():
    parser = build_parser()
    args = parser.parse_args(
        [
            "collect",
            "--workspace",
            "WS",
            "--out",
            "state/custom.json",
            "--top",
            "5",
            "--skip-definitions",
            "--account",
            "reportes.magallanes@aquachile.com",
            "--fab-cmd",
            "fab.cmd",
        ]
    )
    assert args.command == "collect"
    assert args.workspace == "WS"
    assert args.out == "state/custom.json"
    assert args.top == 5
    assert args.skip_definitions is True
    assert args.account == "reportes.magallanes@aquachile.com"
    assert args.fab_cmd == "fab.cmd"


def test_cli_run_collect_writes_inventory(tmp_path):
    client = FakeClient()
    out = tmp_path / "out" / "fabric_inventory.json"
    parser = build_parser()
    args = parser.parse_args(["collect", "--out", str(out), "--top", "10"])
    code = run_collect(args, client=client)
    assert code == 0
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["account"] == "reportes.magallanes@aquachile.com"
    assert len(data["datasets"]) == 3
    assert (out.parent / "definitions").is_dir()
    assert not (out.parent / "fabric_inventory.json.tmp").exists()
