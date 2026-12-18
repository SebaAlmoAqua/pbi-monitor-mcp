"""Markdown incident reports and index generation."""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..config import Config
from .fixer import scrub_secrets
from .store import IncidentStore, extract_predicted_cause, now_iso

_PREDICTED_RESOLUTION_RE = re.compile(r"Predicted resolution:\s*`([^`]+)`")
_PREDICTED_SEVERITY_RE = re.compile(r"Severity:\s*([A-Za-z]+)")
_PREDICTED_OWNER_RE = re.compile(r"Owner:\s*([A-Za-z]+)")


def build_diagnosis_markdown(classification: dict[str, Any]) -> str:
    """Stable diagnosis text stored in pbi_incident_details.diagnosis_md."""
    lines = [
        f"- Predicted cause: `{classification['cause_code']}`",
        f"- Predicted resolution: `{classification['resolution_code']}`",
        f"- Severity: {classification['severity']}",
        f"- Owner: {classification['owner']}",
        f"- Rule: `{classification['rule_id']}`",
        "",
        f"**{classification['title']}**",
        "",
        classification["explanation"],
        "",
        "Recommended fix steps:",
    ]
    for idx, step in enumerate(classification.get("fix_steps") or [], start=1):
        lines.append(f"{idx}. {step}")
    return "\n".join(lines)


def extract_predicted_resolution(diagnosis_md: str | None) -> str | None:
    if not diagnosis_md:
        return None
    match = _PREDICTED_RESOLUTION_RE.search(diagnosis_md)
    return match.group(1).strip() if match else None


def _parse_probe_json(raw: str | None) -> Any:
    if not raw:
        return None
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return raw


def _format_probe_evidence(raw: str | None) -> list[str]:
    parsed = _parse_probe_json(raw)
    lines: list[str] = []
    if parsed is None:
        return ["No upstream probe evidence recorded for this case."]
    if isinstance(parsed, list):
        for item in parsed:
            if not isinstance(item, dict):
                lines.append(f"- {scrub_secrets(item)}")
                continue
            lines.append(
                "- status={status}; target={target}; check={check}; error_class={error_class}; "
                "message={message}; evidence={evidence}".format(
                    status=item.get("status", "unknown"),
                    target=item.get("target") or item.get("model_table") or "unknown",
                    check=item.get("check") or "unknown",
                    error_class=item.get("error_class") or "none",
                    message=scrub_secrets(item.get("message") or ""),
                    evidence=scrub_secrets(item.get("evidence") or ""),
                )
            )
    elif isinstance(parsed, dict):
        # summary object may hold {"probes": [...], "notes": ...}
        probes = parsed.get("probes")
        if isinstance(probes, list):
            lines.extend(_format_probe_evidence(json.dumps(probes)))
        else:
            lines.append("```json")
            lines.append(json.dumps(parsed, indent=2, ensure_ascii=False))
            lines.append("```")
    else:
        lines.append(f"- {scrub_secrets(parsed)}")
    if not lines:
        lines.append("No upstream probe evidence recorded for this case.")
    return lines


def _escape_cell(value: Any) -> str:
    text = "" if value is None else str(value)
    return text.replace("|", "\\|").replace("\n", " ")


def render_incident_markdown(config: Config, case: dict[str, Any]) -> str:
    case_id = case["case_id"]
    revisions = case.get("revisions") or []
    details_rows = case.get("details") or []
    latest_rev = revisions[-1] if revisions else {}
    latest_det = details_rows[-1] if details_rows else {}
    first_det = details_rows[0] if details_rows else {}
    revision_by_number = {int(rev["revision"]): rev for rev in revisions}
    diagnosis_md = latest_det.get("diagnosis_md") or ""
    predicted_cause = extract_predicted_cause(diagnosis_md)
    predicted_resolution = extract_predicted_resolution(diagnosis_md)

    cause = latest_rev.get("cause_code") or predicted_cause or "unknown"
    resolution = latest_rev.get("resolution_code") or predicted_resolution or "unknown"
    status = latest_rev.get("status", "unknown")
    severity_match = _PREDICTED_SEVERITY_RE.search(diagnosis_md)
    owner_match = _PREDICTED_OWNER_RE.search(diagnosis_md)
    severity = severity_match.group(1) if severity_match else "unknown"
    owner = owner_match.group(1) if owner_match else "unknown"

    dataset_id = latest_det.get("dataset_id") or "unknown"
    dataset_name = latest_det.get("dataset_name") or dataset_id
    workspace = latest_det.get("workspace") or "unknown"
    detected_at = first_det.get("detected_at") or latest_det.get("detected_at") or "unknown"
    refresh_request_id = latest_det.get("refresh_request_id") or "n/a"
    error_message = latest_det.get("error_message")
    error_message_display = scrub_secrets(error_message) if error_message else "No refresh error recorded"
    last_refresh_time = latest_det.get("last_refresh_time")
    age_hours = latest_det.get("age_hours")
    if last_refresh_time:
        last_refresh_display = str(last_refresh_time)
        if age_hours is not None:
            last_refresh_display += f" ({age_hours}h ago)"
    else:
        last_refresh_display = "n/a"
    schedule_summary = latest_det.get("schedule_summary") or "n/a"
    evidence_ref = latest_rev.get("evidence_ref") or "n/a"
    error_code = latest_rev.get("error_code") or "n/a"

    fix_dir = config.fixes_dir / case_id
    staged_files: list[str] = []
    if fix_dir.exists():
        for path in sorted(fix_dir.rglob("*")):
            if path.is_file():
                staged_files.append(path.relative_to(config.root).as_posix())

    lines: list[str] = [
        f"# Incident `{case_id}`",
        "",
        "## Summary",
        f"- Dataset: {dataset_name} (`{dataset_id}`)",
        f"- Workspace: {workspace}",
        f"- Status: `{status}`",
        f"- Cause: `{cause}`",
        f"- Resolution: `{resolution}`",
        f"- Severity: {severity}",
        f"- Owner: {owner}",
        f"- Detected at: {detected_at}",
        f"- Latest revision: {latest_rev.get('revision', 'n/a')} (recorded {latest_rev.get('recorded_at', 'n/a')})",
        "",
        "## What Failed & When",
        f"- Detected at: {detected_at}",
        f"- Last refresh time: {scrub_secrets(last_refresh_display)}",
        f"- Schedule: {scrub_secrets(schedule_summary)}",
        f"- Refresh request ID: `{refresh_request_id}`",
        f"- Error code: `{scrub_secrets(error_code)}`",
        f"- Error message: {error_message_display}",
        f"- Evidence reference: `{evidence_ref}`",
        "",
        "## Upstream Probe Evidence",
        *_format_probe_evidence(latest_det.get("probe_summary_json")),
        "",
        "## Root Cause",
    ]
    if diagnosis_md:
        lines.append(diagnosis_md.strip())
    else:
        lines.append(f"- Cause code: `{cause}`")
        lines.append(f"- Resolution code: `{resolution}`")
    lines.extend(
        [
            "",
            "## Suggested/Applied Fix",
            f"- Resolution code: `{resolution}`",
        ]
    )
    fix_applied = latest_det.get("fix_applied")
    if fix_applied:
        lines.append(f"- Applied / verification notes: {scrub_secrets(fix_applied)}")
    else:
        lines.append("- Applied fix: not recorded yet (pending human resolution).")
    if staged_files:
        lines.append("- Staged safe-fix artifacts:")
        for rel in staged_files:
            lines.append(f"  - `{rel}`")
    else:
        lines.append("- No staged fix artifacts found under state/fixes yet.")
    lines.extend(["", "## Verification Status"])
    verified_at = latest_det.get("verified_at")
    if verified_at:
        lines.append(f"- Verified at: {verified_at}")
        lines.append("- Latest state: confirmed and verified healthy against current evidence.")
    elif status == "confirmed":
        lines.append("- Resolution confirmed by a human; not yet verified against live state.")
        lines.append(f"- Run: `python -m pbimon incidents verify {case_id}`")
    elif status == "rejected":
        lines.append("- Case was rejected by a human; no verification applies.")
    else:
        lines.append("- Pending: awaiting human confirmation or upstream remediation.")
        lines.append(f"- Resolve with: `python -m pbimon incidents resolve {case_id} --cause <cause_code> --resolution <resolution_code> --notes \"<what fixed it>\"`")
    lines.extend(
        [
            "",
            "## Append-Only Revision Timeline",
            "",
            "| Revision | Recorded At | Status | Cause | Resolution | Decided By | Evidence Ref | Fix / Verified |",
            "| --- | --- | --- | --- | --- | --- | --- | --- |",
        ]
    )
    for rev in revisions:
        rev_num = int(rev["revision"])
        details = next((d for d in details_rows if int(d["revision"]) == rev_num), {})
        rev_cause = rev.get("cause_code") or extract_predicted_cause(details.get("diagnosis_md")) or ""
        rev_resolution = rev.get("resolution_code") or extract_predicted_resolution(
            details.get("diagnosis_md")
        ) or ""
        fix_note = details.get("fix_applied") or ""
        if details.get("verified_at"):
            fix_note = f"{fix_note} (verified {details['verified_at']})".strip()
        lines.append(
            "| "
            + " | ".join(
                [
                    _escape_cell(rev_num),
                    _escape_cell(rev.get("recorded_at")),
                    _escape_cell(rev.get("status")),
                    _escape_cell(rev_cause),
                    _escape_cell(rev_resolution),
                    _escape_cell(rev.get("decided_by") or ""),
                    _escape_cell(rev.get("evidence_ref")),
                    _escape_cell(fix_note),
                ]
            )
            + " |"
        )
    if not revisions:
        lines.append("| - | - | - | - | - | - | - | - |")
    lines.extend(
        [
            "",
            f"_Append-only store: `{config.db_path.relative_to(config.root).as_posix() if config.db_path.is_relative_to(config.root) else config.db_path}`. Revisions are immutable._",
            "",
        ]
    )
    return "\n".join(lines)


def write_incident_report(config: Config, store: IncidentStore, case_id: str) -> Path:
    case = store.get_case(case_id)
    if case is None:
        raise KeyError(f"case not found: {case_id}")
    config.incidents_dir.mkdir(parents=True, exist_ok=True)
    path = config.incidents_dir / f"{case_id}.md"
    path.write_text(render_incident_markdown(config, case), encoding="utf-8")
    return path


def write_index(config: Config, store: IncidentStore) -> Path:
    config.incidents_dir.mkdir(parents=True, exist_ok=True)
    cases = store.list_cases()
    counts = {"pending": 0, "confirmed": 0, "rejected": 0}
    for case in cases:
        counts[case["status"]] = counts.get(case["status"], 0) + 1
    lines = [
        "# PBI Incident Index",
        "",
        f"- Generated at: {now_iso()}",
        f"- Monitored account: `{config.account}`",
        f"- Total cases: {len(cases)} (pending: {counts.get('pending', 0)}, confirmed: {counts.get('confirmed', 0)}, rejected: {counts.get('rejected', 0)})",
        "",
        "| Case | Dataset | Workspace | Status | Cause | Resolution | Detected | Latest Revision | Verified |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for case in sorted(cases, key=lambda c: (c.get("recorded_at") or "", c["case_id"]), reverse=True):
        cause = case.get("cause_code") or case.get("predicted_cause_code") or ""
        resolution = case.get("resolution_code") or extract_predicted_resolution(
            case.get("diagnosis_md")
        ) or ""
        lines.append(
            "| "
            + " | ".join(
                [
                    f"[{case['case_id']}]({case['case_id']}.md)",
                    _escape_cell(case.get("dataset_name") or case.get("dataset_id") or ""),
                    _escape_cell(case.get("workspace") or ""),
                    _escape_cell(case.get("status")),
                    _escape_cell(cause),
                    _escape_cell(resolution),
                    _escape_cell(case.get("detected_at") or ""),
                    _escape_cell(case.get("revision")),
                    _escape_cell(case.get("verified_at") or "no"),
                ]
            )
            + " |"
        )
    if not cases:
        lines.append("| - | - | - | - | - | - | - | - | - |")
    lines.extend(["", f"_Append-only store: `state/incidents.db`. Reports are regenerated from the store._", ""])
    path = config.incidents_dir / "INDEX.md"
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def write_all_reports(config: Config, store: IncidentStore) -> list[Path]:
    paths: list[Path] = []
    for case in store.list_cases():
        paths.append(write_incident_report(config, store, case["case_id"]))
    paths.append(write_index(config, store))
    return paths
