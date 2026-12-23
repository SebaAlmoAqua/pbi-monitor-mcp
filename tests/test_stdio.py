"""Full JSON-RPC stdio smoke test for the PBI Monitor MCP server."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

from mcp.types import LATEST_PROTOCOL_VERSION

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pbi_server_fixture import write_fixture_home  # noqa: E402

REPLY_TIMEOUT = 25

INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": LATEST_PROTOCOL_VERSION,
        "capabilities": {},
        "clientInfo": {"name": "pbi-monitor-reader-tests", "version": "0"},
    },
}
INITIALIZED = {"jsonrpc": "2.0", "method": "notifications/initialized"}
LIST_TOOLS = {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
CATALOG_STATUS = {
    "jsonrpc": "2.0",
    "id": 3,
    "method": "tools/call",
    "params": {"name": "pbi_catalog_status", "arguments": {}},
}
GRAPH_STATUS = {
    "jsonrpc": "2.0",
    "id": 4,
    "method": "tools/call",
    "params": {"name": "pbi_graph_status", "arguments": {}},
}
GRAPH_IMPACT = {
    "jsonrpc": "2.0",
    "id": 5,
    "method": "tools/call",
    "params": {"name": "pbi_graph_impact", "arguments": {"node_id": "proc_packs"}},
}
REFRESH_FAILURES = {
    "jsonrpc": "2.0",
    "id": 6,
    "method": "tools/call",
    "params": {"name": "pbi_refresh_failures", "arguments": {"max_rows": 10}},
}
PLAYBOOK_SEARCH = {
    "jsonrpc": "2.0",
    "id": 7,
    "method": "tools/call",
    "params": {"name": "pbi_playbook_search", "arguments": {}},
}
PROBE_BLOCKED = {
    "jsonrpc": "2.0",
    "id": 8,
    "method": "tools/call",
    "params": {"name": "pbi_probe_dataset", "arguments": {"dataset": "ds-xlsx"}},
}
INVALID_DATASET = {
    "jsonrpc": "2.0",
    "id": 9,
    "method": "tools/call",
    "params": {"name": "pbi_dataset_360", "arguments": {"dataset": "   "}},
}
MEMORY_WRITE_BLOCKED = {
    "jsonrpc": "2.0",
    "id": 10,
    "method": "tools/call",
    "params": {
        "name": "pbi_memory_record",
        "arguments": {
            "case_id": "pbi_20261218_new_case_timeout",
            "status": "pending",
            "component": "dataset",
            "operation": "refresh:refresh_failed",
            "error_code": "timeout",
            "evidence_ref": "fabric_inventory.json:ds-new:req",
        },
    },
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


def _send(process, message):
    process.stdin.write(json.dumps(message) + "\n")
    process.stdin.flush()


def _readline(process, timeout):
    if timeout <= 0:
        raise AssertionError("timed out waiting for server output")
    result = []

    def read():
        try:
            result.append(process.stdout.readline())
        except (OSError, ValueError):
            result.append("")

    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    reader.join(timeout)
    if reader.is_alive():
        raise AssertionError(f"timed out after {timeout:.1f}s waiting for server output")
    return result[0]


def _reply(process, request_id, budget=25, timeout=REPLY_TIMEOUT):
    deadline = time.monotonic() + timeout
    for _ in range(budget):
        line = _readline(process, deadline - time.monotonic())
        if not line:
            raise AssertionError(f"server closed stdout before replying to {request_id}")
        if not line.strip():
            continue
        message = json.loads(line)
        if message.get("id") == request_id:
            return message
    raise AssertionError(f"no reply to {request_id} within {budget} lines")


def _cleanup(process, timeout=2):
    try:
        process.stdin.close()
    except (OSError, ValueError):
        pass
    try:
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=timeout)
    stderr = ""
    try:
        if process.stderr is not None:
            stderr = process.stderr.read()
    except (OSError, ValueError):
        pass
    for stream in (process.stdout, process.stderr):
        try:
            if stream is not None:
                stream.close()
        except (OSError, ValueError):
            pass
    return stderr


def _payload(reply):
    return json.loads(reply["result"]["content"][0]["text"])


def test_stdio_server_lists_and_calls_core_tools(tmp_path):
    fixture = write_fixture_home(tmp_path / "home")
    env = {
        **os.environ,
        "PYTHONIOENCODING": "utf-8",
        "PYTHONPATH": str(ROOT),
        "PBI_MONITOR_HOME": str(fixture["home"]),
    }
    for key in (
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
        env.pop(key, None)
    process = subprocess.Popen(
        [sys.executable, "-B", "-m", "pbi_monitor_reader.server"],
        cwd=ROOT,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        bufsize=1,
    )
    try:
        _send(process, INITIALIZE)
        init = _reply(process, 1)
        assert init["result"]["serverInfo"]["name"] == "pbi-monitor-reader"

        _send(process, INITIALIZED)
        _send(process, LIST_TOOLS)
        tools = _reply(process, 2)["result"]["tools"]
        tool_names = {tool["name"] for tool in tools}
        assert tool_names == {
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
        assert len(tools) == 16
        annotations_by_name = {tool["name"]: tool.get("annotations") for tool in tools}
        assert annotations_by_name == EXPECTED_ANNOTATIONS

        _send(process, CATALOG_STATUS)
        catalog_reply = _reply(process, 3)
        assert catalog_reply["result"].get("isError") is not True
        status = _payload(catalog_reply)
        assert status["status"] == "ok"
        assert status["dataset_count"] == 3
        assert status["account"] == "reportes.magallanes@aquachile.com"

        _send(process, GRAPH_STATUS)
        graph_status = _payload(_reply(process, 4))
        assert graph_status["status"] == "ok"
        assert graph_status["node_count"] > 20
        assert graph_status["warning"]

        _send(process, GRAPH_IMPACT)
        impact = _payload(_reply(process, 5))
        assert impact["status"] == "ok"
        assert "dataset" in impact["impact_summary"]
        assert "workspace" in impact["impact_summary"]

        _send(process, REFRESH_FAILURES)
        failures = _payload(_reply(process, 6))
        assert failures["status"] == "ok"
        assert failures["items"]
        assert failures["items"][0]["severity"] == "high"

        _send(process, PLAYBOOK_SEARCH)
        playbooks = _payload(_reply(process, 7))
        assert playbooks["status"] == "ok"
        assert len(playbooks["items"]) == 4
        assert all(item["status"] == "confirmed" for item in playbooks["items"])

        _send(process, PROBE_BLOCKED)
        probe_reply = _reply(process, 8)
        assert probe_reply["result"]["isError"] is True
        probe_payload = _payload(probe_reply)
        assert probe_payload["status"] == "source_unavailable"
        assert probe_payload["error"] == "live_probes_disabled"

        _send(process, INVALID_DATASET)
        invalid_reply = _reply(process, 9)
        assert invalid_reply["result"]["isError"] is True
        assert _payload(invalid_reply)["error"] == "invalid_dataset"

        _send(process, MEMORY_WRITE_BLOCKED)
        memory_reply = _reply(process, 10)
        assert memory_reply["result"]["isError"] is True
        memory_payload = _payload(memory_reply)
        assert memory_payload["status"] == "source_unavailable"
        assert memory_payload["error"] == "memory_write_disabled"
    finally:
        stderr = _cleanup(process)
        assert process.returncode == 0, stderr
