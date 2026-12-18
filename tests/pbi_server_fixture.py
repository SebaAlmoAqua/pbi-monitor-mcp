"""Shared synthetic inventory/probes/memory fixtures for PBI server tests."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

ACCOUNT = "reportes.magallanes@aquachile.com"

SAMPLE_INVENTORY: dict[str, Any] = {
    "collected_at": "2026-12-18T13:26:55.829Z",
    "account": ACCOUNT,
    "datasets": [
        {
            "workspace_id": "ws-aq",
            "workspace_name": "AQ_IND_MAG_Reportes",
            "dataset_id": "ds-sql",
            "dataset_name": "Consumos PST-Línea Filete",
            "is_refreshable": True,
            "reports": ["Consumos PST"],
            "schedule": {
                "enabled": True,
                "days": ["Monday"],
                "times": ["06:00"],
                "timezone": "UTC",
            },
            "datasources": [
                {
                    "datasourceType": "Sql",
                    "connectionDetails": {
                        "server": "172.18.121.125",
                        "database": "historico_magallanes",
                    },
                    "gatewayId": "gw-1",
                }
            ],
            "sources": [
                {
                    "model_table": "Consumo PST",
                    "kind": "sql",
                    "server": "172.18.121.125",
                    "database": "historico_magallanes",
                    "native_query": (
                        "SELECT pk.pieces FROM proc_matxacts pk "
                        "INNER JOIN proc_packs p ON pk.pack = p.id"
                    ),
                    "columns": ["Piezas", "Kilos"],
                }
            ],
            "last_refresh": {
                "status": "Failed",
                "start": "2026-12-18T06:00:00Z",
                "end": "2026-12-18T06:05:00Z",
                "refresh_type": "Scheduled",
                "request_id": "req-sql-1",
                "error_code": "DM_GWPipeline_Gateway_Timeout",
                "error_message": "Gateway timeout while querying historico_magallanes.proc_packs",
                "error_raw": None,
            },
            "refresh_history": [],
        },
        {
            "workspace_id": "ws-aq",
            "workspace_name": "AQ_IND_MAG_Reportes",
            "dataset_id": "ds-syn",
            "dataset_name": "Reporte REE",
            "is_refreshable": True,
            "reports": ["Reporte REE"],
            "schedule": {
                "enabled": True,
                "days": ["Monday"],
                "times": ["07:00"],
                "timezone": "UTC",
            },
            "datasources": [
                {
                    "datasourceType": "Sql",
                    "connectionDetails": {
                        "server": "synw-prd-datalake-eus2-ondemand.sql.azuresynapse.net",
                        "database": "ondemand",
                    },
                    "gatewayId": "gw-2",
                }
            ],
            "sources": [
                {
                    "model_table": "Fact_Consumos",
                    "kind": "synapse",
                    "server": "synw-prd-datalake-eus2-ondemand.sql.azuresynapse.net",
                    "database": "ondemand",
                    "native_query": (
                        "SELECT * FROM [IND].[vMB51Consumos] c "
                        "LEFT JOIN BW.InformeStockRIM_OH13 s ON c.id = s.id"
                    ),
                    "columns": ["Reserva", "Material"],
                }
            ],
            "last_refresh": {
                "status": "Completed",
                "start": "2025-01-01T06:00:00Z",
                "end": "2025-01-01T06:10:00Z",
                "refresh_type": "Scheduled",
                "request_id": "req-syn-1",
                "error_code": None,
                "error_message": None,
                "error_raw": None,
            },
            "refresh_history": [],
        },
        {
            "workspace_id": "ws-cp",
            "workspace_name": "Control Producción Informes",
            "dataset_id": "ds-xlsx",
            "dataset_name": "CONTRASTACION",
            "is_refreshable": True,
            "reports": ["CONTRASTACION"],
            "schedule": {
                "enabled": True,
                "days": ["Monday"],
                "times": ["08:00"],
                "timezone": "UTC",
            },
            "datasources": [
                {
                    "datasourceType": "SharePoint",
                    "connectionDetails": {
                        "site": "https://aquachile.sharepoint.com/sites/ControlProduccin"
                    },
                    "gatewayId": "gw-2",
                }
            ],
            "sources": [
                {
                    "model_table": "MAREL1",
                    "kind": "sharepoint_excel",
                    "server": None,
                    "database": None,
                    "url": (
                        "https://aquachile.sharepoint.com/sites/ControlProduccin/"
                        "Documentos%20compartidos/General/"
                        "CONTRASTACION%20BALANZAS%20DINAMICAS%20MAGALLANES.xlsx"
                    ),
                    "site_url": "https://aquachile.sharepoint.com/sites/ControlProduccin",
                    "file_path": (
                        "/sites/ControlProduccin/Documentos compartidos/General/"
                        "CONTRASTACION BALANZAS DINAMICAS MAGALLANES.xlsx"
                    ),
                    "sheet_or_table": "MAREL",
                    "columns": ["Día", "Peso"],
                }
            ],
            "last_refresh": {
                "status": "Failed",
                "start": "2026-12-18T08:00:00Z",
                "end": "2026-12-18T08:01:00Z",
                "refresh_type": "Scheduled",
                "request_id": "req-xlsx-1",
                "error_code": "Expression.Error",
                "error_message": "The column 'Peso' of the table wasn't found.",
                "error_raw": None,
            },
            "refresh_history": [],
        },
    ],
}

SAMPLE_PROBES: dict[str, dict[str, Any]] = {
    "ds-xlsx.json": {
        "dataset_id": "ds-xlsx",
        "dataset_name": "CONTRASTACION",
        "probed_at": "2026-12-18T14:00:00Z",
        "results": [
            {
                "dataset_id": "ds-xlsx",
                "model_table": "MAREL1",
                "kind": "sharepoint_excel",
                "target": "CONTRASTACION BALANZAS DINAMICAS MAGALLANES.xlsx#MAREL",
                "check": "columns",
                "status": "fail",
                "error_class": "column_mismatch",
                "message": "Column Peso is missing from sheet MAREL",
                "evidence": {"expected": ["Día", "Peso"], "found": ["Día", "Peso (g)"]},
                "probed_at": "2026-12-18T14:00:00Z",
                "latency_ms": 12,
            }
        ],
    },
    "ds-sql.json": {
        "dataset_id": "ds-sql",
        "dataset_name": "Consumos PST-Línea Filete",
        "probed_at": "2026-12-18T14:00:00Z",
        "results": [
            {
                "dataset_id": "ds-sql",
                "model_table": "Consumo PST",
                "kind": "sql",
                "target": "172.18.121.125/historico_magallanes",
                "check": "schema",
                "status": "ok",
                "error_class": None,
                "message": "",
                "evidence": {},
                "probed_at": "2026-12-18T14:00:00Z",
                "latency_ms": 30,
            }
        ],
    },
}


def write_fixture_home(home: Path) -> dict[str, Path]:
    """Write inventory, probes, incidents, memory, and KG into a temp home."""
    from pbi_monitor_reader.incident_memory_sqlite import record_memory_revision
    from pbi_monitor_reader.incident_memory import parse_memory_record_request
    from pbi_monitor_reader.kg_build import build_and_write
    from pbi_monitor_reader.playbook_sqlite import seed_playbooks

    home = Path(home)
    state = home / "state"
    state.mkdir(parents=True, exist_ok=True)
    (home / "memory").mkdir(parents=True, exist_ok=True)
    (home / "incidents").mkdir(parents=True, exist_ok=True)
    (home / "graph").mkdir(parents=True, exist_ok=True)
    inventory_path = state / "fabric_inventory.json"
    inventory_path.write_text(
        json.dumps(SAMPLE_INVENTORY, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    probes_dir = state / "probes"
    probes_dir.mkdir(parents=True, exist_ok=True)
    for name, payload in SAMPLE_PROBES.items():
        (probes_dir / name).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    memory_db = home / "memory" / "pbi_memory.db"
    pending = parse_memory_record_request(
        case_id="pbi_20261218_report-ree_stale_refresh",
        status="pending",
        component="dataset",
        operation="refresh:stale_refresh",
        error_code="",
        evidence_ref="fabric_inventory.json:ds-syn:stale_refresh",
        dataset_id="ds-syn",
        dataset_name="Reporte REE",
        workspace="AQ_IND_MAG_Reportes",
        detected_at="2026-12-18T12:00:00Z",
        diagnosis_md="- Predicted cause: `stale_refresh`\n- Predicted resolution: `refresh_dataset_or_fix_schedule`",
    )
    record_memory_revision(memory_db, pending)
    confirmed = parse_memory_record_request(
        case_id="pbi_20261218_report-ree_stale_refresh",
        status="confirmed",
        component="dataset",
        operation="refresh:stale_refresh",
        error_code="",
        evidence_ref="fabric_inventory.json:ds-syn:stale_refresh",
        cause_code="stale_refresh",
        resolution_code="refresh_dataset_or_fix_schedule",
        decided_by="human",
        fix_applied="manual refresh completed",
    )
    record_memory_revision(memory_db, confirmed)
    xlsx_pending = parse_memory_record_request(
        case_id="pbi_20261218_contrastacion_source_column_missing",
        status="pending",
        component="dataset",
        operation="refresh:refresh_failed",
        error_code="Expression.Error",
        evidence_ref="fabric_inventory.json:ds-xlsx:req-xlsx-1",
        dataset_id="ds-xlsx",
        dataset_name="CONTRASTACION",
        workspace="Control Producción Informes",
        detected_at="2026-12-18T12:30:00Z",
        error_message="The column 'Peso' of the table wasn't found.",
        diagnosis_md="- Predicted cause: `source_column_missing`\n- Predicted resolution: `align_model_and_source_columns`",
    )
    record_memory_revision(memory_db, xlsx_pending)
    fixes_dir = home / "state" / "fixes" / "pbi_20261218_contrastacion_source_column_missing"
    fixes_dir.mkdir(parents=True, exist_ok=True)
    (fixes_dir / "remediation.md").write_text("# Staged safe remediation\n", encoding="utf-8")
    seed_playbooks(memory_db)
    graph_summary = build_and_write(inventory_path, home / "graph")
    return {
        "home": home,
        "inventory": inventory_path,
        "probes_dir": probes_dir,
        "memory_db": memory_db,
        "graph_manifest": Path(graph_summary["manifest_path"]),
    }


def sample_inventory_copy() -> dict[str, Any]:
    return copy.deepcopy(SAMPLE_INVENTORY)
