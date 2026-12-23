"""CLI entry point for pbimon.

Commands:
    python -m pbimon run [--dry-run] [--fixture-inventory PATH] [--fixture-probes-dir PATH]
                         [--workspace VALUE] [--skip-collect] [--skip-probes]
    python -m pbimon status
    python -m pbimon incidents list [--status pending|confirmed|rejected|all]
    python -m pbimon incidents show <case_id>
    python -m pbimon incidents resolve <case_id> --cause CODE --resolution CODE --notes "..."
    python -m pbimon incidents verify <case_id>
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

from . import __version__
from .config import Config
from .incidents.classify import classify_issue, classify_probe_result
from .incidents.detect import Issue, detect_inventory, parse_timestamp
from .incidents.fixer import stage_fix
from .incidents.report import (
    build_diagnosis_markdown,
    render_incident_markdown,
    write_all_reports,
    write_incident_report,
    write_index,
)
from .incidents.store import IncidentStore, now_iso

_SNAKE_RE = re.compile(r"^[a-z][a-z0-9_]*$")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _load_probes_dir(probes_dir: Path | None) -> dict[str, dict[str, Any]]:
    """Load probe JSON files keyed by dataset_id."""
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
    # Also index by result-level dataset_id when present.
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


def _module_available(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def reconfigure_stdio() -> None:
    """Force UTF-8 console output on Windows and other non-UTF-8 terminals."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def _run_external(cmd: list[str], cwd: Path, timeout: int = 300) -> tuple[bool, str]:
    env = {**os.environ, "PYTHONUTF8": "1"}
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc)
    output = (proc.stdout or "").strip()
    error = (proc.stderr or "").strip()
    if proc.returncode != 0:
        return False, error or output or f"exit code {proc.returncode}"
    return True, output


def _collect_inventory(config: Config, dry_run: bool) -> tuple[dict[str, Any] | None, str]:
    if not _module_available("pbi_monitor_reader.fabric"):
        return None, "pbi_monitor_reader.fabric module unavailable"
    if dry_run:
        return None, "dry-run skips collection"
    cmd = [
        sys.executable,
        "-m",
        "pbi_monitor_reader.fabric",
        "collect",
        "--out",
        str(config.inventory_path),
        "--account",
        config.account,
        "--fab-cmd",
        config.fab_cmd,
    ]
    ok, detail = _run_external(cmd, config.root)
    if not ok:
        return None, f"fabric collector failed: {detail}"
    if not config.inventory_path.exists():
        return None, "fabric collector did not write inventory"
    return _read_json(config.inventory_path), "collected"


def _matches_workspace(dataset: dict[str, Any], workspace: str | None) -> bool:
    if not workspace:
        return True
    needle = workspace.strip().lower()
    return (
        str(dataset.get("workspace_id", "")).strip().lower() == needle
        or str(dataset.get("workspace_name", "")).strip().lower() == needle
    )


def _collect_probes(
    config: Config,
    inventory: dict[str, Any],
    *,
    inventory_path: Path,
    workspace: str | None = None,
    probe_all: bool = False,
    now: str | None = None,
) -> tuple[bool, str]:
    if not _module_available("pbi_monitor_reader.probes"):
        return False, "pbi_monitor_reader.probes module unavailable"
    config.probes_dir.mkdir(parents=True, exist_ok=True)
    flagged_ids: set[str] | None = None
    if not probe_all:
        issues = detect_inventory(
            inventory,
            stale_hours=config.stale_hours,
            workspace=workspace,
            now=now or now_iso(),
        )
        flagged_ids = {issue.dataset_id for issue in issues}
    cache_dir = config.state_dir / "cache"
    failures: list[str] = []
    attempted = 0
    succeeded = 0
    for dataset in inventory.get("datasets") or []:
        if not isinstance(dataset, dict) or dataset.get("is_refreshable") is False:
            continue
        if not _matches_workspace(dataset, workspace):
            continue
        dataset_id = str(dataset.get("dataset_id") or "")
        if not dataset_id:
            continue
        if flagged_ids is not None and dataset_id not in flagged_ids:
            continue
        attempted += 1
        cmd = [
            sys.executable,
            "-X",
            "utf8",
            "-m",
            "pbi_monitor_reader.probes",
            "--inventory",
            str(inventory_path),
            "--dataset",
            dataset_id,
            "--out-dir",
            str(config.probes_dir),
            "--cache-dir",
            str(cache_dir),
        ]
        ok, detail = _run_external(cmd, config.root, timeout=300)
        if ok:
            succeeded += 1
        else:
            failures.append(f"{dataset_id}: {detail}")
    if not attempted:
        return True, "no flagged refreshable datasets to probe"
    if failures and succeeded == 0:
        return False, f"all {len(failures)} probe run(s) failed: " + "; ".join(failures[:3])
    if failures:
        return True, f"probed {succeeded}/{attempted} dataset(s); failed: " + "; ".join(failures[:3])
    return True, f"probed {succeeded} dataset(s)"


def _isolate_dry_run(config: Config, state_dir_arg: str | None) -> Config:
    """Redirect dry-run writes to an isolated state subtree."""
    if state_dir_arg:
        dry_root = Path(state_dir_arg).expanduser()
        if not dry_root.is_absolute():
            dry_root = (config.root / dry_root).resolve()
    else:
        dry_root = (config.state_dir / "dry_run").resolve()
    return replace(
        config,
        state_dir=dry_root,
        incidents_dir=dry_root / "incidents",
        fixes_dir=dry_root / "fixes",
        db_path=dry_root / "incidents.db",
        probes_dir=dry_root / "probes",
    )


# ---------------------------------------------------------------------------
# Finding assembly
# ---------------------------------------------------------------------------


def _schedule_summary(schedule: Any) -> str:
    if not isinstance(schedule, dict) or not schedule:
        return "unknown"
    enabled = schedule.get("enabled")
    parts = [f"enabled={enabled}"]
    days = schedule.get("days") or []
    times = schedule.get("times") or []
    timezone = schedule.get("timezone")
    if days:
        parts.append("days=" + ",".join(str(day) for day in days))
    if times:
        parts.append("times=" + ",".join(str(t) for t in times))
    if timezone:
        parts.append(f"timezone={timezone}")
    return "; ".join(parts)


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


def _append_unique_probe(target: list[dict[str, Any]], item: dict[str, Any]) -> None:
    key = (
        item.get("target"),
        item.get("check"),
        item.get("status"),
        item.get("error_class"),
        item.get("message"),
    )
    for existing in target:
        existing_key = (
            existing.get("target"),
            existing.get("check"),
            existing.get("status"),
            existing.get("error_class"),
            existing.get("message"),
        )
        if existing_key == key:
            return
    target.append(item)


def build_findings(
    inventory: dict[str, Any],
    probes_by_dataset: dict[str, dict[str, Any]],
    *,
    config: Config,
    workspace: str | None,
    now: str,
) -> list[dict[str, Any]]:
    issues = detect_inventory(inventory, stale_hours=config.stale_hours, workspace=workspace, now=now)
    findings: dict[tuple[str, str], dict[str, Any]] = {}
    order: list[tuple[str, str]] = []

    allowed_ids: set[str] | None = None
    if workspace:
        allowed_ids = {
            str(ds.get("dataset_id"))
            for ds in inventory.get("datasets") or []
            if isinstance(ds, dict)
            and (
                str(ds.get("workspace_id", "")).strip().lower() == workspace.strip().lower()
                or str(ds.get("workspace_name", "")).strip().lower() == workspace.strip().lower()
            )
        }

    def dataset_probe_context(dataset_id: str) -> list[dict[str, Any]]:
        data = probes_by_dataset.get(dataset_id)
        failing = _failing_probe_results(data)
        if failing:
            return [dict(item) for item in failing]
        return []

    for issue in issues:
        classification = classify_issue(issue)
        key = (issue.dataset_id, classification["cause_code"])
        new_probe_context = dataset_probe_context(issue.dataset_id)
        issue_details = issue.details if isinstance(issue.details, dict) else {}
        issue_age = issue_details.get("age_hours")
        if issue_age is None:
            issue_age = _age_hours(issue.last_refresh_time, now)
        schedule_summary = _schedule_summary(issue.schedule)
        if key in findings:
            finding = findings[key]
            if not finding.get("error_message") and issue.error_message:
                finding["error_message"] = issue.error_message
                finding["error_raw"] = issue.error_raw
            if not finding.get("error_code") and issue.error_code:
                finding["error_code"] = issue.error_code
            if not finding.get("refresh_request_id") and issue.refresh_request_id:
                finding["refresh_request_id"] = issue.refresh_request_id
            if not finding.get("last_refresh_time") and issue.last_refresh_time:
                finding["last_refresh_time"] = issue.last_refresh_time
            if finding.get("age_hours") is None and issue_age is not None:
                finding["age_hours"] = issue_age
            if not finding.get("schedule_summary") and schedule_summary:
                finding["schedule_summary"] = schedule_summary
            for probe in new_probe_context:
                _append_unique_probe(finding["probes"], probe)
            continue
        findings[key] = {
            "dataset_id": issue.dataset_id,
            "dataset_name": issue.dataset_name,
            "workspace": issue.workspace_name or issue.workspace_id,
            "workspace_id": issue.workspace_id,
            "workspace_name": issue.workspace_name,
            "detected_at": issue.detected_at,
            "classification": classification,
            "sources": issue.sources,
            "definition_path": issue.definition_path,
            "error_code": issue.error_code or "",
            "error_message": issue.error_message,
            "error_raw": issue.error_raw,
            "refresh_request_id": issue.refresh_request_id,
            "last_refresh_time": issue.last_refresh_time,
            "age_hours": issue_age,
            "schedule_summary": schedule_summary,
            "component": "dataset",
            "operation": f"refresh:{issue.kind}",
            "evidence_ref": (
                f"{config.inventory_path.name}:{issue.dataset_id}:"
                f"{issue.refresh_request_id or issue.kind}"
            ),
            "probes": new_probe_context,
        }
        order.append(key)

    for dataset_id, probe_data in probes_by_dataset.items():
        if allowed_ids is not None and dataset_id not in allowed_ids:
            continue
        dataset_name = str(probe_data.get("dataset_name") or dataset_id)
        probed_at = str(probe_data.get("probed_at") or now)
        dataset_meta = next(
            (
                ds
                for ds in inventory.get("datasets") or []
                if isinstance(ds, dict) and str(ds.get("dataset_id")) == dataset_id
            ),
            {},
        )
        workspace_name = str(dataset_meta.get("workspace_name") or dataset_meta.get("workspace_id") or "")
        sources = dataset_meta.get("sources") or []
        definition_path = dataset_meta.get("definition_path")
        last_refresh = dataset_meta.get("last_refresh")
        last_refresh = last_refresh if isinstance(last_refresh, dict) else {}
        probe_last_time = last_refresh.get("end") or last_refresh.get("start")
        probe_schedule = dataset_meta.get("schedule")
        for result in _failing_probe_results(probe_data):
            classification = classify_probe_result(result)
            key = (dataset_id, classification["cause_code"])
            if key in findings:
                existing = findings[key]
                _append_unique_probe(existing["probes"], dict(result))
                continue
            target = result.get("target") or result.get("model_table") or "unknown-target"
            check = result.get("check") or "probe"
            findings[key] = {
                "dataset_id": dataset_id,
                "dataset_name": dataset_name,
                "workspace": workspace_name,
                "workspace_id": str(dataset_meta.get("workspace_id") or ""),
                "workspace_name": workspace_name,
                "detected_at": probed_at,
                "classification": classification,
                "sources": sources if isinstance(sources, list) else [],
                "definition_path": str(definition_path) if definition_path else None,
                "error_code": str(result.get("error_class") or "probe_failure"),
                "error_message": str(result.get("message") or ""),
                "error_raw": None,
                "refresh_request_id": None,
                "last_refresh_time": str(probe_last_time) if probe_last_time else None,
                "age_hours": _age_hours(probe_last_time, now),
                "schedule_summary": _schedule_summary(probe_schedule),
                "component": "upstream_source",
                "operation": f"probe:{check}",
                "evidence_ref": f"probe:{dataset_id}:{target}:{check}",
                "probes": [dict(result)],
            }
            order.append(key)

    return [findings[key] for key in order]


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def _parse_now_arg(raw: str | None) -> str | None:
    """Resolve --now (ISO-8601) to a normalized UTC timestamp; None when invalid."""
    if raw is None:
        return now_iso()
    parsed = parse_timestamp(raw)
    if parsed is None:
        return None
    return parsed.isoformat().replace("+00:00", "Z")


def cmd_run(args: argparse.Namespace) -> int:
    now = _parse_now_arg(getattr(args, "now", None))
    if now is None:
        print(f"Error: --now must be an ISO-8601 timestamp (got {args.now!r}).", file=sys.stderr)
        return 2
    config = Config.load()
    dry_run = bool(args.dry_run)
    if dry_run:
        config = _isolate_dry_run(config, getattr(args, "state_dir", None))
    inventory_path: Path
    inventory: dict[str, Any] | None = None
    inventory_source = ""

    if args.fixture_inventory:
        inventory_path = Path(args.fixture_inventory).expanduser()
        if not inventory_path.is_absolute():
            inventory_path = (config.root / inventory_path).resolve()
        if not inventory_path.exists():
            print(f"Error: fixture inventory not found: {inventory_path}", file=sys.stderr)
            return 2
        inventory = _read_json(inventory_path)
        inventory_source = f"fixture ({inventory_path})"
    else:
        inventory_path = config.inventory_path
        need_collect = (not args.skip_collect) and (not dry_run)
        if need_collect:
            collected, detail = _collect_inventory(config, dry_run)
            if collected is not None:
                inventory = collected
                inventory_source = "collected"
            else:
                print(f"Warning: {detail}", file=sys.stderr)
        if inventory is None:
            if not inventory_path.exists():
                print(
                    f"Error: inventory not found at {inventory_path}. "
                    "Run collection first or pass --fixture-inventory.",
                    file=sys.stderr,
                )
                return 2
            inventory = _read_json(inventory_path)
            inventory_source = str(inventory_path)

    if not isinstance(inventory, dict):
        print("Error: inventory JSON must be an object.", file=sys.stderr)
        return 2

    # Probes
    probe_warning: str | None = None
    if args.fixture_probes_dir:
        probes_dir = Path(args.fixture_probes_dir).expanduser()
        if not probes_dir.is_absolute():
            probes_dir = (config.root / probes_dir).resolve()
        probes_by_dataset = _load_probes_dir(probes_dir)
        probes_source = f"fixture ({probes_dir})"
    else:
        probes_dir = config.probes_dir
        if not dry_run and not args.skip_probes:
            ok, detail = _collect_probes(
                config,
                inventory,
                inventory_path=inventory_path,
                workspace=args.workspace,
                probe_all=bool(getattr(args, "probe_all", False)),
                now=now,
            )
            if not ok or "failed:" in detail:
                probe_warning = detail
            print(f"- Probe collection: {detail}")
        probes_by_dataset = _load_probes_dir(probes_dir)
        probes_source = str(probes_dir)

    findings = build_findings(
        inventory,
        probes_by_dataset,
        config=config,
        workspace=args.workspace,
        now=now,
    )

    store = IncidentStore(config.db_path)
    recorded: list[dict[str, Any]] = []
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
        staging = stage_fix(config, finding)
        result["dataset_name"] = finding["dataset_name"]
        result["cause_code"] = classification["cause_code"]
        result["classification"] = classification
        result["staging"] = staging
        recorded.append(result)

    report_paths = write_all_reports(config, store)
    index_path = config.incidents_dir / "INDEX.md"

    datasets = [ds for ds in inventory.get("datasets") or [] if isinstance(ds, dict)]
    new_cases = sum(1 for item in recorded if item["created"])
    updated_cases = len(recorded) - new_cases

    print(f"PBI Monitor run ({'dry-run' if dry_run else 'live'})")
    print(f"- Inventory: {inventory_source} ({len(datasets)} datasets, account={inventory.get('account') or config.account})")
    print(f"- Probes: {probes_source} ({len(probes_by_dataset)} dataset files)")
    if probe_warning:
        print(f"- Probe warning: {probe_warning}")
    if dry_run:
        print("- Dry-run: external collection/probes skipped; local reports and incident records generated.")
    print(f"- Findings: {len(findings)} (new cases: {new_cases}, appended revisions: {updated_cases})")
    for item in recorded:
        staging = item["staging"]
        staged = staging.get("remediation_md") if isinstance(staging, dict) else None
        print(
            f"  - {item['case_id']} rev {item['revision']} "
            f"[{'new' if item['created'] else 'update'}] {item['classification']['cause_code']} "
            f"-> {item['classification']['resolution_code']}"
        )
        if staged:
            print(f"      staged: {staged}")
    if not recorded:
        print("  - No incidents detected.")
    print(f"- Reports: {index_path}")
    for path in report_paths:
        if path.name != "INDEX.md":
            print(f"  - {path}")
    print(f"- DB: {config.db_path}")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    config = Config.load()
    inventory_present = config.inventory_path.exists()
    datasets = 0
    collected_at = None
    inventory_account = None
    inventory_error = None
    if inventory_present:
        try:
            inventory = _read_json(config.inventory_path)
            datasets_list = inventory.get("datasets") or []
            datasets = len(datasets_list) if isinstance(datasets_list, list) else 0
            collected_at = inventory.get("collected_at")
            inventory_account = inventory.get("account")
        except (OSError, ValueError) as exc:
            inventory_error = str(exc)
    counts = IncidentStore(config.db_path).counts() if config.db_path.exists() else None
    if getattr(args, "format", "text") == "json":
        total = sum(counts.values()) if counts else 0
        payload = {
            "root": str(config.root),
            "account": config.account,
            "inventory_path": str(config.inventory_path),
            "inventory_present": inventory_present,
            "collected_at": collected_at,
            "inventory_account": inventory_account,
            "datasets": datasets,
            "inventory_error": inventory_error,
            "probes_dir": str(config.probes_dir),
            "probes_dir_present": config.probes_dir.exists(),
            "incidents_dir": str(config.incidents_dir),
            "fixes_dir": str(config.fixes_dir),
            "db_path": str(config.db_path),
            "db_present": config.db_path.exists(),
            "stale_hours": config.stale_hours,
            "cases": {
                "pending": (counts or {}).get("pending", 0),
                "confirmed": (counts or {}).get("confirmed", 0),
                "rejected": (counts or {}).get("rejected", 0),
                "total": total,
            },
        }
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0
    print("PBI Monitor status")
    print(f"- Root: {config.root}")
    print(f"- Account: {config.account}")
    print(
        f"- Inventory: {config.inventory_path} "
        f"({'present' if inventory_present else 'missing'})"
    )
    if inventory_present:
        if inventory_error is not None:
            print(f"  - unreadable inventory: {inventory_error}")
        else:
            print(
                f"  - collected_at={collected_at} datasets={datasets} "
                f"account={inventory_account}"
            )
    print(f"- Probes dir: {config.probes_dir} ({'present' if config.probes_dir.exists() else 'missing'})")
    print(f"- Incidents dir: {config.incidents_dir}")
    print(f"- Fix staging dir: {config.fixes_dir}")
    print(f"- DB: {config.db_path} ({'present' if config.db_path.exists() else 'missing'})")
    print(f"- Staleness threshold: {config.stale_hours}h")
    if counts is not None:
        print(
            f"- Cases: pending={counts.get('pending', 0)} confirmed={counts.get('confirmed', 0)} "
            f"rejected={counts.get('rejected', 0)} total={sum(counts.values())}"
        )
    else:
        print("- Cases: none (database not initialized)")
    return 0


def cmd_incidents_list(args: argparse.Namespace) -> int:
    config = Config.load()
    store = IncidentStore(config.db_path)
    status = args.status or "all"
    cases = store.list_cases(status)
    if getattr(args, "format", "text") == "json":
        print(
            json.dumps(
                {"status": status, "count": len(cases), "cases": cases},
                indent=2,
                ensure_ascii=False,
            )
        )
        return 0
    if not cases:
        print(f"No incidents found (status={status}).")
        return 0
    print(f"{'CASE ID':<64} {'STATUS':<10} {'CAUSE':<28} {'DATASET':<28} {'REV':<4} UPDATED")
    for case in cases:
        cause = case.get("predicted_cause_code") or case.get("cause_code") or "unknown"
        print(
            f"{case['case_id']:<64} {case['status']:<10} {cause:<28} "
            f"{str(case.get('dataset_name') or '')[:27]:<28} {case['revision']:<4} {case.get('recorded_at')}"
        )
    return 0


def cmd_incidents_show(args: argparse.Namespace) -> int:
    config = Config.load()
    store = IncidentStore(config.db_path)
    case = store.get_case(args.case_id)
    if case is None:
        print(f"Error: case not found: {args.case_id}", file=sys.stderr)
        return 1
    print(render_incident_markdown(config, case), end="")
    return 0


def _validate_code(label: str, value: str) -> str | None:
    if not value or not _SNAKE_RE.match(value):
        return f"Error: --{label} must be snake_case (got {value!r})."
    return None


def cmd_incidents_resolve(args: argparse.Namespace) -> int:
    config = Config.load()
    for label, value in (("cause", args.cause), ("resolution", args.resolution)):
        err = _validate_code(label, value)
        if err:
            print(err, file=sys.stderr)
            return 2
    store = IncidentStore(config.db_path)
    try:
        result = store.resolve(
            args.case_id,
            cause_code=args.cause,
            resolution_code=args.resolution,
            notes=args.notes,
        )
    except KeyError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    report_path = write_incident_report(config, store, args.case_id)
    write_index(config, store)
    print(
        f"Resolved {args.case_id} at revision {result['revision']} "
        f"(cause={args.cause}, resolution={args.resolution}, decided_by=human)."
    )
    print(f"- Report: {report_path}")
    return 0


def _dataset_health(
    config: Config,
    dataset_id: str,
    dataset_name: str,
    *,
    inventory: dict[str, Any],
    probes_by_dataset: dict[str, dict[str, Any]],
    now: str,
) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    datasets = [
        ds
        for ds in inventory.get("datasets") or []
        if isinstance(ds, dict) and str(ds.get("dataset_id")) == dataset_id
    ]
    if not datasets:
        return False, [f"dataset {dataset_id} not found in inventory"]
    dataset = datasets[0]
    if dataset.get("is_refreshable") is False:
        reasons.append("dataset is not refreshable")
    issues = detect_inventory(
        {"datasets": [dataset]},
        stale_hours=config.stale_hours,
        now=now,
    )
    for issue in issues:
        reasons.append(f"refresh issue: {issue.kind} ({issue.error_message or issue.error_code or 'no detail'})")
    probe_data = probes_by_dataset.get(dataset_id) or probes_by_dataset.get(dataset_name)
    if probe_data:
        for item in probe_data.get("results") or []:
            if not isinstance(item, dict):
                continue
            status = str(item.get("status") or "").strip().lower()
            if status in {"fail", "warn"}:
                reasons.append(
                    f"probe {status}: {item.get('check')} on {item.get('target')} "
                    f"({item.get('error_class') or item.get('message') or 'no detail'})"
                )
    return (len(reasons) == 0), reasons


def cmd_incidents_verify(args: argparse.Namespace) -> int:
    now = _parse_now_arg(getattr(args, "now", None))
    if now is None:
        print(f"Error: --now must be an ISO-8601 timestamp (got {args.now!r}).", file=sys.stderr)
        return 2
    config = Config.load()
    store = IncidentStore(config.db_path)
    case = store.get_case(args.case_id)
    if case is None:
        print(f"Error: case not found: {args.case_id}", file=sys.stderr)
        return 1
    latest_rev = case["revisions"][-1]
    latest_det = case["details"][-1]
    status = latest_rev["status"]
    if status == "pending":
        print(f"Case {args.case_id} is still pending; resolve it first.", file=sys.stderr)
        return 1
    if status == "rejected":
        print(f"Case {args.case_id} was rejected; verification does not apply.", file=sys.stderr)
        return 1

    if args.fixture_inventory:
        inventory_path = Path(args.fixture_inventory).expanduser()
        if not inventory_path.is_absolute():
            inventory_path = (config.root / inventory_path).resolve()
    else:
        inventory_path = config.inventory_path
    if not inventory_path.exists():
        print(
            f"Error: inventory not found at {inventory_path}; cannot verify live state.",
            file=sys.stderr,
        )
        return 1
    inventory = _read_json(inventory_path)

    if args.fixture_probes_dir:
        probes_dir = Path(args.fixture_probes_dir).expanduser()
        if not probes_dir.is_absolute():
            probes_dir = (config.root / probes_dir).resolve()
    else:
        probes_dir = config.probes_dir
    probes_by_dataset = _load_probes_dir(probes_dir)

    dataset_id = str(latest_det.get("dataset_id") or "")
    dataset_name = str(latest_det.get("dataset_name") or dataset_id)
    healthy, reasons = _dataset_health(
        config,
        dataset_id,
        dataset_name,
        inventory=inventory,
        probes_by_dataset=probes_by_dataset,
        now=now,
    )
    if not healthy:
        print(f"NOT VERIFIED: {args.case_id} still has unhealthy signals:")
        for reason in reasons:
            print(f"- {reason}")
        return 1

    probe_data = probes_by_dataset.get(dataset_id) or probes_by_dataset.get(dataset_name) or {}
    probe_results = probe_data.get("results") if isinstance(probe_data, dict) else None
    result = store.append_verification(
        args.case_id,
        notes=f"dataset healthy at {now}",
        probe_summary_json=json.dumps(probe_results or [], ensure_ascii=False),
    )
    report_path = write_incident_report(config, store, args.case_id)
    write_index(config, store)
    print(
        f"VERIFIED: {args.case_id} healthy at revision {result['revision']} "
        f"(verified_at={result['verified_at']})."
    )
    print(f"- Report: {report_path}")
    return 0


# ---------------------------------------------------------------------------
# Argument parser
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pbi-monitor", description="PBI refresh monitor and incident log"
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"pbi-monitor-reader {__version__}",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    run_parser = sub.add_parser("run", help="Collect, detect, classify, record, stage fixes, and report")
    run_parser.add_argument("--dry-run", action="store_true", help="Skip external collection/probes; use local fixtures")
    run_parser.add_argument("--fixture-inventory", help="Path to a fixture fabric_inventory.json")
    run_parser.add_argument("--fixture-probes-dir", help="Path to a fixture probes directory")
    run_parser.add_argument("--workspace", help="Filter to workspace id or name")
    run_parser.add_argument("--skip-collect", action="store_true", help="Do not run fabric collection")
    run_parser.add_argument("--skip-probes", action="store_true", help="Do not run upstream probes")
    run_parser.add_argument(
        "--probe-all",
        action="store_true",
        help="Probe all refreshable datasets instead of only those flagged by detection",
    )
    run_parser.add_argument(
        "--now",
        help="Override current UTC time (ISO-8601) for deterministic staleness checks",
    )
    run_parser.add_argument(
        "--state-dir",
        help="Isolated state directory for --dry-run (default: <state>/dry_run)",
    )
    run_parser.set_defaults(func=cmd_run)

    status_parser = sub.add_parser("status", help="Show configuration, inventory, and incident counts")
    status_parser.add_argument("--format", choices=["text", "json"], default="text")
    status_parser.set_defaults(func=cmd_status)

    incidents_parser = sub.add_parser("incidents", help="Inspect and resolve incidents")
    inc_sub = incidents_parser.add_subparsers(dest="incidents_command", required=True)

    list_parser = inc_sub.add_parser("list", help="List incident cases")
    list_parser.add_argument(
        "--status",
        choices=["pending", "confirmed", "rejected", "all"],
        default="all",
    )
    list_parser.add_argument("--format", choices=["text", "json"], default="text")
    list_parser.set_defaults(func=cmd_incidents_list)

    show_parser = inc_sub.add_parser("show", help="Show one incident report")
    show_parser.add_argument("case_id")
    show_parser.set_defaults(func=cmd_incidents_show)

    resolve_parser = inc_sub.add_parser("resolve", help="Append a human-confirmed resolution")
    resolve_parser.add_argument("case_id")
    resolve_parser.add_argument("--cause", required=True)
    resolve_parser.add_argument("--resolution", required=True)
    resolve_parser.add_argument("--notes", required=True)
    resolve_parser.set_defaults(func=cmd_incidents_resolve)

    verify_parser = inc_sub.add_parser("verify", help="Verify a confirmed case against current state")
    verify_parser.add_argument("case_id")
    verify_parser.add_argument("--fixture-inventory", help="Optional inventory override for verification")
    verify_parser.add_argument("--fixture-probes-dir", help="Optional probes directory override")
    verify_parser.add_argument(
        "--now",
        help="Override current UTC time (ISO-8601) for deterministic staleness checks",
    )
    verify_parser.set_defaults(func=cmd_incidents_verify)

    return parser


def main(argv: list[str] | None = None) -> int:
    reconfigure_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
