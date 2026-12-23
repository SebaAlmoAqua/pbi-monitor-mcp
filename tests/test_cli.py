"""Behavioral tests for the standalone ``pbi-monitor`` argparse CLI."""

from __future__ import annotations

import asyncio
import csv
import io
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

_ISOLATION_WRAPPER = (
    "import sys\n"
    "from pbi_monitor_reader import cli\n"
    "rc = cli.main(sys.argv[1:])\n"
    "assert 'mcp' not in sys.modules, 'mcp imported'\n"
    "assert 'pbi_monitor_reader.server' not in sys.modules, 'server imported'\n"
    "sys.stderr.write('__ISOLATED__\\n')\n"
    "raise SystemExit(rc)\n"
)


def _env(**overrides: object) -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("PBI_", "PBIMON_"))
    }
    env["PYTHONPATH"] = str(ROOT)
    env["PYTHONIOENCODING"] = "utf-8"
    env.update({key: str(value) for key, value in overrides.items()})
    return env


def _run_cli(
    args: list[str],
    *,
    env: dict[str, str] | None = None,
    input_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", "-m", "pbi_monitor_reader.cli", *args],
        cwd=ROOT,
        env=env or _env(),
        input=input_text if input_text is not None else "",
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def _run_isolated(
    args: list[str], *, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", "-c", _ISOLATION_WRAPPER, *args],
        cwd=ROOT,
        env=env or _env(),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def _assert_isolated(proc: subprocess.CompletedProcess[str]) -> None:
    assert "__ISOLATED__" in proc.stderr, proc.stderr
    assert "Traceback" not in proc.stderr, proc.stderr


def test_cli_module_exists_and_imports_cleanly():
    import importlib

    importlib.import_module("pbi_monitor_reader.cli")


def test_version_prints_and_exits_zero():
    from pbi_monitor_reader import __version__

    proc = _run_cli(["--version"])
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == f"pbi-monitor-reader {__version__}"


def test_help_describe_doctor_never_import_mcp_or_server():
    help_proc = _run_isolated(["--help"])
    assert help_proc.returncode == 0
    assert "usage" in help_proc.stdout.lower()
    _assert_isolated(help_proc)

    describe_proc = _run_isolated(["--describe"])
    assert describe_proc.returncode == 0
    describe = json.loads(describe_proc.stdout)
    assert describe["schema"] == "reader.cli/v1"
    assert describe["tool"] == "pbi-monitor"
    assert len(describe["commands"]) == 16
    _assert_isolated(describe_proc)

    doctor_proc = _run_isolated(["--demo", "doctor"])
    assert doctor_proc.returncode == 0
    doctor = json.loads(doctor_proc.stdout)
    assert doctor["schema"] == "reader.doctor/v1"
    assert doctor["mode"] == "demo"
    _assert_isolated(doctor_proc)


def test_describe_outputs_reader_cli_v1_with_16_tools():
    from pbi_monitor_reader import __version__
    from pbi_monitor_reader.tool_meta import TOOL_ANNOTATIONS

    proc = _run_cli(["--describe"])
    assert proc.returncode == 0, proc.stderr
    described = json.loads(proc.stdout)
    assert described["schema"] == "reader.cli/v1"
    assert described["tool"] == "pbi-monitor"
    assert described["version"] == __version__
    assert len(described["commands"]) == 16
    assert {command["name"] for command in described["commands"]} == set(
        TOOL_ANNOTATIONS
    )
    for command in described["commands"]:
        name = command["name"]
        assert command["alias"] == (
            name[len("pbi_"):] if name.startswith("pbi_") else name
        )
        assert command["annotations"] == TOOL_ANNOTATIONS[name]
        assert "readOnlyHint" in command["annotations"]


def test_describe_annotations_match_server_tools():
    from pbi_monitor_reader.server import build_server

    proc = _run_cli(["--describe"])
    assert proc.returncode == 0, proc.stderr
    described = json.loads(proc.stdout)

    tools = asyncio.run(build_server().list_tools())
    assert len(tools) == 16
    expected = {
        tool.name: (
            tool.annotations.model_dump(by_alias=True, exclude_none=True)
            if tool.annotations is not None
            else {}
        )
        for tool in tools
    }
    actual = {
        command["name"]: command["annotations"]
        for command in described["commands"]
    }
    assert actual == expected


def test_doctor_demo_and_unconfigured(tmp_path):
    demo = _run_cli(["--demo", "doctor"])
    assert demo.returncode == 0, demo.stderr
    payload = json.loads(demo.stdout)
    assert payload["schema"] == "reader.doctor/v1"
    assert payload["tool"] == "pbi-monitor"
    assert payload["mode"] == "demo"
    assert payload["ok"] is True
    assert payload["python"]
    assert payload["platform"]
    assert payload["gates"] == {
        "PBI_LIVE_PROBES": False,
        "PBI_WRITE_PROBE": False,
        "PBI_MEMORY_WRITE": False,
    }
    assert set(payload["stores"]) == {"inventory", "graph", "memory", "playbook"}
    for store in ("inventory", "graph", "memory", "playbook"):
        assert set(payload["stores"][store]) >= {"configured", "present", "readable"}
    assert "writable" in payload["stores"]["memory"]
    assert "writable" in payload["stores"]["playbook"]
    assert set(payload["dependencies"]) == {"mcp", "pyodbc", "openpyxl", "fab"}
    assert all(
        isinstance(value, bool) for value in payload["dependencies"].values()
    )
    checks = {check["name"]: check["ok"] for check in payload["checks"]}
    assert checks["python_3_11_or_newer"] is True
    assert checks["mode_configured"] is True
    assert checks["mcp_installed"] is payload["dependencies"]["mcp"]

    empty_home = tmp_path / "empty-home"
    empty_home.mkdir()
    unconfigured = _run_cli(
        ["doctor"], env=_env(PBI_MONITOR_HOME=str(empty_home))
    )
    assert unconfigured.returncode == 1, unconfigured.stderr
    plain = json.loads(unconfigured.stdout)
    assert plain["schema"] == "reader.doctor/v1"
    assert plain["mode"] == "unconfigured"
    assert plain["ok"] is False
    assert plain["stores"]["inventory"]["present"] is False


def test_doctor_cached_and_live_modes(tmp_path):
    home = tmp_path / "home"
    state = home / "state"
    state.mkdir(parents=True)
    (state / "fabric_inventory.json").write_text(
        '{"datasets": []}', encoding="utf-8"
    )

    cached = _run_cli(["doctor"], env=_env(PBI_MONITOR_HOME=str(home)))
    assert cached.returncode == 0, cached.stderr
    cached_payload = json.loads(cached.stdout)
    assert cached_payload["mode"] == "cached"
    assert cached_payload["ok"] is True
    assert cached_payload["stores"]["inventory"]["present"] is True

    live = _run_cli(
        ["doctor"],
        env=_env(PBI_MONITOR_HOME=str(home), PBI_LIVE_PROBES="1"),
    )
    assert live.returncode == 0, live.stderr
    live_payload = json.loads(live.stdout)
    assert live_payload["mode"] == "live"
    assert live_payload["ok"] is True
    assert live_payload["gates"]["PBI_LIVE_PROBES"] is True


def test_call_demo_full_name_compact_json():
    compact = _run_cli(["--demo", "--compact", "call", "pbi_catalog_status"])
    assert compact.returncode == 0, compact.stderr
    compact_text = compact.stdout.rstrip("\n")
    assert "\n" not in compact_text
    payload = json.loads(compact_text)
    assert payload["status"] == "ok"
    assert payload["dataset_count"] == 3

    pretty = _run_cli(
        ["--format", "json", "--demo", "call", "pbi_catalog_status"]
    )
    assert pretty.returncode == 0, pretty.stderr
    pretty_payload = json.loads(pretty.stdout)
    # Each --demo run rebuilds its synthetic home at the current time.
    payload.pop("inventory_collected_at", None)
    pretty_payload.pop("inventory_collected_at", None)
    assert pretty_payload == payload


def test_call_demo_alias_and_formats():
    json_proc = _run_cli(["--demo", "call", "refresh_failures"])
    assert json_proc.returncode == 0, json_proc.stderr
    payload = json.loads(json_proc.stdout)
    assert payload["status"] == "ok"
    assert payload["count"] >= 2
    item_count = len(payload["items"])
    assert item_count >= 2
    names = [item["dataset_name"] for item in payload["items"]]
    assert "Inventory Stock" in names

    jsonl_proc = _run_cli(
        ["--format", "jsonl", "--demo", "call", "refresh_failures"]
    )
    assert jsonl_proc.returncode == 0, jsonl_proc.stderr
    lines = [line for line in jsonl_proc.stdout.splitlines() if line.strip()]
    assert len(lines) == item_count
    rows = [json.loads(line) for line in lines]
    assert [row["dataset_name"] for row in rows] == names

    csv_proc = _run_cli(["--format", "csv", "--demo", "call", "refresh_failures"])
    assert csv_proc.returncode == 0, csv_proc.stderr
    reader = csv.DictReader(io.StringIO(csv_proc.stdout))
    csv_rows = list(reader)
    assert reader.fieldnames is not None
    for field in ("dataset_id", "dataset_name", "cause_code"):
        assert field in reader.fieldnames
    assert [row["dataset_name"] for row in csv_rows] == names

    table_proc = _run_cli(
        ["--format", "table", "--demo", "call", "refresh_failures"]
    )
    assert table_proc.returncode == 0, table_proc.stderr
    table_lines = table_proc.stdout.splitlines()
    assert len(table_lines) == item_count + 2
    assert "dataset_name" in table_lines[0]
    for name in names:
        assert name in table_proc.stdout


def test_call_demo_arg_selector_and_arguments_forms(tmp_path):
    dossier = _run_cli(
        [
            "--demo",
            "call",
            "dataset_360",
            "--arg",
            "dataset=Inventory Stock",
        ]
    )
    assert dossier.returncode == 0, dossier.stderr
    dossier_payload = json.loads(dossier.stdout)
    assert dossier_payload["status"] == "ok"
    assert dossier_payload["dataset_name"] == "Inventory Stock"

    selector_only = _run_cli(
        ["--demo", "call", "dataset_360", "--arg", "selector=Inventory Stock"]
    )
    assert selector_only.returncode == 0, selector_only.stderr
    assert json.loads(selector_only.stdout)["dataset_name"] == "Inventory Stock"

    impact = _run_cli(
        [
            "--demo",
            "call",
            "graph_impact",
            "--arguments",
            '{"node_id": "demo-sql.internal"}',
        ]
    )
    assert impact.returncode == 0, impact.stderr
    impact_payload = json.loads(impact.stdout)
    assert impact_payload["status"] == "ok"
    assert impact_payload["node_id"] == "sql_host:demo-sql.internal"
    assert impact_payload["nodes"]

    args_file = tmp_path / "args.json"
    args_file.write_text('{"node_id": "demo-sql.internal"}', encoding="utf-8")
    file_proc = _run_cli(
        ["--demo", "call", "graph_impact", "--arguments-file", str(args_file)]
    )
    assert file_proc.returncode == 0, file_proc.stderr
    assert json.loads(file_proc.stdout)["node_id"] == "sql_host:demo-sql.internal"


def test_call_policy_and_usage_exit_codes():
    monitor = _run_cli(["--demo", "call", "pbi_run_monitor"])
    assert monitor.returncode == 3, monitor.stderr
    assert json.loads(monitor.stdout)["error"] == "demo_read_only"

    record = _run_cli(
        [
            "--demo",
            "call",
            "pbi_memory_record",
            "--arguments",
            json.dumps(
                {
                    "case_id": "demo_cli_blocked_write",
                    "status": "pending",
                    "component": "dataset",
                    "operation": "refresh:refresh_failed",
                    "error_code": "",
                    "evidence_ref": "demo:evidence:1",
                }
            ),
        ]
    )
    assert record.returncode == 3, record.stderr
    assert json.loads(record.stdout)["error"] == "memory_write_disabled"

    unknown_tool = _run_cli(["--demo", "call", "not_a_tool"])
    assert unknown_tool.returncode == 2, unknown_tool.stderr
    assert json.loads(unknown_tool.stdout)["error"] == "invalid_tool"

    invalid_arg = _run_cli(
        ["--demo", "call", "refresh_failures", "--arg", "no-equals-sign"]
    )
    assert invalid_arg.returncode == 2, invalid_arg.stderr
    assert json.loads(invalid_arg.stdout)["error"] == "invalid_arguments"

    bad_json = _run_cli(
        ["--demo", "call", "refresh_failures", "--arguments", "{not-json"]
    )
    assert bad_json.returncode == 2, bad_json.stderr
    assert json.loads(bad_json.stdout)["error"] == "invalid_arguments"


def test_operator_passthrough_status(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    env = _env(PBIMON_ROOT=str(home))

    proc = _run_cli(["status"], env=env)
    assert proc.returncode == 0, proc.stderr
    assert "PBI Monitor status" in proc.stdout

    prefixed = _run_cli(["--format", "json", "status"], env=env)
    assert prefixed.returncode == 0, prefixed.stderr
    assert "PBI Monitor status" in prefixed.stdout


def test_kg_build_subcommand_delegates_remainder(tmp_path):
    inventory = tmp_path / "fabric_inventory.json"
    inventory.write_text(
        json.dumps({"collected_at": "2026-12-23T00:00:00Z", "datasets": []}),
        encoding="utf-8",
    )
    out_dir = tmp_path / "kg-out"
    proc = _run_cli(
        ["kg-build", "--inventory", str(inventory), "--out-dir", str(out_dir)],
        env=_env(PBI_MONITOR_HOME=str(tmp_path / "home")),
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["status"] == "ok"
    assert (out_dir / "current.json").exists()


def test_format_payload_pure_renderers():
    from pbi_monitor_reader.cli import format_payload

    payload = {
        "items": [{"a": 1, "b": "x"}],
        "records": [{"ignored": True}],
    }
    assert format_payload(payload, "jsonl") == '{"a":1,"b":"x"}'
    assert format_payload({"status": "ok"}, "jsonl") == '{"status":"ok"}'
    assert format_payload(payload, "json") == json.dumps(
        payload, indent=2, ensure_ascii=False
    )
    assert format_payload(payload, "json", compact=True) == json.dumps(
        payload, ensure_ascii=False, separators=(",", ":")
    )


def test_pbip_analyze_and_diff_subcommands(tmp_path):
    local = tmp_path / "local"
    tables_dir = local / "Ventas.SemanticModel" / "definition" / "tables"
    tables_dir.mkdir(parents=True)
    (tables_dir / "Sales.tmdl").write_text(
        "table Sales\n"
        "\tcolumn Amount\n\t\tdataType: double\n\t\tsourceColumn: Amount\n"
        "\tmeasure 'Total' = SUM(Sales[Amount])\n"
        "\tpartition Sales = m\n\t\tmode: import\n\t\tsource =\n"
        '\t\t\tlet Origen = Sql.Database("srv", "db") in Origen\n',
        encoding="utf-8",
    )
    page_dir = local / "Ventas.Report" / "definition" / "pages" / "page1"
    page_dir.mkdir(parents=True)
    (page_dir / "page.json").write_text(
        json.dumps({"name": "page1", "displayName": "Resumen"}), encoding="utf-8"
    )

    proc = _run_cli(["--format", "json", "pbip", "analyze", str(local)])
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["schema"] == "pbi.pbip-analysis/v1"
    assert payload["semantic_models"][0]["name"] == "Ventas"
    assert payload["reports"][0]["name"] == "Ventas"

    remote = tmp_path / "remote" / "ds1"
    remote_tables = remote / "definition" / "tables"
    remote_tables.mkdir(parents=True)
    (remote_tables / "Sales.tmdl").write_text(
        "table Sales\n"
        "\tcolumn Amount\n\t\tdataType: double\n\t\tsourceColumn: Amount\n"
        "\tcolumn Extra\n\t\tdataType: string\n\t\tsourceColumn: Extra\n"
        "\tpartition Sales = m\n\t\tmode: import\n\t\tsource =\n"
        '\t\t\tlet Origen = Sql.Database("srv", "db") in Origen\n',
        encoding="utf-8",
    )

    proc = _run_cli(["pbip", "diff", str(local), str(tmp_path / "remote")])
    assert proc.returncode == 0, proc.stderr
    diff = json.loads(proc.stdout)
    assert diff["schema"] == "pbi.pbip-diff/v1"
    assert diff["tables"]["Sales"]["added_columns"] == ["Extra"]
    assert diff["tables"]["Sales"]["removed_measures"] == ["Total"]

    missing = _run_cli(["pbip", "diff", str(local)])
    assert missing.returncode == 2


def test_reconfigure_stdio_is_importable_and_idempotent():
    from pbi_monitor_reader.cli import reconfigure_stdio

    reconfigure_stdio()
    reconfigure_stdio()
