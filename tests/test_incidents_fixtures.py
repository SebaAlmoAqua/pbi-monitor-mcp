"""Shared fixture builder for pbimon incident tests (also usable by dry-run verification)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

NOW = "2026-12-18T12:00:00Z"
ACCOUNT = "reportes.magallanes@aquachile.com"


def _dataset(
    *,
    workspace_id: str,
    workspace_name: str,
    dataset_id: str,
    dataset_name: str,
    schedule_enabled: bool = True,
    last_refresh: dict[str, Any] | None = None,
    definition_path: str | None = None,
    sources: list[dict[str, Any]] | None = None,
    refresh_history: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "workspace_id": workspace_id,
        "workspace_name": workspace_name,
        "dataset_id": dataset_id,
        "dataset_name": dataset_name,
        "configured_by": ACCOUNT,
        "is_refreshable": True,
        "reports": [dataset_name],
        "schedule": {
            "enabled": schedule_enabled,
            "days": ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"],
            "times": ["06:00"],
            "timezone": "America/Santiago",
        },
        "datasources": ["sql", "sharepoint"],
        "sources": sources or [],
        "last_refresh": last_refresh,
        "refresh_history": refresh_history or [],
        "definition_path": definition_path,
    }


def _completed(end: str, request_id: str = "req-ok") -> dict[str, Any]:
    return {
        "status": "Completed",
        "start": "2026-12-18T06:00:00Z",
        "end": end,
        "refresh_type": "Scheduled",
        "request_id": request_id,
        "error_code": None,
        "error_message": None,
        "error_raw": None,
    }


def _failed(code: str, message: str, request_id: str) -> dict[str, Any]:
    return {
        "status": "Failed",
        "start": "2026-12-18T09:00:00Z",
        "end": "2026-12-18T09:01:00Z",
        "refresh_type": "Scheduled",
        "request_id": request_id,
        "error_code": code,
        "error_message": message,
        "error_raw": f"{code}: {message}",
    }


def write_fixtures(base_dir: Path) -> dict[str, Any]:
    """Write realistic inventory, probes, and model definitions under base_dir."""
    base = Path(base_dir)
    base.mkdir(parents=True, exist_ok=True)

    defs = base / "definitions"
    pa_ol_dir = defs / "panol_turnos" / "tables"
    pa_ol_dir.mkdir(parents=True, exist_ok=True)
    (pa_ol_dir / "Turnos.tmdl").write_text(
        "table Turnos\n"
        "\tcolumn Turno\n"
        "\t\tdataType: string\n"
        "\tpartition Turnos = m\n"
        "\t\tmode: import\n"
        "\t\tsource =\n"
        "\t\t\tlet\n"
        '\t\t\t\tSource = Excel.Workbook(File.Contents("https://aquachile.sharepoint.com/sites/planta/Turnos.xlsx")),\n'
        '\t\t\t\tTipos = Table.TransformColumnTypes(Source, {{"Turno", type any}, {"Fecha", type any}})\n'
        "\t\t\tin\n"
        "\t\t\t\tTipos\n",
        encoding="utf-8",
    )

    rend_dir = defs / "rendimientos" / "tables"
    rend_dir.mkdir(parents=True, exist_ok=True)
    (rend_dir / "Rendimientos.tmdl").write_text(
        "table Rendimientos\n"
        "\tcolumn Kilos\n"
        "\t\tdataType: double\n"
        "\tpartition Rendimientos = m\n"
        "\t\tmode: import\n"
        "\t\tsource =\n"
        "\t\t\tlet\n"
        '\t\t\t\tSource = Sql.Database("historico.magallanes.local", "historico_magallanes"),\n'
        '\t\t\t\tTipos = Table.TransformColumnTypes(Source, {{"Kilos", type any}, {"Lote", type text}})\n'
        "\t\t\tin\n"
        "\t\t\t\tTipos\n",
        encoding="utf-8",
    )

    datasets = [
        _dataset(
            workspace_id="ws-ops",
            workspace_name="Operaciones Planta",
            dataset_id="ds-ok",
            dataset_name="Control OK",
            last_refresh=_completed("2026-12-18T06:04:00Z", "req-ok"),
            sources=[{"model_table": "Control", "kind": "sql", "server": "historico", "database": "historico_magallanes"}],
        ),
        _dataset(
            workspace_id="ws-ops",
            workspace_name="Operaciones Planta",
            dataset_id="ds-failed-excel",
            dataset_name="Pañol Turnos",
            last_refresh=_failed(
                "Expression.Error",
                "The column 'Turno' of the table wasn't found.",
                "req-excel-1",
            ),
            definition_path=str(defs / "panol_turnos"),
            sources=[
                {
                    "model_table": "Turnos",
                    "kind": "sharepoint_excel",
                    "url": "https://aquachile.sharepoint.com/sites/planta/Turnos.xlsx",
                    "file_path": "Turnos.xlsx",
                    "sheet_or_table": "Turnos",
                    "columns": ["Fecha", "Turno", "Linea"],
                }
            ],
        ),
        _dataset(
            workspace_id="ws-ops",
            workspace_name="Operaciones Planta",
            dataset_id="ds-failed-type",
            dataset_name="Rendimientos",
            last_refresh=_failed(
                "DataFormat.Error",
                "DataFormat.Error: Conversion of 'Kilos' to Number failed.",
                "req-type-1",
            ),
            definition_path=str(defs / "rendimientos"),
            sources=[
                {
                    "model_table": "Rendimientos",
                    "kind": "sql",
                    "server": "historico.magallanes.local",
                    "database": "historico_magallanes",
                    "native_query": "SELECT * FROM dbo.Rendimientos",
                }
            ],
        ),
        _dataset(
            workspace_id="ws-ops",
            workspace_name="Operaciones Planta",
            dataset_id="ds-cred",
            dataset_name="Ingreso MMPP",
            last_refresh=_failed(
                "DM_GWPipeline_Gateway_CredentialsError",
                "The credentials provided for the source are invalid or expired.",
                "req-cred-1",
            ),
            sources=[{"model_table": "Ingreso", "kind": "sql", "server": "historico", "database": "historico_magallanes"}],
        ),
        _dataset(
            workspace_id="ws-ops",
            workspace_name="Operaciones Planta",
            dataset_id="ds-firewall",
            dataset_name="Pañol Programado",
            last_refresh=_failed(
                "Formula.Firewall",
                "Query 'Turnos' references other queries or data sources, so it may not be directly evaluated.",
                "req-fw-1",
            ),
            sources=[
                {"model_table": "Turnos", "kind": "sharepoint_excel", "file_path": "Turnos.xlsx", "sheet_or_table": "Turnos"},
                {"model_table": "Programa", "kind": "sql", "server": "historico", "database": "historico_magallanes"},
            ],
        ),
        _dataset(
            workspace_id="ws-reports",
            workspace_name="Reportes Planta",
            dataset_id="ds-stale-synapse",
            dataset_name="Reporte REE Synapse",
            last_refresh=_completed("2026-12-15T06:00:00Z", "req-ree"),
            sources=[
                {
                    "model_table": "REE",
                    "kind": "synapse_ondemand",
                    "server": "aquachile-ondemand.sql.azuresynapse.net",
                    "database": "ondemand",
                    "native_query": "SELECT * FROM dbo.ree",
                }
            ],
        ),
        _dataset(
            workspace_id="ws-reports",
            workspace_name="Reportes Planta",
            dataset_id="ds-schedule-disabled",
            dataset_name="Materiales Insumos",
            schedule_enabled=False,
            last_refresh=_completed("2026-12-18T07:00:00Z", "req-insumos"),
            sources=[{"model_table": "Insumos", "kind": "sql", "server": "historico", "database": "historico_magallanes"}],
        ),
        _dataset(
            workspace_id="ws-reports",
            workspace_name="Reportes Planta",
            dataset_id="ds-never",
            dataset_name="NUEVO STATUS",
            last_refresh=None,
            refresh_history=[],
            sources=[{"model_table": "Status", "kind": "sql", "server": "historico", "database": "historico_magallanes"}],
        ),
        _dataset(
            workspace_id="ws-ops",
            workspace_name="Operaciones Planta",
            dataset_id="ds-probe-column",
            dataset_name="Degradaciones Filete",
            last_refresh=_completed("2026-12-18T06:10:00Z", "req-deg"),
            sources=[{"model_table": "Degradaciones", "kind": "sql", "server": "historico", "database": "historico_magallanes"}],
        ),
        _dataset(
            workspace_id="ws-ops",
            workspace_name="Operaciones Planta",
            dataset_id="ds-probe-badvalues",
            dataset_name="KIT Empaque",
            last_refresh=_completed("2026-12-18T06:15:00Z", "req-kit"),
            sources=[{"model_table": "Kit", "kind": "sql", "server": "historico", "database": "historico_magallanes"}],
        ),
    ]

    inventory = {
        "collected_at": "2026-12-18T11:59:00Z",
        "account": ACCOUNT,
        "datasets": datasets,
    }
    inv_path = base / "fabric_inventory.json"
    inv_path.write_text(json.dumps(inventory, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    probes_dir = base / "probes"
    probes_dir.mkdir(parents=True, exist_ok=True)
    probes = {
        "ds-probe-column.json": {
            "dataset_id": "ds-probe-column",
            "dataset_name": "Degradaciones Filete",
            "probed_at": "2026-12-18T11:55:00Z",
            "results": [
                {
                    "dataset_id": "ds-probe-column",
                    "model_table": "Degradaciones",
                    "kind": "sql",
                    "target": "dbo.Degradaciones",
                    "check": "schema",
                    "status": "fail",
                    "error_class": "column_mismatch",
                    "message": "Column 'Kilos' missing in source",
                    "evidence": "expected columns: Fecha, Lote, Kilos; missing: Kilos",
                    "probed_at": "2026-12-18T11:55:00Z",
                    "latency_ms": 120,
                }
            ],
        },
        "ds-probe-badvalues.json": {
            "dataset_id": "ds-probe-badvalues",
            "dataset_name": "KIT Empaque",
            "probed_at": "2026-12-18T11:56:00Z",
            "results": [
                {
                    "dataset_id": "ds-probe-badvalues",
                    "model_table": "Kit",
                    "kind": "sql",
                    "target": "dbo.Kit",
                    "check": "values",
                    "status": "fail",
                    "error_class": "bad_values",
                    "message": "Invalid negative quantities detected",
                    "evidence": "rows with cantidad < 0: 3",
                    "probed_at": "2026-12-18T11:56:00Z",
                    "latency_ms": 95,
                }
            ],
        },
        "ds-ok.json": {
            "dataset_id": "ds-ok",
            "dataset_name": "Control OK",
            "probed_at": "2026-12-18T11:57:00Z",
            "results": [
                {
                    "dataset_id": "ds-ok",
                    "model_table": "Control",
                    "kind": "sql",
                    "target": "dbo.Control",
                    "check": "schema",
                    "status": "ok",
                    "error_class": None,
                    "message": "schema matches",
                    "evidence": "3 columns verified",
                    "probed_at": "2026-12-18T11:57:00Z",
                    "latency_ms": 80,
                }
            ],
        },
    }
    for filename, payload in probes.items():
        (probes_dir / filename).write_text(
            json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )

    return {
        "inventory_path": inv_path,
        "probes_dir": probes_dir,
        "definitions_dir": defs,
        "inventory": inventory,
    }
