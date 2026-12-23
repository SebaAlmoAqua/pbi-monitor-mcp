"""Security hardening tests: secret scrubbing, definition_path containment, Graph fallback."""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Any

import pytest

from pbi_monitor_reader.config import Config
from pbi_monitor_reader.incidents.classify import classify_refresh
from pbi_monitor_reader.incidents.fixer import _stage_tmdl_patch, scrub_secrets, stage_fix
from pbi_monitor_reader.incident_memory import parse_memory_record_request
from pbi_monitor_reader.playbook import parse_playbook_record_request
from pbi_monitor_reader.probes import sharepoint


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _config(root: Path) -> Config:
    resolved = Path(root).resolve()
    state = resolved / "state"
    return Config(
        root=resolved,
        state_dir=state,
        incidents_dir=resolved / "incidents",
        fixes_dir=state / "fixes",
        db_path=state / "incidents.db",
        inventory_path=state / "fabric_inventory.json",
        probes_dir=state / "probes",
        fab_cmd="fab",
        account="reportes.magallanes@aquachile.com",
        stale_hours=36.0,
        schedule_grace_hours=2.0,
    )


def _finding() -> dict[str, Any]:
    error = "The column 'Turno' of the table wasn't found."
    return {
        "case_id": "pbi_20261218_test_source_column_missing",
        "classification": classify_refresh("Expression.Error", error, error),
        "sources": [{"model_table": "Turnos", "kind": "sharepoint_excel"}],
        "error_code": "Expression.Error",
        "error_message": error,
        "error_raw": error,
    }


def _definition_dir(base: Path, name: str) -> Path:
    directory = base / name
    directory.mkdir(parents=True)
    (directory / "model.tmdl").write_text("model Model\n", encoding="utf-8")
    return directory


# ---------------------------------------------------------------------------
# scrub_secrets
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("password=hunter2", "password=***"),
        ("pwd=s3cret-value", "pwd=***"),
        ("client_secret=abc123", "client_secret=***"),
        ("access_token=eyJhbGciOiJIUzI1NiJ9", "access_token=***"),
        ("refresh_token=r-1", "refresh_token=***"),
        ("api_key=AKIAEXAMPLE", "api_key=***"),
        ("apikey=xyz987", "apikey=***"),
        ("auth_token=tok-77", "auth_token=***"),
        ("sas_token=sv=2024-01", "sas_token=***"),
        ("password: hunter2", "password: ***"),
    ],
)
def test_scrub_secrets_redacts_key_value_credentials(raw: str, expected: str):
    scrubbed = scrub_secrets(raw)
    assert expected in scrubbed
    assert "hunter2" not in scrubbed
    assert "s3cret-value" not in scrubbed
    assert "abc123" not in scrubbed
    assert "eyJhbGciOiJIUzI1NiJ9" not in scrubbed
    assert "AKIAEXAMPLE" not in scrubbed
    assert "xyz987" not in scrubbed


def test_scrub_secrets_redacts_bearer_and_authorization_headers():
    assert "Bearer eyJhbGciOiJIUzI1NiJ9.payload" not in scrub_secrets(
        "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.payload"
    )
    assert "dXNlcjpwYXNz" not in scrub_secrets("Authorization: Basic dXNlcjpwYXNz")
    assert "account:SHAREDKEYVALUE" not in scrub_secrets(
        "Authorization: SharedKey account:SHAREDKEYVALUE"
    )


def test_scrub_secrets_preserves_benign_text():
    benign = "Password reset completed; Token refresh succeeded; Authorization failed with HTTP 401"
    assert scrub_secrets(benign) == benign


def test_scrub_secrets_redacts_json_quoted_credentials():
    raw = '{"password": "supersecret", "api_key": "AKIA999", "status": "ok"}'
    scrubbed = scrub_secrets(raw)
    assert "supersecret" not in scrubbed
    assert "AKIA999" not in scrubbed
    assert '"password": "***"' in scrubbed
    assert '"api_key": "***"' in scrubbed
    assert '"status": "ok"' in scrubbed


# ---------------------------------------------------------------------------
# Persistence redaction (incident memory + playbooks)
# ---------------------------------------------------------------------------


def test_parse_memory_record_request_scrubs_free_text_fields():
    parsed = parse_memory_record_request(
        case_id="case-1",
        status="pending",
        component="pbi_probes",
        operation="probe run",
        error_code="ERR",
        evidence_ref="evidence:1",
        error_message="Refresh failed with password=supersecret in trace",
        diagnosis_md="Root cause: api_key=AKIAEXAMPLE leaked in source",
        fix_applied="Rotated client_secret=rotmed-dontstore",
        schedule_summary="pwd=letmein 06:00 daily",
        probe_summary_json={"message": "access_token=abc.def.ghi rejected"},
    )
    assert "supersecret" not in parsed["error_message"]
    assert "password=***" in parsed["error_message"]
    assert "AKIAEXAMPLE" not in parsed["diagnosis_md"]
    assert "api_key=***" in parsed["diagnosis_md"]
    assert "rotmed-dontstore" not in parsed["fix_applied"]
    assert "letmein" not in parsed["schedule_summary"]
    assert "abc.def.ghi" not in parsed["probe_summary_json"]


def test_parse_memory_record_request_scrubs_probe_summary_json_string():
    parsed = parse_memory_record_request(
        case_id="case-2",
        status="pending",
        component="pbi_probes",
        operation="probe run",
        error_code="ERR",
        evidence_ref="evidence:2",
        probe_summary_json='probe saw refresh_token=rr-99 in payload',
    )
    assert "rr-99" not in parsed["probe_summary_json"]
    assert "refresh_token=***" in parsed["probe_summary_json"]


def test_parse_playbook_record_request_scrubs_free_text_fields():
    parsed = parse_playbook_record_request(
        playbook_key="test_pb",
        title="Gateway drift: pwd=hunter2 mismatch",
        source_kind="sql_historico_magallanes",
        summary="Check api_key=AKIA999 gateway credentials",
        body_md="Send Authorization: Bearer eyJ.abc.def header",
        evidence_ref="playbook:test_pb",
    )
    assert "hunter2" not in parsed["title"]
    assert "pwd=***" in parsed["title"]
    assert "AKIA999" not in parsed["summary"]
    assert "eyJ.abc.def" not in parsed["body_md"]


# ---------------------------------------------------------------------------
# definition_path containment in fixer staging
# ---------------------------------------------------------------------------


def test_stage_tmdl_patch_rejects_parent_directory_traversal(tmp_path):
    _definition_dir(tmp_path, "outside")
    case_dir = tmp_path / "case"
    case_dir.mkdir()
    # The string itself contains ".." and resolves back into an existing dir.
    trick = str(tmp_path / "outside" / ".." / "outside")
    result = _stage_tmdl_patch(case_dir, trick, _finding())
    assert result == (None, None, None)


def test_stage_tmdl_patch_rejects_symlinked_definition(tmp_path):
    real = _definition_dir(tmp_path, "real_def")
    link = tmp_path / "link_def"
    try:
        link.symlink_to(real, target_is_directory=True)
    except OSError:
        pytest.skip("symlink creation unavailable on this host")
    case_dir = tmp_path / "case"
    case_dir.mkdir()
    result = _stage_tmdl_patch(case_dir, str(link), _finding())
    assert result == (None, None, None)


def test_stage_tmdl_patch_enforces_allowed_root(tmp_path):
    allowed = tmp_path / "state" / "definitions"
    allowed.mkdir(parents=True)
    inside = _definition_dir(allowed, "model")
    rogue = _definition_dir(tmp_path, "rogue")
    ok = _stage_tmdl_patch(tmp_path / "case_ok", str(inside), _finding(), allowed_root=allowed)
    assert ok != (None, None, None)
    bad = _stage_tmdl_patch(tmp_path / "case_bad", str(rogue), _finding(), allowed_root=allowed)
    assert bad == (None, None, None)


def test_stage_fix_rejects_symlink_definition_but_writes_remediation(tmp_path):
    cfg = _config(tmp_path)
    real = _definition_dir(tmp_path, "real_def")
    link = tmp_path / "link_def"
    try:
        link.symlink_to(real, target_is_directory=True)
    except OSError:
        pytest.skip("symlink creation unavailable on this host")
    finding = _finding()
    finding["definition_path"] = str(link)
    result = stage_fix(cfg, finding)
    assert result["tmdl_patch_dir"] is None
    assert Path(result["remediation_md"]).is_file()


def test_stage_fix_outside_definitions_dir_not_copied_when_dir_exists(tmp_path):
    cfg = _config(tmp_path)
    allowed = cfg.definitions_dir
    allowed.mkdir(parents=True)
    rogue = _definition_dir(tmp_path, "rogue")
    finding = _finding()
    finding["definition_path"] = str(rogue)
    result = stage_fix(cfg, finding)
    assert result["tmdl_patch_dir"] is None


def test_remediation_uses_pbi_monitor_verify_command(tmp_path):
    cfg = _config(tmp_path)
    finding = _finding()
    finding["definition_path"] = None
    result = stage_fix(cfg, finding)
    text = Path(result["remediation_md"]).read_text(encoding="utf-8")
    assert "`pbi-monitor incidents verify pbi_20261218_test_source_column_missing`" in text
    assert "python -m pbimon incidents verify" not in text


# ---------------------------------------------------------------------------
# SharePoint openpyxl failure -> Graph workbook API fallback
# ---------------------------------------------------------------------------


def _fake_resolve(url: str) -> dict[str, Any]:
    return {
        "ok": True,
        "item": {
            "id": "ITEM1",
            "name": "remote.xlsx",
            "size": 100,
            "lastModifiedDateTime": "2026-12-16T07:52:18Z",
            "lastModifiedBy": {"user": {"email": "owner@aquachile.com"}},
            "webUrl": url,
            "parentReference": {"driveId": "DRIVE1"},
            "file": {
                "mimeType": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            },
        },
        "method": "shares_u",
        "drive_id": "DRIVE1",
        "error_class": None,
        "message": "",
    }


def _fake_download(tmp_path: Path):
    def fake_download(*, token, drive_id, item, cache_dir, timeout=30):
        cache = Path(cache_dir)
        cache.mkdir(parents=True, exist_ok=True)
        target = cache / "mocked.xlsx"
        target.write_bytes(b"not a real workbook")
        return {"path": target, "reused_cache": False, "downloaded": True, "error": None}

    return fake_download


def _graph_facts() -> dict[str, Any]:
    return {
        "inspection_source": "graph_workbook_api",
        "sheet_names": ["LIMPIEZA"],
        "sheets": {},
        "tables": [],
        "truncated": False,
    }


def test_probe_source_falls_back_to_graph_when_openpyxl_raises(tmp_path, monkeypatch):
    monkeypatch.setattr(sharepoint, "resolve_drive_item", lambda token, url: _fake_resolve(url))
    monkeypatch.setattr(sharepoint, "download_item_to_cache", _fake_download(tmp_path))

    def broken_openpyxl(path, **kwargs):
        raise ModuleNotFoundError("No module named 'openpyxl'")

    monkeypatch.setattr(sharepoint, "inspect_openpyxl", broken_openpyxl)

    def fake_graph(token, drive_id, item_id, *, max_cells, timeout=30):
        assert drive_id == "DRIVE1"
        assert item_id == "ITEM1"
        return {"error_class": None, "message": "", "facts": _graph_facts()}

    monkeypatch.setattr(sharepoint, "inspect_via_graph", fake_graph)

    results = sharepoint.probe_source(
        {
            "model_table": "Limpieza",
            "kind": "sharepoint_excel",
            "url": "https://aquachile.sharepoint.com/sites/X/remote.xlsx",
            "sheet_or_table": "LIMPIEZA",
            "columns": [],
        },
        "ds1",
        token_loader=lambda: "token",
        cache_dir=tmp_path / "cache",
        reference_date=dt.date(2026, 12, 18),
    )
    by_check = {r["check"]: r for r in results}
    assert by_check["workbook"]["status"] == "ok"
    assert by_check["workbook"]["evidence"]["inspection_source"] == "graph_workbook_api"


def test_probe_source_fails_when_openpyxl_and_graph_fallback_both_fail(tmp_path, monkeypatch):
    monkeypatch.setattr(sharepoint, "resolve_drive_item", lambda token, url: _fake_resolve(url))
    monkeypatch.setattr(sharepoint, "download_item_to_cache", _fake_download(tmp_path))

    def broken_openpyxl(path, **kwargs):
        raise ModuleNotFoundError("No module named 'openpyxl'")

    monkeypatch.setattr(sharepoint, "inspect_openpyxl", broken_openpyxl)

    def failing_graph(token, drive_id, item_id, *, max_cells, timeout=30):
        return {"error_class": "unknown", "message": "graph down", "facts": None}

    monkeypatch.setattr(sharepoint, "inspect_via_graph", failing_graph)

    results = sharepoint.probe_source(
        {
            "model_table": "Limpieza",
            "kind": "sharepoint_excel",
            "url": "https://aquachile.sharepoint.com/sites/X/remote.xlsx",
            "sheet_or_table": "LIMPIEZA",
            "columns": [],
        },
        "ds1",
        token_loader=lambda: "token",
        cache_dir=tmp_path / "cache",
        reference_date=dt.date(2026, 12, 18),
    )
    by_check = {r["check"]: r for r in results}
    assert by_check["workbook"]["status"] == "fail"
    assert "openpyxl" in by_check["workbook"]["message"]
    assert "graph down" in by_check["workbook"]["message"]
