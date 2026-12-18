"""Tests for pbimon.incidents.detect."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from pbi_monitor_reader.incidents.detect import detect_inventory  # noqa: E402
from test_incidents_fixtures import NOW, write_fixtures  # noqa: E402


def _base_dataset(**overrides):
    dataset = {
        "workspace_id": "ws-1",
        "workspace_name": "Operaciones Planta",
        "dataset_id": "ds-1",
        "dataset_name": "Test Dataset",
        "is_refreshable": True,
        "schedule": {"enabled": True},
        "sources": [],
        "last_refresh": {
            "status": "Completed",
            "start": "2026-12-18T06:00:00Z",
            "end": "2026-12-18T06:05:00Z",
            "request_id": "req-1",
            "error_code": None,
            "error_message": None,
            "error_raw": None,
        },
        "refresh_history": [],
        "definition_path": None,
    }
    dataset.update(overrides)
    return dataset


def test_flags_failed_and_unknown_refresh():
    inv = {
        "datasets": [
            _base_dataset(dataset_id="ds-fail", last_refresh={
                "status": "Failed", "end": "2026-12-18T09:00:00Z", "request_id": "req-f",
                "error_code": "Expression.Error", "error_message": "The column 'X' wasn't found.",
                "error_raw": "Expression.Error: The column 'X' wasn't found.",
            }),
            _base_dataset(dataset_id="ds-unknown", last_refresh={
                "status": "Unknown", "start": "2026-12-18T09:00:00Z", "request_id": "req-u",
                "error_code": None, "error_message": None, "error_raw": None,
            }),
        ]
    }
    issues = detect_inventory(inv, now=NOW)
    kinds = {(i.dataset_id, i.kind) for i in issues}
    assert ("ds-fail", "refresh_failed") in kinds
    assert ("ds-unknown", "refresh_unknown") in kinds
    failed = next(i for i in issues if i.dataset_id == "ds-fail")
    assert failed.error_code == "Expression.Error"
    assert failed.refresh_request_id == "req-f"


def test_flags_stale_and_never_refreshed_and_schedule_disabled():
    inv = {
        "datasets": [
            _base_dataset(dataset_id="ds-stale", last_refresh={
                "status": "Completed", "start": "2026-12-15T06:00:00Z", "end": "2026-12-15T06:05:00Z",
                "request_id": "req-old", "error_code": None, "error_message": None, "error_raw": None,
            }),
            _base_dataset(dataset_id="ds-never", last_refresh=None, refresh_history=[]),
            _base_dataset(dataset_id="ds-disabled", schedule={"enabled": False}),
            _base_dataset(dataset_id="ds-ok"),
        ]
    }
    issues = detect_inventory(inv, stale_hours=36, now=NOW)
    kinds = {(i.dataset_id, i.kind) for i in issues}
    assert ("ds-stale", "stale_refresh") in kinds
    assert ("ds-never", "never_refreshed") in kinds
    assert ("ds-disabled", "schedule_disabled") in kinds
    assert not any(i.dataset_id == "ds-ok" for i in issues)
    stale = next(i for i in issues if i.dataset_id == "ds-stale")
    assert stale.details["age_hours"] > 36


def test_recent_completed_not_stale_and_non_refreshable_skipped():
    inv = {
        "datasets": [
            _base_dataset(dataset_id="ds-recent", last_refresh={
                "status": "Completed", "start": "2026-12-17T18:00:00Z", "end": "2026-12-17T18:10:00Z",
                "request_id": "req-r", "error_code": None, "error_message": None, "error_raw": None,
            }),
            _base_dataset(dataset_id="ds-nonrefresh", is_refreshable=False, last_refresh=None),
        ]
    }
    issues = detect_inventory(inv, stale_hours=36, now=NOW)
    assert issues == []


def test_workspace_filter_matches_id_or_name():
    inv = {
        "datasets": [
            _base_dataset(dataset_id="ds-a", workspace_id="ws-a", workspace_name="Operaciones Planta", last_refresh=None, refresh_history=[]),
            _base_dataset(dataset_id="ds-b", workspace_id="ws-b", workspace_name="Reportes Planta", last_refresh=None, refresh_history=[]),
        ]
    }
    issues = detect_inventory(inv, workspace="Reportes Planta", now=NOW)
    assert len(issues) == 1
    assert issues[0].dataset_id == "ds-b"
    issues_by_id = detect_inventory(inv, workspace="WS-A", now=NOW)
    assert [i.dataset_id for i in issues_by_id] == ["ds-a"]


def test_history_completed_used_for_staleness():
    inv = {
        "datasets": [
            _base_dataset(
                dataset_id="ds-history",
                last_refresh={
                    "status": "Completed", "start": "2026-12-10T06:00:00Z", "end": "2026-12-10T06:05:00Z",
                    "request_id": "req-1", "error_code": None, "error_message": None, "error_raw": None,
                },
                refresh_history=[
                    {"status": "Completed", "end": "2026-12-18T06:00:00Z", "request_id": "req-2"}
                ],
            )
        ]
    }
    issues = detect_inventory(inv, stale_hours=36, now=NOW)
    assert issues == []


def test_fixture_inventory_detects_expected_issue_kinds(tmp_path):
    fixture = write_fixtures(tmp_path)
    issues = detect_inventory(fixture["inventory"], stale_hours=36, now=NOW)
    by_dataset = {}
    for issue in issues:
        by_dataset.setdefault(issue.dataset_id, set()).add(issue.kind)
    assert by_dataset["ds-failed-excel"] == {"refresh_failed"}
    assert by_dataset["ds-failed-type"] == {"refresh_failed"}
    assert by_dataset["ds-cred"] == {"refresh_failed"}
    assert by_dataset["ds-firewall"] == {"refresh_failed"}
    assert by_dataset["ds-stale-synapse"] == {"stale_refresh"}
    assert by_dataset["ds-schedule-disabled"] == {"schedule_disabled"}
    assert by_dataset["ds-never"] == {"never_refreshed"}
    assert "ds-ok" not in by_dataset
