"""Tests for the append-only incident store."""

from __future__ import annotations

import sqlite3
import threading

import pytest

from pbi_monitor_reader.incidents.store import (
    IncidentStore,
    build_case_id,
    dataset_slug,
    extract_predicted_cause,
    now_iso,
)


def _skip_record(store: IncidentStore, **overrides):
    kwargs = dict(
        dataset_id="ds-1",
        dataset_name="Pañol Turnos",
        workspace="Operaciones Planta",
        detected_at="2026-12-18T12:00:00Z",
        cause_code="source_column_missing",
        component="dataset",
        operation="refresh:refresh_failed",
        error_code="Expression.Error",
        evidence_ref="fabric_inventory.json:ds-1:req-1",
        refresh_request_id="req-1",
        error_message="The column 'Turno' was not found.",
        probe_summary_json="[]",
        diagnosis_md="- Predicted cause: `source_column_missing`\n- Predicted resolution: `align_model_and_source_columns`\n",
    )
    kwargs.update(overrides)
    return store.record_finding(**kwargs)


def test_dataset_slug_and_deterministic_case_id():
    assert dataset_slug("Pañol Turnos") == "panol-turnos"
    assert dataset_slug("Reporte REE / Synapse") == "reporte-ree-synapse"
    assert dataset_slug("") == "dataset"
    case_id = build_case_id("2026-12-18T12:00:00Z", "Pañol Turnos", "source_column_missing")
    assert case_id == "pbi_20261218_panol-turnos_source_column_missing"


def test_record_finding_creates_pending_and_dedupe_appends_revision(tmp_path):
    store = IncidentStore(tmp_path / "state" / "incidents.db")
    first = _skip_record(store)
    assert first["created"] is True
    assert first["revision"] == 1
    assert first["case_id"] == "pbi_20261218_panol-turnos_source_column_missing"

    latest = store.latest_revision(first["case_id"])
    assert latest["status"] == "pending"
    assert latest["cause_code"] is None
    assert latest["resolution_code"] is None
    assert latest["decided_by"] is None

    second = _skip_record(store, detected_at="2026-12-19T12:00:00Z")
    assert second["case_id"] == first["case_id"]
    assert second["revision"] == 2
    assert second["created"] is False
    assert second["appended"] is True

    case = store.get_case(first["case_id"])
    assert len(case["revisions"]) == 2
    assert len(case["details"]) == 2
    cases = store.list_cases("pending")
    assert len(cases) == 1
    assert cases[0]["predicted_cause_code"] == "source_column_missing"


def test_append_only_triggers_abort_update_and_delete(tmp_path):
    store = IncidentStore(tmp_path / "state" / "incidents.db")
    rec = _skip_record(store)
    case_id = rec["case_id"]

    conn = sqlite3.connect(str(store.db_path))
    try:
        with pytest.raises(sqlite3.IntegrityError) as exc:
            conn.execute("UPDATE incident_case_revisions SET status = 'confirmed' WHERE case_id = ?", (case_id,))
        assert "append-only" in str(exc.value)
        with pytest.raises(sqlite3.IntegrityError) as exc:
            conn.execute("DELETE FROM incident_case_revisions WHERE case_id = ?", (case_id,))
        assert "append-only" in str(exc.value)
        with pytest.raises(sqlite3.IntegrityError) as exc:
            conn.execute("UPDATE pbi_incident_details SET fix_applied = 'x' WHERE case_id = ?", (case_id,))
        assert "append-only" in str(exc.value)
        with pytest.raises(sqlite3.IntegrityError) as exc:
            conn.execute("DELETE FROM pbi_incident_details WHERE case_id = ?", (case_id,))
        assert "append-only" in str(exc.value)
    finally:
        conn.close()
    # Original rows survived untouched.
    assert len(store.get_case(case_id)["revisions"]) == 1


def test_check_constraints_mirror_innova_contract(tmp_path):
    store = IncidentStore(tmp_path / "state" / "incidents.db")
    conn = sqlite3.connect(str(store.db_path))
    try:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO incident_case_revisions
                    (case_id, revision, status, component, operation, error_code, evidence_ref,
                     cause_code, resolution_code, decided_by, recorded_at)
                VALUES ('c1', 1, 'pending', 'dataset', 'refresh', 'err', 'ev', 'cause', NULL, NULL, ?)
                """,
                (now_iso(),),
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO incident_case_revisions
                    (case_id, revision, status, component, operation, error_code, evidence_ref,
                     cause_code, resolution_code, decided_by, recorded_at)
                VALUES ('c2', 1, 'confirmed', 'dataset', 'refresh', 'err', 'ev', 'cause', 'res', 'bot', ?)
                """,
                (now_iso(),),
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO incident_case_revisions
                    (case_id, revision, status, component, operation, error_code, evidence_ref,
                     cause_code, resolution_code, decided_by, recorded_at)
                VALUES ('c3', 1, 'confirmed', 'dataset', 'refresh', 'err', 'ev', NULL, 'res', 'human', ?)
                """,
                (now_iso(),),
            )
        conn.execute(
            """
            INSERT INTO incident_case_revisions
                (case_id, revision, status, component, operation, error_code, evidence_ref,
                 cause_code, resolution_code, decided_by, recorded_at)
            VALUES ('c4', 1, 'confirmed', 'dataset', 'refresh', 'err', 'ev', 'cause', 'res', 'human', ?)
            """,
            (now_iso(),),
        )
    finally:
        conn.close()


def test_resolve_appends_human_confirmed_revision(tmp_path):
    store = IncidentStore(tmp_path / "state" / "incidents.db")
    rec = _skip_record(store)
    case_id = rec["case_id"]
    result = store.resolve(
        case_id,
        cause_code="source_column_missing",
        resolution_code="align_model_and_source_columns",
        notes="Restored Turno header in Excel and refreshed successfully.",
    )
    assert result["revision"] == 2
    assert result["status"] == "confirmed"
    latest = store.latest_revision(case_id)
    assert latest["status"] == "confirmed"
    assert latest["cause_code"] == "source_column_missing"
    assert latest["resolution_code"] == "align_model_and_source_columns"
    assert latest["decided_by"] == "human"
    latest_det = store.latest_details(case_id)
    assert "Restored Turno" in latest_det["fix_applied"]
    assert store.list_cases("confirmed")[0]["case_id"] == case_id
    assert store.list_cases("pending") == []


def test_verification_requires_confirmed_and_appends_verified_at(tmp_path):
    store = IncidentStore(tmp_path / "state" / "incidents.db")
    rec = _skip_record(store)
    case_id = rec["case_id"]
    with pytest.raises(ValueError):
        store.append_verification(case_id, notes="should fail")
    store.resolve(
        case_id,
        cause_code="source_column_missing",
        resolution_code="align_model_and_source_columns",
        notes="fixed",
    )
    verify = store.append_verification(case_id, notes="dataset healthy", probe_summary_json="[]")
    assert verify["revision"] == 3
    assert verify["verified_at"]
    latest_det = store.latest_details(case_id)
    assert latest_det["verified_at"]
    assert "verified: dataset healthy" in latest_det["fix_applied"]
    latest_rev = store.latest_revision(case_id)
    assert latest_rev["status"] == "confirmed"
    assert latest_rev["cause_code"] == "source_column_missing"


def test_resolve_missing_case_raises_keyerror(tmp_path):
    store = IncidentStore(tmp_path / "state" / "incidents.db")
    with pytest.raises(KeyError):
        store.resolve("missing", cause_code="a", resolution_code="b", notes="c")


def test_same_day_closed_case_is_reopened_by_appending_pending_revision(tmp_path):
    store = IncidentStore(tmp_path / "state" / "incidents.db")
    rec = _skip_record(store)
    case_id = rec["case_id"]
    store.resolve(
        case_id,
        cause_code="source_column_missing",
        resolution_code="align_model_and_source_columns",
        notes="fixed",
    )
    recurrence = _skip_record(store)
    assert recurrence["case_id"] == case_id
    assert recurrence["revision"] == 3
    assert recurrence["created"] is False
    assert store.latest_revision(case_id)["status"] == "pending"


def test_extract_predicted_cause():
    assert extract_predicted_cause("- Predicted cause: `credentials_expired`\n") == "credentials_expired"
    assert extract_predicted_cause("nothing") is None


def _user_version(db_path) -> int:
    conn = sqlite3.connect(str(db_path))
    try:
        return int(conn.execute("PRAGMA user_version").fetchone()[0])
    finally:
        conn.close()


def test_user_version_set_and_reinit_is_idempotent(tmp_path):
    db_path = tmp_path / "state" / "incidents.db"
    IncidentStore(db_path)
    assert _user_version(db_path) >= 1
    # Re-init must not fail or downgrade the version.
    IncidentStore(db_path)
    assert _user_version(db_path) >= 1


def test_migrates_older_table_missing_columns(tmp_path):
    db_path = tmp_path / "state" / "incidents.db"
    db_path.parent.mkdir(parents=True)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            """
            CREATE TABLE pbi_incident_details (
                case_id TEXT NOT NULL,
                revision INTEGER NOT NULL,
                workspace TEXT,
                dataset_id TEXT NOT NULL,
                dataset_name TEXT NOT NULL,
                detected_at TEXT NOT NULL,
                refresh_request_id TEXT,
                error_message TEXT,
                probe_summary_json TEXT,
                diagnosis_md TEXT,
                fix_applied TEXT,
                verified_at TEXT,
                PRIMARY KEY (case_id, revision)
            )
            """
        )
        conn.commit()
    finally:
        conn.close()

    store = IncidentStore(db_path)  # must add missing columns, not fail
    assert _user_version(db_path) >= 1
    columns = {
        row[1]
        for row in sqlite3.connect(str(db_path))
        .execute("PRAGMA table_info(pbi_incident_details)")
        .fetchall()
    }
    assert {"last_refresh_time", "age_hours", "schedule_summary"} <= columns
    # Re-init again cleanly and record still works.
    store = IncidentStore(db_path)
    rec = _skip_record(store, last_refresh_time="2026-12-18T11:00:00Z", age_hours=1.5, schedule_summary="daily")
    details = store.latest_details(rec["case_id"])
    assert details["last_refresh_time"] == "2026-12-18T11:00:00Z"
    assert details["age_hours"] == 1.5
    assert details["schedule_summary"] == "daily"


def test_concurrent_record_finding_sequential_revisions(tmp_path):
    store = IncidentStore(tmp_path / "state" / "incidents.db")
    n = 12
    barrier = threading.Barrier(n)
    errors: list[BaseException] = []

    def record_once():
        try:
            barrier.wait(timeout=10)
            return _skip_record(store)
        except BaseException as exc:  # noqa: BLE001 - collected and asserted below
            errors.append(exc)
            return None

    threads = [threading.Thread(target=record_once) for _ in range(n)]
    # Collect revisions via a results list populated by wrapper threads.
    results: list[dict] = []

    def record_store():
        rec = record_once()
        if rec is not None:
            results.append(rec)

    threads = [threading.Thread(target=record_store) for _ in range(n)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert errors == []
    assert sorted(rec["revision"] for rec in results) == list(range(1, n + 1))
    assert {rec["case_id"] for rec in results} == {results[0]["case_id"]}


def test_record_finding_scrubs_secrets_before_persisting(tmp_path):
    store = IncidentStore(tmp_path / "state" / "incidents.db")
    rec = _skip_record(
        store,
        error_message="failed password=supersecret while connecting",
        diagnosis_md="- Predicted cause: `source_column_missing`\npassword=supersecret\n",
        probe_summary_json="token=supersecret",
    )
    details = store.latest_details(rec["case_id"])
    for field in ("error_message", "diagnosis_md", "probe_summary_json"):
        assert "supersecret" not in (details[field] or "")
        assert "***" in (details[field] or "")

    # None inputs stay None (not scrubbed to empty string).
    rec_none = _skip_record(
        store,
        detected_at="2026-12-20T12:00:00Z",
        error_message=None,
        diagnosis_md=None,
        probe_summary_json=None,
    )
    details_none = store.latest_details(rec_none["case_id"])
    assert details_none["error_message"] is None
    assert details_none["diagnosis_md"] is None
    assert details_none["probe_summary_json"] is None


def test_write_text_atomic_leaves_no_tmp_files(tmp_path):
    from pbi_monitor_reader.incidents.store import write_text_atomic

    target = tmp_path / "nested" / "out.json"
    target.parent.mkdir(parents=True)
    write_text_atomic(target, '{"ok": true}\n')
    assert target.read_text(encoding="utf-8") == '{"ok": true}\n'
    # Overwrite cleanly.
    write_text_atomic(target, '{"ok": false}\n')
    assert target.read_text(encoding="utf-8") == '{"ok": false}\n'
    leftovers = [p.name for p in target.parent.iterdir() if p.name != target.name]
    assert leftovers == []
    assert not list(tmp_path.rglob("*.tmp"))
