"""Operational data adapter for the PBI Monitor MCP server (read-only outside local state)."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from collections import Counter
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .capabilities import (
    PBI_WRITE_PROBE_ENV,
    excel_access as run_excel_access,
    workspace_capabilities as run_workspace_capabilities,
    write_probe_allowed,
)
from .config import Config
from .contracts import live_probes_allowed, memory_write_allowed, PBI_MEMORY_WRITE_ENV, PBI_LIVE_PROBES_ENV
from .incidents.classify import classify_issue, classify_probe_result
from .incidents.detect import detect_inventory, parse_timestamp
from .incidents.fixer import stage_fix
from .incidents.report import (
    build_diagnosis_markdown,
    write_all_reports,
)
from .incidents.store import IncidentStore, now_iso, write_text_atomic
from .incident_memory_sqlite import load_open_incidents
from .probes.runner import (
    probe_dataset as run_probe_dataset,
    safe_output_name,
    summarize_results,
)



def _iso_now() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def load_probes_dir(probes_dir: Path | None) -> dict[str, dict[str, Any]]:
    """Load probe JSON files keyed by dataset_id (mirrors the CLI loader)."""
    result: dict[str, dict[str, Any]] = {}
    if not probes_dir or not probes_dir.exists() or not probes_dir.is_dir():
        return result
    for path in sorted(probes_dir.glob("*.json")):
        try:
            data = _read_json(path)
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        dataset_id = str(data.get("dataset_id") or path.stem)
        existing = result.get(dataset_id)
        results = data.get("results")
        if existing and isinstance(existing.get("results"), list) and isinstance(results, list):
            existing["results"].extend(results)
        else:
            result[dataset_id] = data
    for data in list(result.values()):
        for item in data.get("results") or []:
            if isinstance(item, dict) and item.get("dataset_id"):
                key = str(item["dataset_id"])
                if key not in result:
                    result[key] = {
                        "dataset_id": key,
                        "dataset_name": data.get("dataset_name"),
                        "probed_at": data.get("probed_at"),
                        "results": [item],
                    }
    return result


def _age_hours(last_refresh_time: Any, now: str) -> float | None:
    if not last_refresh_time:
        return None
    ts = parse_timestamp(last_refresh_time)
    now_dt = parse_timestamp(now)
    if ts is None or now_dt is None:
        return None
    hours = (now_dt - ts).total_seconds() / 3600.0
    if hours < 0:
        return None
    return round(hours, 2)


def _schedule_summary(schedule: Any) -> str:
    if not isinstance(schedule, dict) or not schedule:
        return "unknown"
    parts = [f"enabled={schedule.get('enabled')}"]
    days = schedule.get("days") or []
    times = schedule.get("times") or []
    if days:
        parts.append("days=" + ",".join(str(day) for day in days))
    if times:
        parts.append("times=" + ",".join(str(t) for t in times))
    if schedule.get("timezone"):
        parts.append(f"timezone={schedule.get('timezone')}")
    return "; ".join(parts)


def _failing_probe_results(probe_data: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not probe_data:
        return []
    results = probe_data.get("results") or []
    return [
        item
        for item in results
        if isinstance(item, dict)
        and str(item.get("status") or "").strip().lower() in {"fail", "warn"}
    ]


def dataset_status(dataset: Mapping[str, Any], *, stale_hours: float, now: str) -> tuple[str, list[Any]]:
    """Return (status_label, issues) where label is failed|stale|never_refreshed|ok."""
    issues = detect_inventory(
        {"datasets": [dict(dataset)]}, stale_hours=stale_hours, now=now
    )
    kinds = {issue.kind for issue in issues}
    last = dataset.get("last_refresh")
    last_status = str(last.get("status") or "").strip().lower() if isinstance(last, Mapping) else ""
    if last_status in {"failed", "failure", "error", "unknown", "cancelled", "canceled", "inprogress", "in progress", "queued"} or kinds & {
        "refresh_failed",
        "refresh_unknown",
    }:
        label = "failed"
    elif "never_refreshed" in kinds:
        label = "never_refreshed"
    elif "stale_refresh" in kinds:
        label = "stale"
    else:
        label = "ok"
    return label, issues


def _source_summary(source: Mapping[str, Any]) -> dict[str, Any]:
    native_query = source.get("native_query")
    summary: dict[str, Any] = {}
    for key in (
        "model_table",
        "kind",
        "server",
        "database",
        "url",
        "site_url",
        "file_path",
        "sheet_or_table",
    ):
        value = source.get(key)
        if value not in (None, ""):
            summary[key] = value
    columns = source.get("columns")
    if isinstance(columns, list):
        summary["columns"] = [str(col) for col in columns[:80]]
        summary["columns_count"] = len(columns)
    summary["has_native_query"] = isinstance(native_query, str) and bool(native_query.strip())
    if isinstance(native_query, str):
        summary["native_query_length"] = len(native_query)
    return summary


class PBIMonitorAdapter:
    """Reads local inventory/probes/graph/memory; writes only approved local state."""

    def __init__(self, config: Config | None = None, *, environ: Mapping[str, str] | None = None):
        import os

        self.environ = os.environ if environ is None else environ
        self.config = config or Config.load()

    # -- catalog helpers -------------------------------------------------

    def inventory(self) -> tuple[dict[str, Any] | None, str]:
        path = self.config.inventory_path
        if not path.exists():
            return None, "inventory_missing"
        try:
            data = _read_json(path)
        except (OSError, ValueError):
            return None, "inventory_unreadable"
        if not isinstance(data, dict):
            if isinstance(data, list):
                return {"datasets": data}, "ok"
            return None, "inventory_unreadable"
        if not isinstance(data.get("datasets"), list):
            data["datasets"] = []
        return data, "ok"

    def probes(self) -> dict[str, dict[str, Any]]:
        return load_probes_dir(self.config.probes_dir)

    def find_dataset(
        self, inventory: Mapping[str, Any], selector: str
    ) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
        needle = selector.strip().casefold()
        if not needle:
            return None, []
        datasets = [ds for ds in inventory.get("datasets") or [] if isinstance(ds, dict)]
        by_id = [ds for ds in datasets if str(ds.get("dataset_id") or "").strip().casefold() == needle]
        if len(by_id) == 1:
            return by_id[0], []
        by_name = [ds for ds in datasets if str(ds.get("dataset_name") or "").strip().casefold() == needle]
        if len(by_name) == 1:
            return by_name[0], []
        if len(by_name) > 1:
            return None, [
                {
                    "dataset_id": ds.get("dataset_id"),
                    "dataset_name": ds.get("dataset_name"),
                    "workspace_name": ds.get("workspace_name"),
                }
                for ds in by_name
            ]
        substring = [
            {
                "dataset_id": ds.get("dataset_id"),
                "dataset_name": ds.get("dataset_name"),
                "workspace_name": ds.get("workspace_name"),
            }
            for ds in datasets
            if needle in str(ds.get("dataset_id") or "").casefold()
            or needle in str(ds.get("dataset_name") or "").casefold()
        ]
        return None, substring[:20]

    def catalog_status(self) -> dict[str, Any]:
        inventory, inventory_state = self.inventory()
        now = _iso_now()
        datasets = [
            ds for ds in (inventory or {}).get("datasets") or [] if isinstance(ds, dict)
        ]
        workspaces = {
            str(ds.get("workspace_name") or ds.get("workspace_id") or "") for ds in datasets
        }
        source_counts: Counter[str] = Counter()
        source_total = 0
        status_counts: Counter[str] = Counter()
        for ds in datasets:
            for source in ds.get("sources") or []:
                if isinstance(source, dict):
                    source_total += 1
                    source_counts[str(source.get("kind") or "other")] += 1
            label, _issues = dataset_status(
                ds, stale_hours=self.config.stale_hours, now=now
            )
            status_counts[label] += 1
        probe_files = len(self.probes())
        incident_counts = self._incident_counts()
        fab = self.config.fab_cmd
        fab_path = shutil.which(fab) if fab else None
        if not fab_path and fab:
            candidate = Path(fab).expanduser()
            if candidate.exists():
                fab_path = str(candidate)
        return {
            "status": "ok" if inventory_state == "ok" else inventory_state,
            "inventory_collected_at": (inventory or {}).get("collected_at"),
            "account": (inventory or {}).get("account") or self.config.account,
            "workspace_count": len(workspaces),
            "dataset_count": len(datasets),
            "refreshable_count": sum(1 for ds in datasets if ds.get("is_refreshable") is not False),
            "dataset_status_counts": dict(sorted(status_counts.items())),
            "source_count": source_total,
            "source_counts_by_kind": dict(sorted(source_counts.items())),
            "probe_file_count": probe_files,
            "incident_counts": incident_counts,
            "auth_status": {
                "fab_cmd": fab,
                "fab_available": bool(fab_path),
                "live_probes_enabled": live_probes_allowed(self.environ),
                "memory_write_enabled": memory_write_allowed(self.environ),
                "graph_build_enabled": True,
            },
        }

    def _incident_counts(self) -> dict[str, int]:
        counts = {"pending": 0, "confirmed": 0, "rejected": 0}
        db_path = self.config.db_path
        if not db_path.exists():
            return counts
        try:
            from contextlib import closing
            import sqlite3

            with closing(
                sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True, timeout=5.0)
            ) as db:
                rows = db.execute(
                    """
                    SELECT status, COUNT(*)
                    FROM incident_case_revisions r
                    WHERE r.revision = (
                        SELECT MAX(r2.revision) FROM incident_case_revisions r2
                        WHERE r2.case_id = r.case_id
                    )
                    GROUP BY status
                    """
                ).fetchall()
            for status, count in rows:
                if status in counts:
                    counts[str(status)] = int(count)
        except Exception:
            return counts
        return counts

    def datasets_list(
        self,
        *,
        workspace: str | None = None,
        status: str = "all",
        source_kind: str | None = None,
    ) -> dict[str, Any]:
        normalized_status = (status or "all").strip().lower()
        allowed = {"failed", "stale", "never_refreshed", "ok", "all"}
        if normalized_status not in allowed:
            return {
                "error": "invalid_status",
                "detail": f"status must be one of: {', '.join(sorted(allowed))}",
            }
        normalized_kind = (source_kind or "").strip().lower() or None
        inventory, state = self.inventory()
        if inventory is None:
            return {
                "status": state,
                "error": state,
                "items": [],
                "count": 0,
                "truncated": False,
            }
        now = _iso_now()
        ws_needle = (workspace or "").strip().casefold() or None
        items: list[dict[str, Any]] = []
        for ds in inventory.get("datasets") or []:
            if not isinstance(ds, dict):
                continue
            if ws_needle and ws_needle not in {
                str(ds.get("workspace_name") or "").strip().casefold(),
                str(ds.get("workspace_id") or "").strip().casefold(),
            }:
                continue
            sources = ds.get("sources") if isinstance(ds.get("sources"), list) else []
            kinds = sorted(
                {
                    str(src.get("kind") or "other").strip().lower()
                    for src in sources
                    if isinstance(src, dict)
                }
            )
            if normalized_kind and normalized_kind not in kinds:
                continue
            label, issues = dataset_status(
                ds, stale_hours=self.config.stale_hours, now=now
            )
            if normalized_status != "all" and label != normalized_status:
                continue
            last = ds.get("last_refresh") if isinstance(ds.get("last_refresh"), dict) else {}
            last_time = last.get("end") or last.get("start")
            schedule = ds.get("schedule") if isinstance(ds.get("schedule"), dict) else {}
            items.append(
                {
                    "dataset_id": ds.get("dataset_id"),
                    "dataset_name": ds.get("dataset_name"),
                    "workspace_id": ds.get("workspace_id"),
                    "workspace_name": ds.get("workspace_name"),
                    "is_refreshable": ds.get("is_refreshable"),
                    "status": label,
                    "last_refresh_status": last.get("status"),
                    "last_refresh_time": last_time,
                    "age_hours": _age_hours(last_time, now),
                    "schedule_enabled": schedule.get("enabled"),
                    "reports": list(ds.get("reports") or []),
                    "source_kinds": kinds,
                    "issue_kinds": sorted({issue.kind for issue in issues}),
                    "error_code": last.get("error_code"),
                    "error_message": last.get("error_message"),
                }
            )
        items.sort(
            key=lambda item: (
                str(item.get("workspace_name") or "").casefold(),
                str(item.get("dataset_name") or "").casefold(),
            )
        )
        return {
            "status": "ok",
            "inventory_collected_at": inventory.get("collected_at"),
            "workspace": workspace,
            "filter_status": normalized_status,
            "source_kind": normalized_kind,
            "count": len(items),
            "items": items,
            "truncated": False,
        }

    def dataset_360(self, selector: str) -> dict[str, Any]:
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
        now = _iso_now()
        label, issues = dataset_status(dataset, stale_hours=self.config.stale_hours, now=now)
        dataset_id = str(dataset.get("dataset_id") or "")
        last = dataset.get("last_refresh") if isinstance(dataset.get("last_refresh"), dict) else {}
        last_time = last.get("end") or last.get("start")
        probes = self.probes().get(dataset_id)
        probe_summary = summarize_results(probes.get("results") or []) if isinstance(probes, dict) else None
        open_incidents = load_open_incidents(self.config.db_path, dataset_id=dataset_id)
        staged: list[dict[str, Any]] = []
        seen_cases: set[str] = set()
        for incident in open_incidents:
            case_id = str(incident.get("case_id") or "")
            if not case_id or case_id in seen_cases:
                continue
            seen_cases.add(case_id)
            remediation = self.config.fixes_dir / case_id / "remediation.md"
            if remediation.exists():
                try:
                    staged.append(
                        {
                            "case_id": case_id,
                            "path": str(remediation),
                            "relative": remediation.relative_to(self.config.root).as_posix(),
                        }
                    )
                except ValueError:
                    staged.append({"case_id": case_id, "path": str(remediation)})
        sources = [
            _source_summary(src)
            for src in (dataset.get("sources") or [])
            if isinstance(src, dict)
        ]
        return {
            "status": "ok",
            "dataset_id": dataset_id,
            "dataset_name": dataset.get("dataset_name"),
            "workspace": {
                "id": dataset.get("workspace_id"),
                "name": dataset.get("workspace_name"),
            },
            "is_refreshable": dataset.get("is_refreshable"),
            "health_status": label,
            "issue_kinds": sorted({issue.kind for issue in issues}),
            "reports": list(dataset.get("reports") or []),
            "schedule": dataset.get("schedule") if isinstance(dataset.get("schedule"), dict) else {},
            "schedule_summary": _schedule_summary(dataset.get("schedule")),
            "last_refresh": {
                "status": last.get("status"),
                "start": last.get("start"),
                "end": last.get("end"),
                "refresh_type": last.get("refresh_type"),
                "request_id": last.get("request_id"),
                "error_code": last.get("error_code"),
                "error_message": last.get("error_message"),
                "last_refresh_time": last_time,
                "age_hours": _age_hours(last_time, now),
            },
            "datasources": list(dataset.get("datasources") or []),
            "sources": sources,
            "probes": {
                "probed_at": probes.get("probed_at") if isinstance(probes, dict) else None,
                "summary": probe_summary,
                "results": (probes.get("results") or []) if isinstance(probes, dict) else [],
            },
            "open_incidents": open_incidents,
            "staged_fixes": staged,
            "graph_node_hint": f"dataset:{dataset_id}",
        }

    def refresh_failures(
        self, *, workspace: str | None = None, max_rows: int = 50
    ) -> dict[str, Any]:
        inventory, state = self.inventory()
        if inventory is None:
            return {"status": state, "error": state, "items": [], "count": 0, "truncated": False}
        now = _iso_now()
        probes = self.probes()
        ws_needle = (workspace or "").strip().casefold() or None
        allowed_ids: set[str] | None = None
        if ws_needle:
            allowed_ids = {
                str(ds.get("dataset_id"))
                for ds in inventory.get("datasets") or []
                if isinstance(ds, dict)
                and ws_needle
                in {
                    str(ds.get("workspace_name") or "").strip().casefold(),
                    str(ds.get("workspace_id") or "").strip().casefold(),
                }
            }
        findings: dict[tuple[str, str], dict[str, Any]] = {}
        order: list[tuple[str, str]] = []
        issues = detect_inventory(
            inventory, stale_hours=self.config.stale_hours, workspace=None, now=now
        )
        for issue in issues:
            if allowed_ids is not None and issue.dataset_id not in allowed_ids:
                continue
            classification = classify_issue(issue)
            key = (issue.dataset_id, classification["cause_code"])
            if key not in findings:
                details = issue.details if isinstance(issue.details, dict) else {}
                age = details.get("age_hours")
                if age is None:
                    age = _age_hours(issue.last_refresh_time, now)
                findings[key] = {
                    "dataset_id": issue.dataset_id,
                    "dataset_name": issue.dataset_name,
                    "workspace": issue.workspace_name or issue.workspace_id,
                    "issue_kind": issue.kind,
                    "detected_at": issue.detected_at,
                    "cause_code": classification["cause_code"],
                    "resolution_code": classification["resolution_code"],
                    "severity": classification["severity"],
                    "owner": classification["owner"],
                    "title": classification["title"],
                    "explanation": classification["explanation"],
                    "fix_steps": list(classification.get("fix_steps") or []),
                    "rule_id": classification["rule_id"],
                    "error_code": issue.error_code,
                    "error_message": issue.error_message,
                    "refresh_request_id": issue.refresh_request_id,
                    "last_refresh_time": issue.last_refresh_time,
                    "age_hours": age,
                    "schedule_summary": _schedule_summary(issue.schedule),
                    "evidence_ref": (
                        f"{self.config.inventory_path.name}:{issue.dataset_id}:"
                        f"{issue.refresh_request_id or issue.kind}"
                    ),
                    "probe_failures": [],
                    "source_kinds": sorted(
                        {
                            str(src.get("kind") or "other")
                            for src in issue.sources
                            if isinstance(src, dict)
                        }
                    ),
                }
                order.append(key)
        for dataset_id, probe_data in probes.items():
            if allowed_ids is not None and dataset_id not in allowed_ids:
                continue
            dataset_meta = next(
                (
                    ds
                    for ds in inventory.get("datasets") or []
                    if isinstance(ds, dict) and str(ds.get("dataset_id")) == dataset_id
                ),
                {},
            )
            dataset_name = str(
                probe_data.get("dataset_name") or dataset_meta.get("dataset_name") or dataset_id
            )
            workspace_name = str(
                dataset_meta.get("workspace_name") or dataset_meta.get("workspace_id") or ""
            )
            probed_at = str(probe_data.get("probed_at") or now)
            for result in _failing_probe_results(probe_data):
                classification = classify_probe_result(result)
                key = (dataset_id, classification["cause_code"])
                probe_entry = {
                    "model_table": result.get("model_table"),
                    "kind": result.get("kind"),
                    "check": result.get("check"),
                    "status": result.get("status"),
                    "error_class": result.get("error_class"),
                    "message": result.get("message"),
                    "target": result.get("target"),
                }
                if key in findings:
                    findings[key]["probe_failures"].append(probe_entry)
                    continue
                last_time = str(result.get("probed_at") or probed_at)
                findings[key] = {
                    "dataset_id": dataset_id,
                    "dataset_name": dataset_name,
                    "workspace": workspace_name,
                    "issue_kind": "probe_failure",
                    "detected_at": probed_at,
                    "cause_code": classification["cause_code"],
                    "resolution_code": classification["resolution_code"],
                    "severity": classification["severity"],
                    "owner": classification["owner"],
                    "title": classification["title"],
                    "explanation": classification["explanation"],
                    "fix_steps": list(classification.get("fix_steps") or []),
                    "rule_id": classification["rule_id"],
                    "error_code": result.get("error_class") or "probe_failure",
                    "error_message": result.get("message"),
                    "refresh_request_id": None,
                    "last_refresh_time": last_time,
                    "age_hours": _age_hours(last_time, now),
                    "schedule_summary": _schedule_summary(dataset_meta.get("schedule")),
                    "evidence_ref": (
                        f"probe:{dataset_id}:{result.get('target') or 'unknown'}:"
                        f"{result.get('check') or 'probe'}"
                    ),
                    "probe_failures": [probe_entry],
                    "source_kinds": sorted(
                        {
                            str(src.get("kind") or "other")
                            for src in (dataset_meta.get("sources") or [])
                            if isinstance(src, dict)
                        }
                    ),
                }
                order.append(key)
        severity_rank = {"high": 0, "medium": 1, "low": 2}
        items = [findings[key] for key in order]
        items.sort(
            key=lambda item: (
                severity_rank.get(str(item.get("severity")), 3),
                0 if item.get("issue_kind") in {"refresh_failed", "refresh_unknown"} else 1,
                -(float(item["age_hours"]) if isinstance(item.get("age_hours"), (int, float)) else 0.0),
                str(item.get("dataset_name") or "").casefold(),
            )
        )
        truncated = len(items) > max_rows
        return {
            "status": "ok",
            "generated_at": now,
            "inventory_collected_at": inventory.get("collected_at"),
            "stale_hours": self.config.stale_hours,
            "count": len(items),
            "items": items[:max_rows],
            "truncated": truncated,
        }

    # -- capabilities ----------------------------------------------------

    def workspace_capabilities(
        self, workspace: str | None = None
    ) -> dict[str, Any]:
        return run_workspace_capabilities(
            self.config, workspace=workspace, account=self.config.account
        )

    def excel_access(
        self, url: str, *, probe_write: bool = False
    ) -> dict[str, Any]:
        if not live_probes_allowed(self.environ):
            return {
                "status": "source_unavailable",
                "error": "live_probes_disabled",
                "detail": f"Set {PBI_LIVE_PROBES_ENV}=1 to run the live Graph workbook access probe.",
            }
        if probe_write and not write_probe_allowed(self.environ):
            return {
                "status": "source_unavailable",
                "error": "write_probe_disabled",
                "detail": f"Set {PBI_WRITE_PROBE_ENV}=1 to run the temporary workbook session write probe.",
            }
        return run_excel_access(url, probe_write=probe_write)

    # -- probes & monitor ------------------------------------------------

    def probe_dataset(self, selector: str, kind: str | None = None) -> dict[str, Any]:
        if not live_probes_allowed(self.environ):
            return {
                "status": "source_unavailable",
                "error": "live_probes_disabled",
                "detail": f"Set {PBI_LIVE_PROBES_ENV}=1 to run live read-only upstream probes.",
            }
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
        normalized_kind = (kind or "").strip().casefold() or None
        if normalized_kind is not None and normalized_kind not in ("sql", "synapse", "sharepoint_excel"):
            return {
                "error": "invalid_kind",
                "detail": "kind must be one of: sql, synapse, sharepoint_excel",
            }
        output = run_probe_dataset(
            dataset,
            kind_filter=normalized_kind,
            cache_dir=self.config.state_dir / "cache",
        )
        self.config.probes_dir.mkdir(parents=True, exist_ok=True)
        output_path = self.config.probes_dir / safe_output_name(str(output.get("dataset_id") or "dataset"))
        write_text_atomic(
            output_path, json.dumps(output, ensure_ascii=False, indent=2)
        )
        return {
            "status": "ok",
            "dataset_id": output.get("dataset_id"),
            "dataset_name": output.get("dataset_name"),
            "kind_filter": normalized_kind,
            "output_path": str(output_path),
            "summary": summarize_results(output.get("results") or []),
            "results": output.get("results") or [],
        }

    def run_monitor(
        self,
        *,
        skip_collect: bool = True,
        workspace: str | None = None,
        max_findings: int = 200,
    ) -> dict[str, Any]:
        warnings: list[str] = []
        collect_detail = "skipped (skip_collect=true)"
        if not skip_collect:
            cmd = [
                sys.executable,
                "-X",
                "utf8",
                "-m",
                "pbi_monitor_reader.fabric",
                "collect",
                "--out",
                str(self.config.inventory_path),
                "--account",
                self.config.account,
                "--fab-cmd",
                self.config.fab_cmd,
            ]
            env = {**dict(self.environ), "PYTHONUTF8": "1"}
            try:
                proc = subprocess.run(
                    cmd,
                    cwd=str(self.config.root),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    env=env,
                    timeout=300,
                    check=False,
                )
                if proc.returncode != 0:
                    collect_detail = "failed: " + (proc.stderr or proc.stdout or "unknown error")[:300]
                    warnings.append(collect_detail)
                else:
                    collect_detail = "collected"
            except (OSError, subprocess.SubprocessError) as exc:
                collect_detail = f"failed: {str(exc)[:300]}"
                warnings.append(collect_detail)

        inventory, state = self.inventory()
        if inventory is None:
            return {
                "status": state,
                "error": state,
                "collect_detail": collect_detail,
                "warnings": warnings,
            }
        now = now_iso()
        probes_detail = "kept existing probe files"
        probe_map = self.probes()
        if live_probes_allowed(self.environ):
            from . import __main__ as cli

            ok, detail = cli._collect_probes(
                self.config,
                inventory,
                inventory_path=self.config.inventory_path,
                workspace=workspace,
                probe_all=False,
                now=now,
            )
            probes_detail = detail
            if not ok or "failed:" in detail:
                warnings.append(f"probe collection: {detail}")
            probe_map = self.probes()
        else:
            probes_detail = f"skipped; set {PBI_LIVE_PROBES_ENV}=1 to run live probes"

        from .__main__ import build_findings

        findings = build_findings(
            inventory,
            probe_map,
            config=self.config,
            workspace=workspace,
            now=now,
        )
        recorded: list[dict[str, Any]] = []
        store = IncidentStore(self.config.db_path)
        for finding in findings:
            classification = finding["classification"]
            diagnosis_md = build_diagnosis_markdown(classification)
            probe_summary_json = json.dumps(finding.get("probes") or [], ensure_ascii=False)
            result = store.record_finding(
                dataset_id=finding["dataset_id"],
                dataset_name=finding["dataset_name"],
                workspace=finding["workspace"],
                detected_at=finding["detected_at"],
                cause_code=classification["cause_code"],
                component=finding["component"],
                operation=finding["operation"],
                error_code=finding["error_code"] or "",
                evidence_ref=finding["evidence_ref"],
                refresh_request_id=finding.get("refresh_request_id"),
                error_message=finding.get("error_message"),
                probe_summary_json=probe_summary_json,
                diagnosis_md=diagnosis_md,
                last_refresh_time=finding.get("last_refresh_time"),
                age_hours=finding.get("age_hours"),
                schedule_summary=finding.get("schedule_summary"),
            )
            finding["case_id"] = result["case_id"]
            staging = stage_fix(self.config, finding)
            recorded.append(
                {
                    "case_id": result["case_id"],
                    "revision": result["revision"],
                    "created": result["created"],
                    "dataset_id": finding["dataset_id"],
                    "dataset_name": finding["dataset_name"],
                    "cause_code": classification["cause_code"],
                    "resolution_code": classification["resolution_code"],
                    "severity": classification["severity"],
                    "staging": staging,
                }
            )
        write_all_reports(self.config, store)

        kg_summary: dict[str, Any] | None = None
        kg_error: str | None = None
        if self.config.inventory_path.exists():
            try:
                from .kg_build import build_and_write
                from .incident_memory import graph_out_dir

                kg_summary = build_and_write(
                    self.config.inventory_path,
                    graph_out_dir(self.environ),
                    definitions_root=self.config.definitions_dir,
                )
            except Exception as exc:
                kg_error = str(exc)[:300]
                warnings.append(f"knowledge graph rebuild failed: {kg_error}")

        return {
            "status": "ok",
            "ran_at": now,
            "collect_detail": collect_detail,
            "probes_detail": probes_detail,
            "inventory_collected_at": inventory.get("collected_at"),
            "findings_count": len(findings),
            "new_cases": sum(1 for item in recorded if item["created"]),
            "updated_cases": sum(1 for item in recorded if not item["created"]),
            "incidents": recorded[:max_findings],
            "incidents_truncated": len(recorded) > max_findings,
            "kg": kg_summary,
            "kg_error": kg_error,
            "warnings": warnings,
        }


