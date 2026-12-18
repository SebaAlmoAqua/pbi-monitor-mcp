"""Tests for the append-only PBI playbook store and seed playbooks."""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pbi_monitor_reader.contracts import PlaybookStoreError, PlaybookValidationError  # noqa: E402
from pbi_monitor_reader.playbook import (  # noqa: E402
    PLAYBOOK_SEED_META,
    parse_playbook_record_request,
    parse_playbook_search_request,
)
from pbi_monitor_reader.playbook_sqlite import (  # noqa: E402
    record_playbook_revision,
    search_playbooks_readonly,
    seed_playbooks,
)


def test_seed_playbooks_creates_four_confirmed_searchable_playbooks(tmp_path):
    db_path = tmp_path / "memory" / "pbi_memory.db"
    seeded = seed_playbooks(db_path)
    assert seeded["status"] == "ok"
    assert set(seeded["seeded"]) == {
        "sql_historico_magallanes",
        "synapse_ondemand",
        "sharepoint_excel",
        "gateway_credentials",
    }
    again = seed_playbooks(db_path)
    assert again["seeded"] == []
    assert len(again["skipped"]) == 4

    all_items = search_playbooks_readonly(db_path, parse_playbook_search_request())
    assert all_items["status"] == "ok"
    assert len(all_items["items"]) == 4
    assert {item["playbook_key"] for item in all_items["items"]} == {
        meta["playbook_key"] for meta in PLAYBOOK_SEED_META
    }
    assert all(item["status"] == "confirmed" for item in all_items["items"])
    assert all(item["body_md"].strip() for item in all_items["items"])

    gateway = search_playbooks_readonly(
        db_path, parse_playbook_search_request(cause_code="credentials_expired")
    )
    assert [item["playbook_key"] for item in gateway["items"]] == ["gateway_credentials"]

    synapse = search_playbooks_readonly(
        db_path, parse_playbook_search_request(source_kind="synapse_ondemand")
    )
    assert [item["playbook_key"] for item in synapse["items"]] == ["synapse_ondemand"]

    keyword = search_playbooks_readonly(
        db_path, parse_playbook_search_request(keyword="Graph probes")
    )
    assert [item["playbook_key"] for item in keyword["items"]] == ["sharepoint_excel"]
    bounded = search_playbooks_readonly(
        db_path, parse_playbook_search_request(max_rows=1)
    )
    assert len(bounded["items"]) == 1 and bounded["truncated"] is True


def test_playbook_record_pending_and_confirmed_revisions(tmp_path):
    db_path = tmp_path / "memory" / "pbi_memory.db"
    seed_playbooks(db_path)
    pending = parse_playbook_record_request(
        playbook_key="custom_playbook",
        title="Custom runbook",
        source_kind="sharepoint_excel",
        summary="Custom summary",
        body_md="# Custom\n\nSteps.",
        evidence_ref="incident:case_1",
    )
    record_playbook_revision(db_path, pending)
    # Pending playbooks are not returned by search (confirmed only).
    assert search_playbooks_readonly(
        db_path, parse_playbook_search_request(keyword="Custom summary")
    )["status"] == "no_matching_evidence"

    confirmed = parse_playbook_record_request(
        playbook_key="custom_playbook",
        title="Custom runbook",
        source_kind="sharepoint_excel",
        summary="Custom summary",
        body_md="# Custom\n\nSteps.",
        evidence_ref="incident:case_1",
        status="confirmed",
        decided_by="human",
        cause_codes=["source_bad_values", "source_column_missing"],
    )
    record = record_playbook_revision(db_path, confirmed)
    assert record["revision"] == 2
    assert record["cause_codes"] == ["source_bad_values", "source_column_missing"]
    found = search_playbooks_readonly(
        db_path, parse_playbook_search_request(keyword="Custom summary")
    )
    assert found["status"] == "ok"
    assert found["items"][0]["playbook_key"] == "custom_playbook"
    assert found["items"][0]["revision"] == 2


def test_playbook_validation_and_append_only_triggers(tmp_path):
    with pytest.raises(PlaybookValidationError):
        parse_playbook_record_request(
            playbook_key="Bad Key",
            title="t",
            source_kind="sharepoint_excel",
            summary="s",
            body_md="b",
            evidence_ref="ev",
        )
    with pytest.raises(PlaybookValidationError) as exc:
        parse_playbook_record_request(
            playbook_key="valid_key",
            title="t",
            source_kind="sharepoint_excel",
            summary="s",
            body_md="b",
            evidence_ref="ev",
            status="confirmed",
            decided_by="agent",
        )
    assert exc.value.code == "human_decision_required"
    with pytest.raises(PlaybookValidationError):
        parse_playbook_record_request(
            playbook_key="valid_key",
            title="t",
            source_kind="sharepoint_excel",
            summary="s",
            body_md="b",
            evidence_ref="ev",
            status="pending",
            decided_by="human",
        )
    with pytest.raises(PlaybookValidationError):
        parse_playbook_search_request(cause_code="Not Snake")

    db_path = tmp_path / "pbi_memory.db"
    seed_playbooks(db_path)
    with sqlite3.connect(db_path) as conn:
        with pytest.raises(sqlite3.DatabaseError):
            conn.execute("UPDATE playbooks SET title = 'tampered'")
        with pytest.raises(sqlite3.DatabaseError):
            conn.execute("DELETE FROM playbooks")

    missing = search_playbooks_readonly(
        tmp_path / "missing.db", parse_playbook_search_request()
    )
    assert missing["status"] == "no_matching_evidence"
    assert not (tmp_path / "missing.db").exists()
    with pytest.raises(PlaybookStoreError):
        record_playbook_revision(
            tmp_path / ".." / "escape.db",
            parse_playbook_record_request(
                playbook_key="valid_key",
                title="t",
                source_kind="sharepoint_excel",
                summary="s",
                body_md="b",
                evidence_ref="ev",
            ),
        )
