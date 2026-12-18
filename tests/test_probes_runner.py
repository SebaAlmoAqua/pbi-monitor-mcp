"""Unit tests for the probe runner and CLI using a fixture inventory shape."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from pbi_monitor_reader.probes import runner
from pbi_monitor_reader.probes.__main__ import main


def _fixture_inventory():
    return {
        "datasets": [
            {
                "dataset_id": "11111111-1111-1111-1111-111111111111",
                "dataset_name": "Rendimientos",
                "datasources": [
                    {"kind": "sql", "server": "172.20.121.125", "database": "historico_magallanes"},
                    {"kind": "sharepoint_excel", "url": "https://aquachile.sharepoint.com/sites/X/f.xlsx"},
                ],
                "sources": [
                    {
                        "model_table": "FactRendimientos",
                        "kind": "sql",
                        "server": "172.20.121.125",
                        "database": "historico_magallanes",
                        "native_query": "SELECT id, prday FROM dbo.proc_packs",
                        "url": None,
                        "site_url": None,
                        "file_path": None,
                        "sheet_or_table": None,
                        "columns": ["id", "prday"],
                    },
                    {
                        "model_table": "Limpieza",
                        "kind": "sharepoint_excel",
                        "server": None,
                        "database": None,
                        "native_query": None,
                        "url": "https://aquachile.sharepoint.com/sites/X/f.xlsx",
                        "site_url": None,
                        "file_path": "General/f.xlsx",
                        "sheet_or_table": "LIMPIEZA",
                        "columns": ["Dia", "Valor"],
                    },
                    {
                        "model_table": "WebTable",
                        "kind": "web",
                        "server": None,
                        "database": None,
                        "native_query": None,
                        "url": "https://example.invalid/table",
                        "site_url": None,
                        "file_path": None,
                        "sheet_or_table": None,
                        "columns": [],
                    },
                ],
            },
            {
                "dataset_id": "22222222-2222-2222-2222-222222222222",
                "dataset_name": "Otro",
                "datasources": [],
                "sources": [
                    {
                        "model_table": "T",
                        "kind": "synapse",
                        "server": "synw-prd-datalake-eus2-ondemand.sql.azuresynapse.net",
                        "database": "ondemand",
                        "native_query": "SELECT 1 AS a",
                        "url": None,
                        "site_url": None,
                        "file_path": None,
                        "sheet_or_table": None,
                        "columns": ["a"],
                    }
                ],
            },
        ]
    }


def _fake_prober(kind):
    def prober(source, dataset_id, **kwargs):
        from pbi_monitor_reader.probes import make_result

        return [
            make_result(
                dataset_id=dataset_id,
                model_table=str(source.get("model_table")),
                kind=kind,
                target=str(source.get("server") or source.get("url") or ""),
                check="connectivity",
                status="ok",
                error_class=None,
                message="fake ok",
                evidence={"fake": True},
            )
        ]

    return prober


def test_run_probes_writes_contract_json_and_filters(tmp_path):
    inventory = _fixture_inventory()
    out_dir = tmp_path / "probes"
    written = runner.run_probes(
        inventory,
        out_dir=out_dir,
        probers={
            "sql": _fake_prober("sql"),
            "synapse": _fake_prober("synapse"),
            "sharepoint_excel": _fake_prober("sharepoint_excel"),
        },
    )
    assert len(written) == 2
    path = out_dir / "11111111-1111-1111-1111-111111111111.json"
    assert path.is_file()
    data = json.loads(path.read_text(encoding="utf-8"))
    assert set(data) == {"dataset_id", "dataset_name", "probed_at", "results"}
    checks = [(r["model_table"], r["kind"], r["check"], r["status"]) for r in data["results"]]
    assert ("FactRendimientos", "sql", "connectivity", "ok") in checks
    assert ("Limpieza", "sharepoint_excel", "connectivity", "ok") in checks
    skipped = [r for r in data["results"] if r["check"] == "source_kind"]
    assert len(skipped) == 1 and skipped[0]["status"] == "skipped" and skipped[0]["error_class"] is None
    for result in data["results"]:
        assert set(result) == {
            "dataset_id", "model_table", "kind", "target", "check", "status",
            "error_class", "message", "evidence", "probed_at", "latency_ms",
        }


def test_run_probes_dataset_and_kind_filters(tmp_path):
    inventory = _fixture_inventory()
    out_dir = tmp_path / "probes"
    written = runner.run_probes(
        inventory,
        out_dir=out_dir,
        dataset_filter="rendimientos",
        kind_filter="sql",
        probers={"sql": _fake_prober("sql")},
    )
    assert len(written) == 1
    data = json.loads((out_dir / written[0]["path"].rsplit("\\", 1)[-1].rsplit("/", 1)[-1]).read_text(encoding="utf-8"))
    assert {r["kind"] for r in data["results"]} == {"sql"}
    assert len(data["results"]) == 1

    written_none = runner.run_probes(inventory, out_dir=out_dir, dataset_filter="does-not-exist")
    assert written_none == []


def test_instance_equivalence_added_when_multiple_sql_servers(tmp_path):
    inventory = _fixture_inventory()
    dataset = inventory["datasets"][0]
    dataset["sources"] = [
        {
            "model_table": "A",
            "kind": "sql",
            "server": "172.20.121.125",
            "database": "historico_magallanes",
            "native_query": "SELECT 1",
            "columns": [],
        }
    ]

    def fake_prober(source, dataset_id, *, context=None, **kwargs):
        from pbi_monitor_reader.probes import make_result

        context.setdefault("sql_identities", {})["172.20.121.125"] = {
            "reachable": True,
            "server_name": "S056PMC004V72",
            "db_create_date": "2022-12-11T09:32:22",
            "machine_name": "M",
            "instance_key": "S056PMC004V72|2022-12-11T09:32:22",
        }
        context.setdefault("sql_identities", {})["172.18.121.125"] = {
            "reachable": True,
            "server_name": "S056PMC004V72",
            "db_create_date": "2022-12-11T09:32:22",
            "machine_name": "M",
            "instance_key": "S056PMC004V72|2022-12-11T09:32:22",
        }
        return [
            make_result(
                dataset_id=dataset_id,
                model_table="A",
                kind="sql",
                target="s",
                check="connectivity",
                status="ok",
            )
        ]

    written = runner.run_probes(inventory, out_dir=tmp_path / "p", dataset_filter=dataset["dataset_id"], probers={"sql": fake_prober})
    data = json.loads(Path(written[0]["path"]).read_text(encoding="utf-8"))
    eq = [r for r in data["results"] if r["check"] == "instance_equivalence"]
    assert len(eq) == 1 and eq[0]["status"] == "ok"


def test_cli_main_writes_file_and_summary(tmp_path, capsys):
    inventory_path = tmp_path / "fabric_inventory.json"
    inventory = _fixture_inventory()
    # Keep only one SQL source so no live network is touched by this CLI test.
    inventory["datasets"] = [
        {
            "dataset_id": "ds-cli",
            "dataset_name": "CLI Dataset",
            "datasources": [],
            "sources": [
                {
                    "model_table": "T",
                    "kind": "web",
                    "server": None,
                    "database": None,
                    "native_query": None,
                    "url": "https://example.invalid",
                    "site_url": None,
                    "file_path": None,
                    "sheet_or_table": None,
                    "columns": [],
                }
            ],
        }
    ]
    inventory_path.write_text(json.dumps(inventory), encoding="utf-8")
    out_dir = tmp_path / "probes"
    code = main(["--inventory", str(inventory_path), "--out-dir", str(out_dir)])
    assert code == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["datasets_probed"] == 1
    data = json.loads((out_dir / "ds-cli.json").read_text(encoding="utf-8"))
    assert data["results"][0]["status"] == "skipped"


def test_cli_missing_inventory_returns_2(tmp_path, capsys):
    code = main(["--inventory", str(tmp_path / "missing.json"), "--out-dir", str(tmp_path / "probes")])
    assert code == 2
    payload = json.loads(capsys.readouterr().out)
    assert "not found" in payload["error"].lower()


def test_entrypoint_help_runs(capsys):
    import pytest

    with pytest.raises(SystemExit) as exc_info:
        main(["--help"])
    assert exc_info.value.code == 0
    output = capsys.readouterr().out
    assert "--inventory" in output and "--kind" in output
