"""Deterministic synthetic ``--demo`` workspace for the PBI Monitor MCP server.

Everything here is invented: zero production data, zero credentials, zero
subprocess or network calls. The synthetic fabric inventory, probe results,
Knowledge Graph, incident memory, and playbooks are seeded through the real
writers so every read-only tool family works end-to-end offline.
Write-capable tool paths (``pbi_run_monitor``, live probes, incident-memory and
playbook writes) are blocked read-only in demo mode.
"""

from __future__ import annotations

import json
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .adapter import PBIMonitorAdapter
from .config import Config
from .incident_memory import parse_memory_record_request
from .incident_memory_sqlite import record_memory_revision
from .kg_build import build_and_write
from .playbook import parse_playbook_record_request
from .playbook_sqlite import record_playbook_revision
from .probes.runner import summarize_results

DEMO_ACCOUNT = "demo.monitor@example.invalid"

_SHAREPOINT_URL = (
    "https://demo.sharepoint.invalid/sites/ops/Shared%20Documents/stock.xlsx"
)
_SHAREPOINT_SITE = "https://demo.sharepoint.invalid/sites/ops"

_DEMO_WORKSPACE_CAPABILITIES: tuple[dict[str, Any], ...] = (
    {
        "workspace_id": "ws-demo-prod",
        "workspace_name": "Demo Production",
        "status": "ok",
        "isOnDedicatedCapacity": True,
        "capacityId": "demo-capacity-001",
        "role": "Admin",
        "role_assignments_count": 1,
        "update_definition_supported": True,
        "refresh_limit_per_day": 48,
        "recommended_write_path": "update_definition",
    },
    {
        "workspace_id": "ws-demo-shared",
        "workspace_name": "Demo Shared Pro",
        "status": "ok",
        "isOnDedicatedCapacity": False,
        "capacityId": None,
        "role": "Viewer",
        "role_assignments_count": 1,
        "update_definition_supported": False,
        "refresh_limit_per_day": 8,
        "recommended_write_path": "desktop_publish",
    },
)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _hours_ago(now: datetime, hours: float) -> datetime:
    return (now - timedelta(hours=hours)).replace(microsecond=0)


def _demo_inventory(now: datetime) -> dict[str, Any]:
    """Synthetic inventory: one healthy, one failed, one stale dataset."""
    return {
        "collected_at": _iso(now),
        "account": DEMO_ACCOUNT,
        "datasets": [
            {
                "workspace_id": "ws-demo-prod",
                "workspace_name": "Demo Production",
                "dataset_id": "ds-sales",
                "dataset_name": "Sales Summary",
                "is_refreshable": True,
                "reports": ["Sales Summary"],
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
                            "server": "demo-sql.internal",
                            "database": "demo_db",
                        },
                        "gatewayId": "gw-demo-1",
                    }
                ],
                "sources": [
                    {
                        "model_table": "Fact Sales",
                        "kind": "sql",
                        "server": "demo-sql.internal",
                        "database": "demo_db",
                        "native_query": (
                            "SELECT s.order_id, s.amount FROM dbo.fact_sales s "
                            "INNER JOIN dbo.dim_product p ON s.product = p.id"
                        ),
                        "columns": ["Order Id", "Amount"],
                    }
                ],
                "last_refresh": {
                    "status": "Completed",
                    "start": _iso(_hours_ago(now, 6.25)),
                    "end": _iso(_hours_ago(now, 6.0)),
                    "refresh_type": "Scheduled",
                    "request_id": "req-demo-sales-1",
                    "error_code": None,
                    "error_message": None,
                    "error_raw": None,
                },
                "refresh_history": [],
            },
            {
                "workspace_id": "ws-demo-shared",
                "workspace_name": "Demo Shared Pro",
                "dataset_id": "ds-inventory-stock",
                "dataset_name": "Inventory Stock",
                "is_refreshable": True,
                "reports": ["Inventory Stock"],
                "schedule": {
                    "enabled": True,
                    "days": ["Monday"],
                    "times": ["07:00"],
                    "timezone": "UTC",
                },
                "datasources": [
                    {
                        "datasourceType": "SharePoint",
                        "connectionDetails": {"site": _SHAREPOINT_SITE},
                        "gatewayId": "gw-demo-2",
                    }
                ],
                "sources": [
                    {
                        "model_table": "Stock",
                        "kind": "sharepoint_excel",
                        "server": None,
                        "database": None,
                        "url": _SHAREPOINT_URL,
                        "site_url": _SHAREPOINT_SITE,
                        "file_path": "/sites/ops/Shared Documents/stock.xlsx",
                        "sheet_or_table": "Stock",
                        "columns": ["Sku", "Quantity", "Warehouse"],
                    }
                ],
                "last_refresh": {
                    "status": "Failed",
                    "start": _iso(_hours_ago(now, 2.25)),
                    "end": _iso(_hours_ago(now, 2.0)),
                    "refresh_type": "Scheduled",
                    "request_id": "req-demo-stock-1",
                    "error_code": "Expression.Error",
                    "error_message": (
                        "The column 'StockLevel' of the table wasn't found."
                    ),
                    "error_raw": None,
                },
                "refresh_history": [],
            },
            {
                "workspace_id": "ws-demo-prod",
                "workspace_name": "Demo Production",
                "dataset_id": "ds-quality",
                "dataset_name": "Quality Control",
                "is_refreshable": True,
                "reports": ["Quality Control"],
                "schedule": {
                    "enabled": True,
                    "days": ["Monday"],
                    "times": ["08:00"],
                    "timezone": "UTC",
                },
                "datasources": [
                    {
                        "datasourceType": "Sql",
                        "connectionDetails": {
                            "server": "demo-synapse.azuresynapse.invalid",
                            "database": "ondemand",
                        },
                        "gatewayId": "gw-demo-3",
                    }
                ],
                "sources": [
                    {
                        "model_table": "Quality Checks",
                        "kind": "synapse",
                        "server": "demo-synapse.azuresynapse.invalid",
                        "database": "ondemand",
                        "native_query": (
                            "SELECT * FROM [DEMO].[vQualityChecks] q "
                            "WHERE q.result = 'pass'"
                        ),
                        "columns": ["Batch", "Result"],
                    }
                ],
                "last_refresh": {
                    "status": "Completed",
                    "start": _iso(_hours_ago(now, 48.25)),
                    "end": _iso(_hours_ago(now, 48.0)),
                    "refresh_type": "Scheduled",
                    "request_id": "req-demo-quality-1",
                    "error_code": None,
                    "error_message": None,
                    "error_raw": None,
                },
                "refresh_history": [],
            },
        ],
    }


def _demo_probes(now: datetime) -> dict[str, dict[str, Any]]:
    """Synthetic probe results for the failing and stale demo datasets."""
    probed_at = _iso(_hours_ago(now, 1.0))
    return {
        "ds-inventory-stock.json": {
            "dataset_id": "ds-inventory-stock",
            "dataset_name": "Inventory Stock",
            "probed_at": probed_at,
            "results": [
                {
                    "dataset_id": "ds-inventory-stock",
                    "model_table": "Stock",
                    "kind": "sharepoint_excel",
                    "target": "stock.xlsx#Stock",
                    "check": "columns",
                    "status": "fail",
                    "error_class": "column_mismatch",
                    "message": "Column StockLevel is missing from sheet Stock",
                    "evidence": {
                        "expected": ["Sku", "StockLevel", "Quantity", "Warehouse"],
                        "found": ["Sku", "Quantity", "Warehouse"],
                    },
                    "probed_at": probed_at,
                    "latency_ms": 11,
                }
            ],
        },
        "ds-quality.json": {
            "dataset_id": "ds-quality",
            "dataset_name": "Quality Control",
            "probed_at": probed_at,
            "results": [
                {
                    "dataset_id": "ds-quality",
                    "model_table": "Quality Checks",
                    "kind": "synapse",
                    "target": "DEMO.vQualityChecks",
                    "check": "freshness",
                    "status": "warn",
                    "error_class": "stale_source",
                    "message": "Synapse view data is older than 36 hours",
                    "evidence": {"age_hours": 47.0},
                    "probed_at": probed_at,
                    "latency_ms": 9,
                }
            ],
        },
    }


def _seed_demo_memory(db_path: Path) -> None:
    """Seed one synthetic confirmed incident via the real append-only writer."""
    common = dict(
        case_id="demo-20261215-inventory-stock-source-column-missing",
        component="dataset",
        operation="refresh:refresh_failed",
        error_code="Expression.Error",
        evidence_ref="fabric_inventory.json:ds-inventory-stock:req-demo-stock-1",
        dataset_id="ds-inventory-stock",
        dataset_name="Inventory Stock",
        workspace="Demo Shared Pro",
        detected_at="2026-12-15T07:05:00Z",
        error_message="The column 'StockLevel' of the table wasn't found.",
    )
    record_memory_revision(
        db_path,
        parse_memory_record_request(
            status="pending",
            diagnosis_md=(
                "- Predicted cause: `source_column_missing`\n"
                "- Predicted resolution: `align_model_and_source_columns`"
            ),
            **common,
        ),
    )
    record_memory_revision(
        db_path,
        parse_memory_record_request(
            status="confirmed",
            cause_code="source_column_missing",
            resolution_code="align_model_and_source_columns",
            decided_by="human",
            fix_applied="model column renamed to match sheet header",
            **common,
        ),
    )


def _seed_demo_playbook(db_path: Path) -> None:
    """Seed one synthetic confirmed playbook via the real append-only writer."""
    record_playbook_revision(
        db_path,
        parse_playbook_record_request(
            playbook_key="demo_sharepoint_excel_stock",
            title="Demo: SharePoint Excel column alignment",
            source_kind="sharepoint_excel",
            cause_codes=["source_column_missing"],
            summary=(
                "Demo routing hint: verify the Excel sheet headers and the model "
                "column names before realigning the model."
            ),
            body_md=(
                "# Demo playbook: SharePoint Excel column alignment\n\n"
                "1. Confirm the expected sheet and column names.\n"
                "2. Compare model columns against the workbook headers.\n"
                "3. Rename the model column or fix the sheet header.\n\n"
                "Synthetic demo playbook; never a live-state proof."
            ),
            evidence_ref="playbook:demo:sharepoint_excel_stock",
            status="confirmed",
            decided_by="human",
        ),
    )


def build_demo_home(root: Path | None = None) -> tuple[Path, dict[str, str]]:
    """Build the synthetic demo workspace and return ``(home, environ)``.

    ``root=None`` creates a fresh temp directory (caller owns cleanup). The
    returned ``environ`` pins ``PBI_MONITOR_HOME`` to the demo home and forces
    ``PBI_MEMORY_WRITE``/``PBI_LIVE_PROBES``/``PBI_WRITE_PROBE`` off so all
    write-capable paths stay read-only.
    """
    home = Path(tempfile.mkdtemp(prefix="pbi-monitor-demo-")) if root is None else (
        Path(root).expanduser()
    )
    home = home.resolve()
    now = datetime.now(timezone.utc).replace(microsecond=0)

    state = home / "state"
    probes_dir = state / "probes"
    probes_dir.mkdir(parents=True, exist_ok=True)
    (home / "memory").mkdir(parents=True, exist_ok=True)
    (home / "graph").mkdir(parents=True, exist_ok=True)

    inventory = _demo_inventory(now)
    inventory_path = state / "fabric_inventory.json"
    inventory_path.write_text(
        json.dumps(inventory, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    for name, payload in _demo_probes(now).items():
        (probes_dir / name).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    memory_db = home / "memory" / "pbi_memory.db"
    _seed_demo_memory(memory_db)
    _seed_demo_playbook(memory_db)

    build_and_write(inventory_path, home / "graph")

    environ = {
        "PBI_MONITOR_HOME": str(home),
        "PBI_MEMORY_WRITE": "0",
        "PBI_LIVE_PROBES": "0",
        "PBI_WRITE_PROBE": "0",
    }
    return home, environ


def _demo_config(demo_home: Path) -> Config:
    """Deterministic Config bound to the demo home, ignoring ambient env."""
    return Config(
        root=demo_home,
        state_dir=demo_home / "state",
        incidents_dir=demo_home / "incidents",
        fixes_dir=demo_home / "state" / "fixes",
        db_path=demo_home / "memory" / "pbi_memory.db",
        inventory_path=demo_home / "state" / "fabric_inventory.json",
        probes_dir=demo_home / "state" / "probes",
        fab_cmd="fab",
        account=DEMO_ACCOUNT,
        stale_hours=36.0,
        schedule_grace_hours=2.0,
    )


class DemoPBIMonitorAdapter(PBIMonitorAdapter):
    """Offline adapter backed by the synthetic demo workspace.

    Overrides every external/live capability with deterministic synthetic
    responses; never calls ``fab``, ``az``, ``pyodbc``, or HTTP.
    """

    def __init__(self, demo_home: Path, *, environ: dict[str, str] | None = None):
        self.demo_home = Path(demo_home).resolve()
        super().__init__(
            config=_demo_config(self.demo_home),
            environ=environ or self._demo_environ(),
        )

    def _demo_environ(self) -> dict[str, str]:
        return {
            "PBI_MONITOR_HOME": str(self.demo_home),
            "PBI_MEMORY_WRITE": "0",
            "PBI_LIVE_PROBES": "0",
            "PBI_WRITE_PROBE": "0",
        }

    def workspace_capabilities(
        self, workspace: str | None = None
    ) -> dict[str, Any]:
        """Deterministic synthetic capabilities for the two demo workspaces."""
        needle = str(workspace or "").strip().casefold() or None
        items = [
            dict(item)
            for item in _DEMO_WORKSPACE_CAPABILITIES
            if needle is None
            or needle in item["workspace_id"].casefold()
            or needle in item["workspace_name"].casefold()
        ]
        return {
            "status": "ok",
            "account": DEMO_ACCOUNT,
            "source": "demo",
            "count": len(items),
            "workspaces": items,
        }

    def excel_access(self, url: str, *, probe_write: bool = False) -> dict[str, Any]:
        """Synthetic workbook access: read always works, writes never (demo)."""
        return {
            "status": "ok",
            "url": str(url or "").strip(),
            "drive_id": None,
            "item_id": None,
            "item_name": "stock.xlsx (demo)",
            "worksheets": ["Stock"],
            "read_access": True,
            "write_access": False,
            "demo_mode": True,
            "error_class": None,
            "message": (
                "Synthetic demo response; no Microsoft Graph call was made and "
                "no write probe was run."
            ),
        }

    def probe_dataset(self, selector: str, kind: str | None = None) -> dict[str, Any]:
        """Return the cached synthetic probe data; live probes stay disabled."""
        inventory, state = self.inventory()
        if inventory is None:
            return {"status": state, "error": state}
        dataset, candidates = self.find_dataset(inventory, str(selector or ""))
        if dataset is None:
            return {
                "status": "not_found" if not candidates else "ambiguous",
                "selector": selector,
                "candidates": candidates,
            }
        dataset_id = str(dataset.get("dataset_id") or "")
        cached = self.probes().get(dataset_id)
        results = list(cached.get("results") or []) if isinstance(cached, dict) else []
        return {
            "status": "ok",
            "demo": True,
            "dataset_id": dataset_id,
            "dataset_name": dataset.get("dataset_name"),
            "kind_filter": kind,
            "detail": (
                "Live probes are disabled in --demo mode; returning the cached "
                "synthetic probe data."
            ),
            "summary": summarize_results(results),
            "results": results,
        }

    def run_monitor(
        self,
        *,
        skip_collect: bool = True,
        workspace: str | None = None,
        max_findings: int = 200,
    ) -> dict[str, Any]:
        """Monitor cycles write incident/report/graph state: blocked in demo."""
        return {
            "status": "source_unavailable",
            "error": "demo_read_only",
            "detail": "Monitor writes are disabled in --demo mode.",
        }


def build_demo_adapter(root: Path | None = None) -> DemoPBIMonitorAdapter:
    """Build the demo home (temp dir when ``root`` is None) and its adapter."""
    home, _ = build_demo_home(root)
    return DemoPBIMonitorAdapter(home)
