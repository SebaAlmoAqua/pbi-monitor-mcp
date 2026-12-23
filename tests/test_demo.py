"""TDD tests for the deterministic ``--demo`` synthetic mode.

The demo workspace must be fully offline: zero credentials, zero production
data, zero subprocess or network calls, and every write-capable tool blocked
read-only.
"""

from __future__ import annotations

import asyncio
import json
import socket
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pbi_monitor_reader.demo import (  # noqa: E402
    DEMO_ACCOUNT,
    DemoPBIMonitorAdapter,
    build_demo_adapter,
    build_demo_home,
)
from pbi_monitor_reader.server import build_server  # noqa: E402

_ENV_KEYS = (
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
)


def _block_external(monkeypatch) -> None:
    """Fail the test if any demo code path shells out or opens a socket."""

    def _boom(*args, **kwargs):
        raise AssertionError("demo mode must not spawn subprocesses or use the network")

    monkeypatch.setattr(subprocess, "run", _boom)
    monkeypatch.setattr(subprocess, "Popen", _boom)
    monkeypatch.setattr(socket, "create_connection", _boom)
    monkeypatch.setattr(socket, "getaddrinfo", _boom)


@pytest.fixture()
def clean_env(monkeypatch):
    for key in _ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


def call(server, name: str, arguments: dict | None = None) -> dict:
    result = asyncio.run(server.call_tool(name, arguments or {}))
    return json.loads(result.content[0].text)


def test_build_demo_home_creates_synthetic_workspace(tmp_path, clean_env):
    home, environ = build_demo_home(tmp_path / "home")
    assert (home / "state" / "fabric_inventory.json").exists()
    assert (home / "graph" / "current.json").exists()
    assert (home / "memory" / "pbi_memory.db").exists()
    assert environ["PBI_MONITOR_HOME"] == str(home)
    assert environ["PBI_MEMORY_WRITE"] == "0"
    assert environ["PBI_LIVE_PROBES"] == "0"
    assert environ["PBI_WRITE_PROBE"] == "0"


def test_build_demo_adapter_catalog_and_failures(tmp_path, clean_env, monkeypatch):
    _block_external(monkeypatch)
    adapter = build_demo_adapter(tmp_path / "home")
    assert isinstance(adapter, DemoPBIMonitorAdapter)
    catalog = adapter.catalog_status()
    assert catalog["status"] == "ok"
    assert catalog["dataset_count"] == 3
    assert catalog["workspace_count"] == 2
    assert catalog["account"] == DEMO_ACCOUNT
    auth = catalog["auth_status"]
    assert auth["live_probes_enabled"] is False
    assert auth["memory_write_enabled"] is False
    failures = adapter.refresh_failures()
    assert failures["status"] == "ok"
    assert failures["count"] >= 2
    names = {item["dataset_name"] for item in failures["items"]}
    assert "Inventory Stock" in names
    assert "Quality Control" in names
    dossier = adapter.dataset_360("Inventory Stock")
    assert dossier["status"] == "ok"
    assert dossier["health_status"] == "failed"
    assert dossier["probes"]["results"]


def test_demo_workspace_capabilities_deterministic(tmp_path, clean_env, monkeypatch):
    _block_external(monkeypatch)
    adapter = build_demo_adapter(tmp_path / "home")
    all_caps = adapter.workspace_capabilities()
    assert all_caps["status"] == "ok"
    assert all_caps["count"] == 2
    assert all_caps["account"] == DEMO_ACCOUNT
    filtered = adapter.workspace_capabilities(workspace="Shared")
    assert filtered["count"] == 1
    assert filtered["workspaces"][0]["workspace_name"] == "Demo Shared Pro"
    assert filtered["workspaces"][0]["recommended_write_path"] == "desktop_publish"
    dedicated = adapter.workspace_capabilities(workspace="production")
    assert dedicated["count"] == 1
    assert dedicated["workspaces"][0]["role"] == "Admin"
    assert dedicated["workspaces"][0]["update_definition_supported"] is True


def test_build_server_demo_end_to_end(tmp_path, clean_env, monkeypatch):
    _block_external(monkeypatch)
    server = build_server(adapter=build_demo_adapter(tmp_path / "home"))

    catalog = call(server, "pbi_catalog_status")
    assert catalog["status"] == "ok"
    assert catalog["dataset_count"] == 3

    listing = call(server, "pbi_datasets_list", {"status": "failed"})
    assert listing["count"] == 1
    assert listing["items"][0]["dataset_name"] == "Inventory Stock"

    dossier = call(server, "pbi_dataset_360", {"dataset": "Quality Control"})
    assert dossier["status"] == "ok"
    assert dossier["health_status"] == "stale"

    failures = call(server, "pbi_refresh_failures")
    assert failures["count"] >= 2

    caps = call(server, "pbi_workspace_capabilities")
    assert caps["count"] == 2
    caps_filtered = call(server, "pbi_workspace_capabilities", {"workspace": "Shared"})
    assert caps_filtered["count"] == 1

    excel = call(
        server,
        "pbi_excel_access",
        {
            "url": "https://demo.sharepoint.invalid/sites/ops/"
            "Shared%20Documents/stock.xlsx"
        },
    )
    assert excel["read_access"] is True
    assert excel["demo_mode"] is True

    probe = call(server, "pbi_probe_dataset", {"dataset": "Inventory Stock"})
    assert probe["demo"] is True
    assert probe["results"]

    monitor = call(server, "pbi_run_monitor")
    assert monitor["status"] == "source_unavailable"
    assert monitor["error"] == "demo_read_only"

    graph_status = call(server, "pbi_graph_status")
    assert graph_status["status"] == "ok"
    assert graph_status["node_count"] > 0

    search = call(server, "pbi_graph_search", {"query": "fact_sales"})
    assert search["status"] == "ok"
    assert any("fact_sales" in item["node_id"] for item in search["items"])

    neighbors = call(
        server,
        "pbi_graph_neighbors",
        {"node_id": "sql_object:demo_db.fact_sales", "direction": "in"},
    )
    assert neighbors["status"] == "ok"
    assert neighbors["count"] > 0

    impact = call(
        server,
        "pbi_graph_impact",
        {"node_id": "sql_object:demo_db.fact_sales", "mode": "reverse"},
    )
    assert impact["status"] == "ok"
    assert any(
        node["kind"] == "dataset" for node in impact["nodes"]
    )

    memory = call(server, "pbi_memory_search", {"query": "Inventory Stock"})
    assert memory["status"] == "ok"
    assert memory["items"]

    playbook = call(server, "pbi_playbook_search", {"keyword": "sharepoint"})
    assert playbook["status"] == "ok"
    assert playbook["items"]

    memory_write = call(
        server,
        "pbi_memory_record",
        {
            "case_id": "demo_blocked_write",
            "status": "pending",
            "component": "dataset",
            "operation": "refresh:refresh_failed",
            "error_code": "",
            "evidence_ref": "demo:evidence:1",
        },
    )
    assert memory_write["status"] == "source_unavailable"
    assert memory_write["error"] == "memory_write_disabled"

    playbook_write = call(
        server,
        "pbi_playbook_record",
        {
            "playbook_key": "demo_blocked_playbook",
            "title": "Blocked demo write",
            "source_kind": "sharepoint_excel",
            "summary": "Blocked summary",
            "body_md": "Blocked body",
            "evidence_ref": "demo:playbook:1",
        },
    )
    assert playbook_write["status"] == "source_unavailable"
    assert playbook_write["error"] == "memory_write_disabled"


def test_demo_source_has_no_production_strings():
    source = (ROOT / "pbi_monitor_reader" / "demo.py").read_text(encoding="utf-8")
    lowered = source.lower()
    for banned in ("aquachile", "magallanes", "172.18."):
        assert banned not in lowered


def test_server_main_demo_check_succeeds(capsys):
    from pbi_monitor_reader.server import main as server_main

    code = server_main(["--demo", "--check"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "ok"
    assert payload["account"] == DEMO_ACCOUNT
    assert payload["dataset_count"] == 3
