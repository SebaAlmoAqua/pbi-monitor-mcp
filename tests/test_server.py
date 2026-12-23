"""Behavioral tests for the PBI Monitor MCP server tools."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pbi_server_fixture import write_fixture_home  # noqa: E402
from pbi_monitor_reader import __version__  # noqa: E402
from pbi_monitor_reader.adapter import PBIMonitorAdapter  # noqa: E402
from pbi_monitor_reader.server import build_server, main  # noqa: E402
from pbi_monitor_reader.tool_meta import TOOL_ANNOTATIONS, tool_annotations  # noqa: E402

EXPECTED_TOOLS = {
    "pbi_catalog_status",
    "pbi_datasets_list",
    "pbi_dataset_360",
    "pbi_refresh_failures",
    "pbi_probe_dataset",
    "pbi_workspace_capabilities",
    "pbi_excel_access",
    "pbi_run_monitor",
    "pbi_graph_status",
    "pbi_graph_search",
    "pbi_graph_neighbors",
    "pbi_graph_impact",
    "pbi_memory_search",
    "pbi_memory_record",
    "pbi_playbook_search",
    "pbi_playbook_record",
}


_LOCAL_READ_ONLY = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}
_LIVE_READ_ONLY = {**_LOCAL_READ_ONLY, "openWorldHint": True}
_LOCAL_APPEND = {
    "readOnlyHint": False,
    "destructiveHint": False,
    "idempotentHint": False,
    "openWorldHint": False,
}
_MONITOR_CYCLE = {**_LOCAL_APPEND, "openWorldHint": True}

EXPECTED_ANNOTATIONS = {
    **{
        name: _LOCAL_READ_ONLY
        for name in (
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
    },
    **{
        name: _LIVE_READ_ONLY
        for name in (
            "pbi_probe_dataset",
            "pbi_workspace_capabilities",
            "pbi_excel_access",
        )
    },
    **{
        name: _LOCAL_APPEND
        for name in ("pbi_memory_record", "pbi_playbook_record")
    },
    "pbi_run_monitor": _MONITOR_CYCLE,
}


def call(server, name: str, arguments: dict | None = None) -> dict:
    result = asyncio.run(server.call_tool(name, arguments or {}))
    return json.loads(result.content[0].text)


def call_raw(server, name: str, arguments: dict | None = None):
    return asyncio.run(server.call_tool(name, arguments or {}))


@pytest.fixture()
def home(tmp_path, monkeypatch):
    fixture = write_fixture_home(tmp_path / "home")
    for key in (
        "PBI_MONITOR_HOME",
        "PBIMON_ROOT",
        "PBI_GRAPH_DB",
        "PBI_MEMORY_DB",
        "PBIMON_DB_PATH",
        "PBIMON_STATE_DIR",
        "PBIMON_INCIDENTS_DIR",
        "PBIMON_FIXES_DIR",
        "PBIMON_INVENTORY_PATH",
        "PBIMON_PROBES_DIR",
        "PBI_MEMORY_WRITE",
        "PBI_LIVE_PROBES",
        "PBI_WRITE_PROBE",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("PBI_MONITOR_HOME", str(fixture["home"]))
    return fixture


@pytest.fixture()
def server(home):
    return build_server()


def test_catalog_status_and_datasets_list(server):
    status = call(server, "pbi_catalog_status")
    assert status["status"] == "ok"
    assert status["account"] == "reportes.magallanes@aquachile.com"
    assert status["dataset_count"] == 3
    assert status["workspace_count"] == 2
    assert status["source_count"] == 3
    assert status["source_counts_by_kind"] == {"sharepoint_excel": 1, "sql": 1, "synapse": 1}
    assert status["probe_file_count"] == 2
    assert status["incident_counts"] == {"pending": 1, "confirmed": 1, "rejected": 0}
    assert status["auth_status"]["live_probes_enabled"] is False
    assert status["auth_status"]["memory_write_enabled"] is False

    all_list = call(server, "pbi_datasets_list")
    assert all_list["status"] == "ok"
    assert all_list["count"] == 3
    failed = call(server, "pbi_datasets_list", {"status": "failed"})
    assert {item["dataset_id"] for item in failed["items"]} == {"ds-sql", "ds-xlsx"}
    stale = call(server, "pbi_datasets_list", {"status": "stale"})
    assert [item["dataset_id"] for item in stale["items"]] == ["ds-syn"]
    assert call(server, "pbi_datasets_list", {"status": "never_refreshed"})["count"] == 0
    assert call(server, "pbi_datasets_list", {"status": "ok"})["count"] == 0
    synapse = call(server, "pbi_datasets_list", {"source_kind": "synapse"})
    assert [item["dataset_id"] for item in synapse["items"]] == ["ds-syn"]
    workspace = call(
        server, "pbi_datasets_list", {"workspace": "Control Producción Informes"}
    )
    assert [item["dataset_id"] for item in workspace["items"]] == ["ds-xlsx"]
    assert "error" in call(server, "pbi_datasets_list", {"status": "broken"})


def test_dataset_360_dossier(server):
    dossier = call(server, "pbi_dataset_360", {"dataset": "CONTRASTACION"})
    assert dossier["status"] == "ok"
    assert dossier["dataset_id"] == "ds-xlsx"
    assert dossier["workspace"]["name"] == "Control Producción Informes"
    assert dossier["reports"] == ["CONTRASTACION"]
    assert dossier["schedule"]["enabled"] is True
    assert dossier["last_refresh"]["error_code"] == "Expression.Error"
    assert "wasn't found" in dossier["last_refresh"]["error_message"]
    assert dossier["datasources"][0]["gatewayId"] == "gw-2"
    assert dossier["sources"][0]["kind"] == "sharepoint_excel"
    assert "native_query" not in dossier["sources"][0]
    assert dossier["probes"]["summary"]["counts"]["fail"] == 1
    assert dossier["open_incidents"][0]["case_id"] == "pbi_20261218_contrastacion_source_column_missing"
    assert dossier["staged_fixes"][0]["case_id"] == "pbi_20261218_contrastacion_source_column_missing"
    assert dossier["staged_fixes"][0]["path"].endswith("remediation.md")
    assert dossier["graph_node_hint"] == "dataset:ds-xlsx"

    by_id = call(server, "pbi_dataset_360", {"dataset": "ds-sql"})
    assert by_id["status"] == "ok" and by_id["dataset_name"] == "Consumos PST-Línea Filete"
    missing = call(server, "pbi_dataset_360", {"dataset": "nothing-like-this"})
    assert missing["status"] == "not_found"
    assert "error" in call(server, "pbi_dataset_360", {"dataset": "   "})


def test_refresh_failures_ranking_and_filters(server):
    result = call(server, "pbi_refresh_failures")
    assert result["status"] == "ok"
    cause_codes = {item["cause_code"] for item in result["items"]}
    assert {"gateway_timeout", "source_column_missing", "stale_refresh", "source_column_mismatch"} <= cause_codes
    assert result["items"][0]["severity"] == "high"
    assert result["count"] == len(result["items"])
    assert result["truncated"] is False

    bounded = call(server, "pbi_refresh_failures", {"max_rows": 1})
    assert len(bounded["items"]) == 1
    assert bounded["truncated"] is True
    assert "error" in call(server, "pbi_refresh_failures", {"max_rows": 0})

    workspace = call(
        server, "pbi_refresh_failures", {"workspace": "Control Producción Informes"}
    )
    assert {item["dataset_id"] for item in workspace["items"]} == {"ds-xlsx"}


def test_probe_dataset_gate_and_success(server, monkeypatch):
    blocked = call(server, "pbi_probe_dataset", {"dataset": "ds-xlsx"})
    assert blocked["status"] == "source_unavailable"
    assert blocked["error"] == "live_probes_disabled"
    assert "error" in call(
        server, "pbi_probe_dataset", {"dataset": "ds-xlsx", "kind": "bogus"}
    )

    monkeypatch.setenv("PBI_LIVE_PROBES", "1")

    def fake_probe(dataset, *, kind_filter=None, cache_dir=None, probers=None):
        return {
            "dataset_id": dataset["dataset_id"],
            "dataset_name": dataset["dataset_name"],
            "probed_at": "2026-12-18T15:00:00Z",
            "results": [
                {
                    "dataset_id": dataset["dataset_id"],
                    "model_table": "MAREL1",
                    "kind": "sharepoint_excel",
                    "target": "sheet",
                    "check": "columns",
                    "status": "ok",
                    "error_class": None,
                    "message": "",
                    "evidence": {},
                    "probed_at": "2026-12-18T15:00:00Z",
                    "latency_ms": 5,
                }
            ],
        }

    import pbi_monitor_reader.adapter as adapter_module

    monkeypatch.setattr(adapter_module, "run_probe_dataset", fake_probe)
    fresh_server = build_server(PBIMonitorAdapter(environ={"PBI_LIVE_PROBES": "1"}))
    ok = call(fresh_server, "pbi_probe_dataset", {"dataset": "ds-xlsx"})
    assert ok["status"] == "ok"
    assert ok["summary"]["counts"]["ok"] == 1
    assert Path(ok["output_path"]).exists()


def test_capability_tools_gates_and_validation(server):
    blocked = call(
        server,
        "pbi_excel_access",
        {"url": "https://aquachile.sharepoint.com/sites/X/f.xlsx"},
    )
    assert blocked["status"] == "source_unavailable"
    assert blocked["error"] == "live_probes_disabled"
    assert "error" in call(server, "pbi_excel_access", {"url": "   "})
    assert "error" in call(
        server,
        "pbi_excel_access",
        {"url": "https://example/x.xlsx", "probe_write": "yes"},
    )
    assert "error" in call(
        server, "pbi_workspace_capabilities", {"workspace": 123}
    )


def test_graph_tools_through_server(server):
    status = call(server, "pbi_graph_status")
    assert status["status"] == "ok"
    assert status["node_count"] > 20
    assert status["warning"]

    search = call(server, "pbi_graph_search", {"query": "proc_packs"})
    assert search["status"] == "ok"
    assert search["items"][0]["node_id"] == "sql_object:historico_magallanes.proc_packs"

    neighbors = call(
        server,
        "pbi_graph_neighbors",
        {"node_id": "dataset:ds-sql", "direction": "out", "edge_kind": "has_table"},
    )
    assert neighbors["status"] == "ok"
    assert neighbors["neighbors"][0]["kind"] == "model_table"

    impact = call(server, "pbi_graph_impact", {"node_id": "proc_packs"})
    assert impact["status"] == "ok"
    assert "dataset" in impact["impact_summary"]
    file_impact = call(
        server,
        "pbi_graph_impact",
        {"node_id": "CONTRASTACION BALANZAS DINAMICAS MAGALLANES.xlsx"},
    )
    assert file_impact["status"] == "ok"
    assert "dataset" in file_impact["impact_summary"]
    assert "model_table" in file_impact["impact_summary"]
    assert "report" in file_impact["impact_summary"]
    assert "workspace" in file_impact["impact_summary"]
    assert "error" in call(server, "pbi_graph_search", {"query": "x", "kind": "bogus"})
    assert "error" in call(server, "pbi_graph_impact", {"node_id": "ds-sql", "mode": "nope"})


def test_memory_tools_and_write_gate(server, monkeypatch):
    found = call(server, "pbi_memory_search")
    assert found["status"] == "ok"
    assert found["warning"]
    case_ids = {item["case_id"] for item in found["items"]}
    assert "pbi_20261218_report-ree_stale_refresh" in case_ids
    by_status = call(server, "pbi_memory_search", {"status": "pending"})
    assert [item["case_id"] for item in by_status["items"]] == [
        "pbi_20261218_contrastacion_source_column_missing"
    ]
    by_dataset = call(server, "pbi_memory_search", {"dataset": "Reporte REE"})
    assert by_dataset["items"][0]["resolution_code"] == "refresh_dataset_or_fix_schedule"
    history = call(
        server,
        "pbi_memory_search",
        {"case_id": "pbi_20261218_report-ree_stale_refresh", "include_history": True},
    )
    assert [entry["revision"] for entry in history["history"]] == [1, 2]
    assert "error" in call(server, "pbi_memory_search", {"include_history": True})

    blocked = call(
        server,
        "pbi_memory_record",
        {
            "case_id": "pbi_20261218_new_case_timeout",
            "status": "pending",
            "component": "dataset",
            "operation": "refresh:refresh_failed",
            "error_code": "timeout",
            "evidence_ref": "fabric_inventory.json:ds-new:req",
        },
    )
    assert blocked["status"] == "source_unavailable"
    assert blocked["error"] == "memory_write_disabled"

    monkeypatch.setenv("PBI_MEMORY_WRITE", "1")
    fresh = build_server()
    recorded = call(
        fresh,
        "pbi_memory_record",
        {
            "case_id": "pbi_20261218_new_case_timeout",
            "status": "pending",
            "component": "dataset",
            "operation": "refresh:refresh_failed",
            "error_code": "timeout",
            "evidence_ref": "fabric_inventory.json:ds-new:req",
        },
    )
    assert recorded["status"] == "ok"
    assert recorded["record"]["revision"] == 1

    bad_decision = call(
        fresh,
        "pbi_memory_record",
        {
            "case_id": "pbi_20261218_new_case_timeout",
            "status": "confirmed",
            "component": "dataset",
            "operation": "refresh:refresh_failed",
            "error_code": "timeout",
            "evidence_ref": "fabric_inventory.json:ds-new:req",
            "cause_code": "query_timeout",
            "resolution_code": "optimize_source_query_or_extend_timeout",
            "decided_by": "agent",
        },
    )
    assert bad_decision["error"] == "human_decision_required"

    confirmed = call(
        fresh,
        "pbi_memory_record",
        {
            "case_id": "pbi_20261218_new_case_timeout",
            "status": "confirmed",
            "component": "dataset",
            "operation": "refresh:refresh_failed",
            "error_code": "timeout",
            "evidence_ref": "fabric_inventory.json:ds-new:req",
            "cause_code": "query_timeout",
            "resolution_code": "optimize_source_query_or_extend_timeout",
            "decided_by": "human",
            "fix_applied": "query optimized",
        },
    )
    assert confirmed["status"] == "ok"
    assert confirmed["record"]["revision"] == 2
    assert confirmed["record"]["decided_by"] == "human"


def test_playbook_tools_and_write_gate(server, monkeypatch):
    found = call(server, "pbi_playbook_search")
    assert found["status"] == "ok"
    assert len(found["items"]) == 4
    assert found["warning"]
    by_cause = call(server, "pbi_playbook_search", {"cause_code": "credentials_expired"})
    assert [item["playbook_key"] for item in by_cause["items"]] == ["gateway_credentials"]
    by_source = call(server, "pbi_playbook_search", {"source_kind": "sql_historico_magallanes"})
    assert [item["playbook_key"] for item in by_source["items"]] == ["sql_historico_magallanes"]
    assert "error" in call(server, "pbi_playbook_search", {"cause_code": "Bad Code"})

    payload = {
        "playbook_key": "custom_test_playbook",
        "title": "Custom test playbook",
        "source_kind": "sharepoint_excel",
        "summary": "A custom test summary",
        "body_md": "# Custom\n\nSteps.",
        "evidence_ref": "incident:custom_case",
    }
    blocked = call(server, "pbi_playbook_record", payload)
    assert blocked["status"] == "source_unavailable"
    assert blocked["error"] == "memory_write_disabled"

    monkeypatch.setenv("PBI_MEMORY_WRITE", "1")
    fresh = build_server()
    pending = call(fresh, "pbi_playbook_record", payload)
    assert pending["status"] == "ok"
    assert pending["record"]["revision"] == 1
    assert pending["record"]["decided_by"] == "agent"

    bad = call(
        fresh,
        "pbi_playbook_record",
        {**payload, "status": "confirmed", "decided_by": "agent"},
    )
    assert bad["error"] == "human_decision_required"
    confirmed = call(
        fresh,
        "pbi_playbook_record",
        {
            **payload,
            "status": "confirmed",
            "decided_by": "human",
            "cause_codes": ["source_bad_values"],
        },
    )
    assert confirmed["status"] == "ok"
    assert confirmed["record"]["revision"] == 2
    search = call(fresh, "pbi_playbook_search", {"keyword": "custom test summary"})
    assert search["items"][0]["revision"] == 2


def test_run_monitor_cycle_updates_local_state(server):
    result = call(server, "pbi_run_monitor")
    assert result["status"] == "ok"
    assert result["collect_detail"].startswith("skipped")
    assert result["findings_count"] >= 4
    assert result["incidents"]
    assert result["kg"]["status"] == "ok"
    assert result["kg"]["node_count"] > 20
    assert "error" in call(server, "pbi_run_monitor", {"skip_collect": "yes"})
    listed = call(server, "pbi_datasets_list")
    assert listed["status"] == "ok"


def test_missing_graph_and_memory_paths_are_reported(tmp_path, monkeypatch):
    for key in ("PBI_MONITOR_HOME", "PBIMON_ROOT", "PBI_MEMORY_DB", "PBIMON_DB_PATH"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("PBI_MONITOR_HOME", str(tmp_path / "empty-home"))
    server = build_server()
    assert call(server, "pbi_catalog_status")["status"] == "inventory_missing"
    assert call(server, "pbi_graph_status")["status"] == "source_unavailable"
    memory = call(server, "pbi_memory_search")
    assert memory["status"] == "no_matching_evidence"
    playbooks = call(server, "pbi_playbook_search")
    assert playbooks["status"] == "no_matching_evidence"


def test_tool_annotations_cover_all_tools_with_exact_hints():
    assert set(TOOL_ANNOTATIONS) == EXPECTED_TOOLS
    assert set(EXPECTED_ANNOTATIONS) == EXPECTED_TOOLS
    for name, expected in EXPECTED_ANNOTATIONS.items():
        assert tool_annotations(name) == expected
    # Returned hints are copies; mutating one must not corrupt the registry.
    mutated = tool_annotations("pbi_catalog_status")
    mutated["readOnlyHint"] = False
    assert tool_annotations("pbi_catalog_status")["readOnlyHint"] is True


def test_tool_annotations_reject_unknown_tool():
    with pytest.raises(KeyError):
        tool_annotations("pbi_not_a_tool")


def test_error_results_set_is_error_and_preserve_json_payload(server):
    ok = call_raw(server, "pbi_catalog_status")
    assert not ok.is_error
    assert json.loads(ok.content[0].text)["status"] == "ok"

    invalid = call_raw(server, "pbi_dataset_360", {"dataset": "   "})
    assert invalid.is_error is True
    assert json.loads(invalid.content[0].text)["error"] == "invalid_dataset"

    probe = call_raw(server, "pbi_probe_dataset", {"dataset": "ds-xlsx"})
    assert probe.is_error is True
    probe_payload = json.loads(probe.content[0].text)
    assert probe_payload["status"] == "source_unavailable"
    assert probe_payload["error"] == "live_probes_disabled"

    memory = call_raw(
        server,
        "pbi_memory_record",
        {
            "case_id": "pbi_20261218_new_case_timeout",
            "status": "pending",
            "component": "dataset",
            "operation": "refresh:refresh_failed",
            "error_code": "timeout",
            "evidence_ref": "fabric_inventory.json:ds-new:req",
        },
    )
    assert memory.is_error is True
    memory_payload = json.loads(memory.content[0].text)
    assert memory_payload["status"] == "source_unavailable"
    assert memory_payload["error"] == "memory_write_disabled"


def test_main_version_prints_version_and_exits_zero(capsys):
    with pytest.raises(SystemExit) as excinfo:
        main(["--version"])
    assert excinfo.value.code == 0
    assert capsys.readouterr().out.strip() == f"pbi-monitor-reader {__version__}"


def test_main_check_returns_zero_when_catalog_ok(home, capsys):
    assert main(["--check"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "ok"


def test_main_check_returns_one_when_inventory_missing(tmp_path, monkeypatch, capsys):
    for key in (
        "PBIMON_ROOT",
        "PBI_GRAPH_DB",
        "PBI_MEMORY_DB",
        "PBIMON_DB_PATH",
        "PBIMON_STATE_DIR",
        "PBIMON_INVENTORY_PATH",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("PBI_MONITOR_HOME", str(tmp_path / "empty-home"))
    assert main(["--check"]) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "inventory_missing"
