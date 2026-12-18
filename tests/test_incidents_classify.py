"""Tests for pbimon.incidents.classify rule tables."""

from __future__ import annotations

import pytest

from pbi_monitor_reader.incidents.classify import classify_issue, classify_probe_result, classify_refresh


@pytest.mark.parametrize(
    ("code", "message", "raw", "expected"),
    [
        ("Formula.Firewall", "Query references other queries or data sources", None, "query_folding_firewall"),
        ("DM_GWPipeline_Gateway_CredentialsError", "The credentials provided are invalid or expired", None, "credentials_expired"),
        ("Expression.Error", "The column 'Turno' of the table wasn't found.", None, "source_column_missing"),
        ("Expression.Error", "The sheet 'Turnos' wasn't found.", None, "source_sheet_or_table_missing"),
        ("Expression.Error", "Key didn't match any rows in the table.", None, "source_sheet_or_table_missing"),
        ("DataFormat.Error", "We couldn't convert to Number.", None, "data_format_error"),
        ("DM_GWPipeline_Gateway_TimeoutError", "Gateway timeout while processing request", None, "gateway_timeout"),
        (None, "The operation timed out after 10 minutes", None, "query_timeout"),
        ("DM_GWPipeline_Gateway_TimeoutError", None, None, "gateway_timeout"),
        (None, "Access denied to the source database", None, "source_access_denied"),
        ("DM_GWPipeline_Gateway_MashupDataAccessError", "Gateway failure in cluster", None, "gateway_refresh_failure"),
        ("DataSource.Error", "The table dbo.Foo does not exist", None, "source_object_missing"),
        ("DataSource.Error", "Could not connect to server", None, "source_connectivity_error"),
        ("Expression.Error", "Unexpected token in query step", None, "m_expression_error"),
        (None, "429 Too many requests - capacity throttling", None, "capacity_throttling"),
        (None, "Out of memory while processing table", None, "capacity_memory_limit"),
        (None, "Something completely unknown happened", None, "unclassified_failure"),
        (None, None, None, "unclassified_failure"),
    ],
)
def test_refresh_rule_classification(code, message, raw, expected):
    result = classify_refresh(code, message, raw)
    assert result["cause_code"] == expected
    assert result["resolution_code"]
    assert result["severity"] in {"low", "medium", "high", "critical"}
    assert result["owner"] in {"model", "source", "infra"}
    assert result["fix_steps"]
    assert result["title"]


def test_gateway_timeout_rule_is_timeout_before_gateway_generic():
    result = classify_refresh("DM_GWPipeline_Gateway_TimeoutError", "Gateway timeout", None)
    assert result["cause_code"] == "gateway_timeout"
    assert result["owner"] == "infra"
    generic = classify_refresh("DM_GWPipeline_Gateway_MashupDataAccessError", "Gateway failure", None)
    assert generic["cause_code"] == "gateway_refresh_failure"


@pytest.mark.parametrize(
    ("error_class", "expected"),
    [
        ("connectivity", "source_unreachable"),
        ("auth", "source_authentication_failed"),
        ("access_denied", "source_access_denied"),
        ("not_found", "source_object_missing"),
        ("object_missing", "source_object_missing"),
        ("column_mismatch", "source_column_mismatch"),
        ("type_error", "source_type_mismatch"),
        ("bad_values", "source_bad_values"),
        ("stale_data", "source_stale_data"),
        ("timeout", "query_timeout"),
        ("unknown", "unclassified_failure"),
        ("something_new", "unclassified_failure"),
        (None, "unclassified_failure"),
    ],
)
def test_probe_error_class_mapping(error_class, expected):
    result = classify_probe_result({"error_class": error_class, "message": "probe failed"})
    assert result["cause_code"] == expected
    assert result["resolution_code"]
    assert result["fix_steps"]


def test_probe_message_fallback_uses_refresh_rules():
    result = classify_probe_result(
        {"error_class": None, "message": "The column 'Kilos' of the table wasn't found."}
    )
    assert result["cause_code"] == "source_column_missing"


def test_issue_kind_classification():
    assert classify_issue({"kind": "stale_refresh"})["cause_code"] == "stale_refresh"
    assert classify_issue({"kind": "never_refreshed"})["cause_code"] == "never_refreshed"
    assert classify_issue({"kind": "schedule_disabled"})["cause_code"] == "schedule_disabled"
    unknown = classify_issue({"kind": "refresh_unknown", "error_code": None, "error_message": None, "error_raw": None})
    assert unknown["cause_code"] == "refresh_status_unknown"
    failed_unknown = classify_issue(
        {
            "kind": "refresh_unknown",
            "error_code": None,
            "error_message": "Operation timed out",
            "error_raw": "Operation timed out",
        }
    )
    assert failed_unknown["cause_code"] == "query_timeout"
