"""End-to-end CLI tests for pbimon run/list/show/resolve/verify/status."""

from __future__ import annotations

import contextlib
import io
import json
import os
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).parent))

from test_incidents_fixtures import NOW, write_fixtures  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from pbi_monitor_reader.__main__ import main as pbimon_main  # noqa: E402

REQUIRED_HEADINGS = [
    "## Summary",
    "## What Failed & When",
    "## Upstream Probe Evidence",
    "## Root Cause",
    "## Suggested/Applied Fix",
    "## Verification Status",
    "## Append-Only Revision Timeline",
]

EXPECTED_CASE_IDS = {
    "ds-failed-excel": "pbi_20261218_panol-turnos_source_column_missing",
    "ds-failed-type": "pbi_20261218_rendimientos_data_format_error",
    "ds-cred": "pbi_20261218_ingreso-mmpp_credentials_expired",
    "ds-firewall": "pbi_20261218_panol-programado_query_folding_firewall",
    "ds-stale-synapse": "pbi_20261218_reporte-ree-synapse_stale_refresh",
    "ds-schedule-disabled": "pbi_20261218_materiales-insumos_schedule_disabled",
    "ds-never": "pbi_20261218_nuevo-status_never_refreshed",
    "ds-probe-column": "pbi_20261218_degradaciones-filete_source_column_mismatch",
    "ds-probe-badvalues": "pbi_20261218_kit-empaque_source_bad_values",
}


def _run_cli(cwd: Path, *args: str, env: dict[str, str] | None = None) -> SimpleNamespace:
    """Run the CLI in-process to avoid Windows pytest handle issues."""
    previous = os.getcwd()
    previous_env: dict[str, str | None] = {}
    merged_env = {"PBIMON_ROOT": str(cwd), **(env or {})}
    for key in ("PBI_MONITOR_HOME", "PBI_MEMORY_DB", "PBI_GRAPH_DB"):
        previous_env[key] = os.environ.get(key)
        os.environ.pop(key, None)
    for key, value in merged_env.items():
        previous_env[key] = os.environ.get(key)
        os.environ[key] = value
    os.chdir(cwd)
    stdout = io.StringIO()
    stderr = io.StringIO()
    try:
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            try:
                code = pbimon_main(list(args))
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 1
    finally:
        os.chdir(previous)
        for key, value in previous_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
    return SimpleNamespace(returncode=code, stdout=stdout.getvalue(), stderr=stderr.getvalue())


def _dry_run_env(work: Path) -> dict[str, str]:
    dry = work / "state" / "dry_run"
    return {
        "PBIMON_ROOT": str(work),
        "PBIMON_STATE_DIR": str(dry),
        "PBIMON_INCIDENTS_DIR": str(dry / "incidents"),
        "PBIMON_FIXES_DIR": str(dry / "fixes"),
        "PBIMON_DB_PATH": str(dry / "incidents.db"),
        "PBIMON_PROBES_DIR": str(dry / "probes"),
    }


def test_dry_run_end_to_end_generates_incidents_fixes_and_workflows(tmp_path):
    fixture = write_fixtures(tmp_path / "fixtures")
    work = tmp_path / "work"
    work.mkdir()

    result = _run_cli(
        work,
        "run",
        "--dry-run",
        "--now",
        NOW,
        "--fixture-inventory",
        str(fixture["inventory_path"]),
        "--fixture-probes-dir",
        str(fixture["probes_dir"]),
    )
    assert result.returncode == 0, f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    assert "Findings: 9" in result.stdout
    assert "new cases: 9" in result.stdout

    dry_root = work / "state" / "dry_run"
    incidents_dir = dry_root / "incidents"
    index_path = incidents_dir / "INDEX.md"
    assert index_path.exists()
    # Dry-run must never touch production state or incidents paths.
    assert not (work / "state" / "incidents.db").exists()
    assert not (work / "incidents").exists()
    index_text = index_path.read_text(encoding="utf-8")
    report_files = {p.stem for p in incidents_dir.glob("pbi_*.md")}
    assert set(EXPECTED_CASE_IDS.values()) <= report_files
    assert len(report_files) == 9

    for dataset_id, case_id in EXPECTED_CASE_IDS.items():
        assert case_id in index_text, f"{case_id} missing from INDEX.md"
        report = (incidents_dir / f"{case_id}.md").read_text(encoding="utf-8")
        for heading in REQUIRED_HEADINGS:
            assert heading in report, f"{heading} missing in {case_id}.md"
        remediation = dry_root / "fixes" / case_id / "remediation.md"
        assert remediation.exists(), f"missing remediation for {dataset_id}"
        remediation_text = remediation.read_text(encoding="utf-8")
        assert case_id in remediation_text
        assert "Safe Fix Staging" in remediation_text

    stale_report = (incidents_dir / f"{EXPECTED_CASE_IDS['ds-stale-synapse']}.md").read_text(encoding="utf-8")
    assert "Last refresh time: 2026-12-15T06:00:00Z" in stale_report
    assert "h ago" in stale_report
    assert "Schedule: enabled=True" in stale_report
    assert "Error message: No refresh error recorded" in stale_report

    panol_id = EXPECTED_CASE_IDS["ds-failed-excel"]
    panol_remediation = (dry_root / "fixes" / panol_id / "remediation.md").read_text(encoding="utf-8")
    assert "Turnos" in panol_remediation
    assert "Owner: source" in panol_remediation
    panol_diff = (dry_root / "fixes" / panol_id / "proposed_patch.diff").read_text(encoding="utf-8")
    assert "pbimon proposal" in panol_diff
    assert (dry_root / "fixes" / panol_id / "tmdl_patch" / "tables" / "Turnos.tmdl").exists()

    type_id = EXPECTED_CASE_IDS["ds-failed-type"]
    type_diff = (dry_root / "fixes" / type_id / "proposed_patch.diff").read_text(encoding="utf-8")
    assert "type text" in type_diff
    type_tmdl = (dry_root / "fixes" / type_id / "tmdl_patch" / "tables" / "Rendimientos.tmdl").read_text(encoding="utf-8")
    assert '"Kilos", type text' in type_tmdl
    # Original definition file must remain untouched.
    original_tmdl = (tmp_path / "fixtures" / "definitions" / "rendimientos" / "tables" / "Rendimientos.tmdl").read_text(encoding="utf-8")
    assert '"Kilos", type any' in original_tmdl

    # Append-only DB received 9 pending cases.
    db_path = dry_root / "incidents.db"
    assert db_path.exists()
    conn = sqlite3.connect(str(db_path))
    try:
        rev_count = conn.execute("SELECT COUNT(*) FROM incident_case_revisions").fetchone()[0]
        statuses = {row[0] for row in conn.execute("SELECT status FROM incident_case_revisions")}
    finally:
        conn.close()
    assert rev_count == 9
    assert statuses == {"pending"}

    dry_env = _dry_run_env(work)

    # incidents list --status pending
    list_result = _run_cli(work, "incidents", "list", "--status", "pending", env=dry_env)
    assert list_result.returncode == 0, list_result.stderr
    assert panol_id in list_result.stdout
    assert "source_column_missing" in list_result.stdout
    assert "pending" in list_result.stdout

    # incidents show
    show_result = _run_cli(work, "incidents", "show", panol_id, env=dry_env)
    assert show_result.returncode == 0, show_result.stderr
    assert "## Append-Only Revision Timeline" in show_result.stdout
    assert panol_id in show_result.stdout

    # incidents resolve
    resolve_result = _run_cli(
        work,
        "incidents",
        "resolve",
        panol_id,
        "--cause",
        "source_column_missing",
        "--resolution",
        "align_model_and_source_columns",
        "--notes",
        "Restored Turno header in Turnos.xlsx and refresh completed.",
        env=dry_env,
    )
    assert resolve_result.returncode == 0, resolve_result.stderr
    assert "revision 2" in resolve_result.stdout

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        latest = conn.execute(
            "SELECT * FROM incident_case_revisions WHERE case_id = ? ORDER BY revision DESC LIMIT 1",
            (panol_id,),
        ).fetchone()
    finally:
        conn.close()
    assert latest["status"] == "confirmed"
    assert latest["cause_code"] == "source_column_missing"
    assert latest["resolution_code"] == "align_model_and_source_columns"
    assert latest["decided_by"] == "human"

    # incidents verify with a healthy inventory fixture
    healthy = json.loads(fixture["inventory_path"].read_text(encoding="utf-8"))
    for ds in healthy["datasets"]:
        if ds["dataset_id"] == "ds-failed-excel":
            ds["last_refresh"] = {
                "status": "Completed",
                "start": "2026-12-18T12:00:00Z",
                "end": "2026-12-18T12:05:00Z",
                "refresh_type": "Manual",
                "request_id": "req-fixed",
                "error_code": None,
                "error_message": None,
                "error_raw": None,
            }
    healthy_path = tmp_path / "healthy_inventory.json"
    healthy_path.write_text(json.dumps(healthy, indent=2, ensure_ascii=False), encoding="utf-8")

    verify_result = _run_cli(
        work,
        "incidents",
        "verify",
        panol_id,
        "--fixture-inventory",
        str(healthy_path),
        "--now",
        NOW,
        env=dry_env,
    )
    assert verify_result.returncode == 0, f"stdout:\n{verify_result.stdout}\nstderr:\n{verify_result.stderr}"
    assert "VERIFIED" in verify_result.stdout
    report_text = (incidents_dir / f"{panol_id}.md").read_text(encoding="utf-8")
    assert "Verified at:" in report_text

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        verified = conn.execute(
            "SELECT * FROM pbi_incident_details WHERE case_id = ? ORDER BY revision DESC LIMIT 1",
            (panol_id,),
        ).fetchone()
    finally:
        conn.close()
    assert verified["verified_at"] is not None

    # Verifying a still-pending case fails cleanly.
    pending_verify = _run_cli(work, "incidents", "verify", EXPECTED_CASE_IDS["ds-cred"], env=dry_env)
    assert pending_verify.returncode == 1
    assert "pending" in pending_verify.stderr.lower()

    # Status command works in the same isolated root.
    status_result = _run_cli(work, "status", env=dry_env)
    assert status_result.returncode == 0, status_result.stderr
    assert "PBI Monitor status" in status_result.stdout
    assert "pending=8" in status_result.stdout
    assert "confirmed=1" in status_result.stdout


def test_workspace_filter_and_pending_dedupe_across_runs(tmp_path):
    fixture = write_fixtures(tmp_path / "fixtures")
    work = tmp_path / "work"
    work.mkdir()

    first = _run_cli(
        work,
        "run",
        "--dry-run",
        "--now",
        NOW,
        "--fixture-inventory",
        str(fixture["inventory_path"]),
        "--fixture-probes-dir",
        str(fixture["probes_dir"]),
        "--workspace",
        "Reportes Planta",
    )
    assert first.returncode == 0, first.stderr
    assert "Findings: 3" in first.stdout
    assert "new cases: 3" in first.stdout
    assert "appended revisions: 0" in first.stdout

    second = _run_cli(
        work,
        "run",
        "--dry-run",
        "--now",
        NOW,
        "--fixture-inventory",
        str(fixture["inventory_path"]),
        "--fixture-probes-dir",
        str(fixture["probes_dir"]),
        "--workspace",
        "Reportes Planta",
    )
    assert second.returncode == 0, second.stderr
    assert "Findings: 3" in second.stdout
    assert "new cases: 0" in second.stdout
    assert "appended revisions: 3" in second.stdout

    conn = sqlite3.connect(str(work / "state" / "dry_run" / "incidents.db"))
    try:
        case_count = conn.execute("SELECT COUNT(DISTINCT case_id) FROM incident_case_revisions").fetchone()[0]
        max_rev = conn.execute("SELECT MAX(revision) FROM incident_case_revisions").fetchone()[0]
    finally:
        conn.close()
    assert case_count == 3
    assert max_rev == 2

    listed = _run_cli(work, "incidents", "list", env=_dry_run_env(work))
    assert listed.returncode == 0
    assert "pbi_20261218_reporte-ree-synapse_stale_refresh" in listed.stdout
    assert "pbi_20261218_materiales-insumos_schedule_disabled" in listed.stdout
    assert "pbi_20261218_nuevo-status_never_refreshed" in listed.stdout


def test_resolve_rejects_non_snake_case_and_unknown_case(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    bad = _run_cli(
        work,
        "incidents",
        "resolve",
        "pbi_x",
        "--cause",
        "Bad-Cause",
        "--resolution",
        "fix",
        "--notes",
        "x",
    )
    assert bad.returncode == 2
    assert "snake_case" in bad.stderr
    missing = _run_cli(
        work,
        "incidents",
        "resolve",
        "pbi_missing",
        "--cause",
        "stale_refresh",
        "--resolution",
        "refresh_dataset",
        "--notes",
        "x",
    )
    assert missing.returncode == 1
    assert "not found" in missing.stderr


def _findings_count(stdout: str) -> int:
    for line in stdout.splitlines():
        if line.startswith("- Findings: "):
            return int(line.split()[2])
    raise AssertionError(f"Findings line missing from stdout:\n{stdout}")


def test_now_flag_controls_staleness_deterministically(tmp_path):
    fixture = write_fixtures(tmp_path / "fixtures")
    work = tmp_path / "work"
    work.mkdir()
    base_args = (
        "run",
        "--dry-run",
        "--fixture-inventory",
        str(fixture["inventory_path"]),
        "--fixture-probes-dir",
        str(fixture["probes_dir"]),
    )

    at_now = _run_cli(
        work, *base_args, "--now", NOW, "--state-dir", str(work / "state" / "at_now")
    )
    assert at_now.returncode == 0, at_now.stderr
    assert _findings_count(at_now.stdout) == 9

    later = _run_cli(
        work,
        *base_args,
        "--now",
        "2026-12-25T12:00:00Z",
        "--state-dir",
        str(work / "state" / "later"),
    )
    assert later.returncode == 0, later.stderr
    assert _findings_count(later.stdout) > 9

    invalid_run = _run_cli(work, *base_args, "--now", "not-a-timestamp")
    assert invalid_run.returncode == 2
    assert "ISO-8601" in invalid_run.stderr

    invalid_verify = _run_cli(work, "incidents", "verify", "pbi_any", "--now", "nope")
    assert invalid_verify.returncode == 2
    assert "ISO-8601" in invalid_verify.stderr


def test_version_flag_prints_package_version(tmp_path):
    from pbi_monitor_reader import __version__

    work = tmp_path / "work"
    work.mkdir()
    result = _run_cli(work, "--version")
    assert result.returncode == 0, result.stderr
    assert f"pbi-monitor-reader {__version__}" in result.stdout


def test_status_and_incidents_list_json_formats(tmp_path):
    fixture = write_fixtures(tmp_path / "fixtures")
    work = tmp_path / "work"
    work.mkdir()
    run = _run_cli(
        work,
        "run",
        "--dry-run",
        "--now",
        NOW,
        "--fixture-inventory",
        str(fixture["inventory_path"]),
        "--fixture-probes-dir",
        str(fixture["probes_dir"]),
    )
    assert run.returncode == 0, run.stderr
    dry_env = _dry_run_env(work)

    status = _run_cli(work, "status", "--format", "json", env=dry_env)
    assert status.returncode == 0, status.stderr
    status_payload = json.loads(status.stdout)
    assert status_payload["account"]
    assert status_payload["inventory_path"].endswith("fabric_inventory.json")
    assert status_payload["inventory_present"] is False
    assert status_payload["datasets"] == 0
    assert status_payload["db_present"] is True
    assert status_payload["cases"] == {
        "pending": 9,
        "confirmed": 0,
        "rejected": 0,
        "total": 9,
    }

    listed = _run_cli(work, "incidents", "list", "--format", "json", env=dry_env)
    assert listed.returncode == 0, listed.stderr
    listed_payload = json.loads(listed.stdout)
    assert listed_payload["status"] == "all"
    assert listed_payload["count"] == 9
    assert len(listed_payload["cases"]) == 9
    assert EXPECTED_CASE_IDS["ds-failed-excel"] in {
        case["case_id"] for case in listed_payload["cases"]
    }

    pending_only = _run_cli(
        work, "incidents", "list", "--format", "json", "--status", "pending", env=dry_env
    )
    pending_payload = json.loads(pending_only.stdout)
    assert pending_payload["status"] == "pending"
    assert pending_payload["count"] == 9

    empty_work = tmp_path / "empty"
    empty_work.mkdir()
    empty = _run_cli(
        empty_work,
        "incidents",
        "list",
        "--format",
        "json",
        "--status",
        "pending",
        env={"PBIMON_STATE_DIR": str(empty_work / "state")},
    )
    assert empty.returncode == 0, empty.stderr
    empty_payload = json.loads(empty.stdout)
    assert empty_payload == {"status": "pending", "count": 0, "cases": []}
