"""Tests for append-only PBI incident memory validation and SQLite store."""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pbi_monitor_reader.contracts import MemoryStoreError, MemoryValidationError  # noqa: E402
from pbi_monitor_reader.incident_memory import (  # noqa: E402
    parse_memory_record_request,
    parse_memory_search_request,
)
from pbi_monitor_reader.incident_memory_sqlite import (  # noqa: E402
    load_open_incidents,
    record_memory_revision,
    search_memory_readonly,
)


def _pending(**overrides):
    kwargs = dict(
        case_id="pbi_20261218_consumos_gateway_timeout",
        status="pending",
        component="dataset",
        operation="refresh:refresh_failed",
        error_code="DM_GWPipeline_Gateway_Timeout",
        evidence_ref="fabric_inventory.json:ds-sql:req-sql-1",
        dataset_id="ds-sql",
        dataset_name="Consumos PST",
        workspace="AQ_IND_MAG_Reportes",
        detected_at="2026-12-18T12:00:00Z",
    )
    kwargs.update(overrides)
    return parse_memory_record_request(**kwargs)


def _confirmed(**overrides):
    kwargs = dict(
        case_id="pbi_20261218_consumos_gateway_timeout",
        status="confirmed",
        component="dataset",
        operation="refresh:refresh_failed",
        error_code="DM_GWPipeline_Gateway_Timeout",
        evidence_ref="fabric_inventory.json:ds-sql:req-sql-1",
        cause_code="gateway_timeout",
        resolution_code="check_gateway_and_source_timeout",
        decided_by="human",
        fix_applied="gateway restarted",
    )
    kwargs.update(overrides)
    return parse_memory_record_request(**kwargs)


def test_parse_record_validation_rules():
    pending = _pending()
    assert pending["cause_code"] is None and pending["decided_by"] is None
    with pytest.raises(MemoryValidationError) as exc:
        _pending(cause_code="x_code")
    assert exc.value.code == "invalid_pending_record"
    with pytest.raises(MemoryValidationError) as exc:
        _confirmed(decided_by="agent")
    assert exc.value.code == "human_decision_required"
    with pytest.raises(MemoryValidationError) as exc:
        _confirmed(cause_code=None)
    assert exc.value.code == "missing_decision_fields"
    with pytest.raises(MemoryValidationError) as exc:
        _confirmed(cause_code="Not Snake")
    assert exc.value.code == "invalid_field"
    rejected = _confirmed(status="rejected", cause_code="schedule_disabled", resolution_code="enable_refresh_schedule")
    assert rejected["status"] == "rejected"
    with pytest.raises(MemoryValidationError):
        _confirmed(status="weird")
    assert parse_memory_search_request(status="all")["status"] is None
    with pytest.raises(MemoryValidationError):
        parse_memory_search_request(include_history=True)
    with pytest.raises(MemoryValidationError):
        parse_memory_search_request(max_rows=0)


def test_search_missing_store_returns_no_evidence_and_creates_nothing(tmp_path):
    db_path = tmp_path / "memory" / "pbi_memory.db"
    result = search_memory_readonly(db_path, parse_memory_search_request())
    assert result["status"] == "no_matching_evidence"
    assert result["items"] == []
    assert not db_path.exists()
    assert load_open_incidents(db_path) == []


def test_append_only_revisions_and_search_filters(tmp_path):
    db_path = tmp_path / "memory" / "pbi_memory.db"
    rev1 = record_memory_revision(db_path, _pending())
    assert rev1["revision"] == 1 and rev1["status"] == "pending"
    rev2 = record_memory_revision(db_path, _confirmed())
    assert rev2["revision"] == 2 and rev2["decided_by"] == "human"
    assert rev2["dataset_id"] == "ds-sql"
    assert rev2["fix_applied"] == "gateway restarted"

    latest = search_memory_readonly(db_path, parse_memory_search_request())
    assert latest["status"] == "ok"
    assert len(latest["items"]) == 1
    assert latest["items"][0]["revision"] == 2
    assert latest["items"][0]["status"] == "confirmed"

    by_dataset = search_memory_readonly(db_path, parse_memory_search_request(dataset="consumos"))
    assert by_dataset["status"] == "ok"
    by_cause = search_memory_readonly(
        db_path, parse_memory_search_request(cause_code="gateway_timeout")
    )
    assert by_cause["status"] == "ok"
    no_match = search_memory_readonly(
        db_path, parse_memory_search_request(query="does-not-exist")
    )
    assert no_match["status"] == "no_matching_evidence"

    history = search_memory_readonly(
        db_path,
        parse_memory_search_request(
            case_id="pbi_20261218_consumos_gateway_timeout", include_history=True
        ),
    )
    assert [item["status"] for item in history["history"]] == ["pending", "confirmed"]
    assert [item["revision"] for item in history["history"]] == [1, 2]

    # Pending record for a fresh case is listed as open.
    second = record_memory_revision(
        db_path,
        _pending(
            case_id="pbi_20261218_reporte_ree_stale_refresh",
            dataset_id="ds-syn",
            dataset_name="Reporte REE",
            evidence_ref="fabric_inventory.json:ds-syn:stale",
        ),
    )
    assert second["revision"] == 1
    assert len(load_open_incidents(db_path)) == 1
    assert load_open_incidents(db_path)[0]["dataset_id"] == "ds-syn"


def test_schema_enforces_append_only_and_human_decisions(tmp_path):
    db_path = tmp_path / "memory" / "pbi_memory.db"
    record_memory_revision(db_path, _pending())
    with sqlite3.connect(db_path) as conn:
        with pytest.raises(sqlite3.DatabaseError):
            conn.execute(
                "UPDATE incident_case_revisions SET status = 'confirmed' WHERE case_id = ?",
                ("pbi_20261218_consumos_gateway_timeout",),
            )
        with pytest.raises(sqlite3.DatabaseError):
            conn.execute("DELETE FROM incident_case_revisions")
        with pytest.raises(sqlite3.DatabaseError):
            conn.execute(
                """
                INSERT INTO incident_case_revisions
                    (case_id, revision, status, component, operation, error_code,
                     evidence_ref, cause_code, resolution_code, decided_by, recorded_at)
                VALUES (?, 98, 'confirmed', 'dataset', 'refresh', 'E', 'ev',
                        'gateway_timeout', 'check_gateway_and_source_timeout', 'agent', 'now')
                """,
                ("case_id_human_only",),
            )
        with pytest.raises(sqlite3.DatabaseError):
            conn.execute(
                """
                INSERT INTO incident_case_revisions
                    (case_id, revision, status, component, operation, error_code,
                     evidence_ref, cause_code, resolution_code, decided_by, recorded_at)
                VALUES (?, 1, 'confirmed', 'dataset', 'refresh', 'E', 'ev',
                        'gateway_timeout', 'check_gateway_and_source_timeout', 'human', 'now')
                """,
                ("pbi_20261218_consumos_gateway_timeout",),
            )


def test_invalid_store_path_is_rejected(tmp_path):
    weird = tmp_path / "x.json"
    weird.write_text("not a database", encoding="utf-8")
    with pytest.raises(MemoryStoreError):
        record_memory_revision(tmp_path / ".." / "escape.db", _pending())
