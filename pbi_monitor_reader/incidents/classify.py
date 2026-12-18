"""Rule-based classification of Power BI refresh errors and upstream probe findings.

The rule tables are ordered and intentionally simple to extend. Every result is a
plain dict so it can be serialized into incident details and rendered in reports.
"""

from __future__ import annotations

import re
from typing import Any

# ---------------------------------------------------------------------------
# Return shape
# ---------------------------------------------------------------------------


def _result(
    *,
    rule_id: str,
    cause_code: str,
    resolution_code: str,
    severity: str,
    owner: str,
    title: str,
    explanation: str,
    fix_steps: list[str],
) -> dict[str, Any]:
    return {
        "rule_id": rule_id,
        "cause_code": cause_code,
        "resolution_code": resolution_code,
        "severity": severity,
        "owner": owner,
        "title": title,
        "explanation": explanation,
        "fix_steps": list(fix_steps),
    }


# ---------------------------------------------------------------------------
# Refresh error rules (checked top to bottom)
# ---------------------------------------------------------------------------

_REFRESH_RULES: list[dict[str, Any]] = [
    {
        "rule_id": "refresh_formula_firewall",
        "pattern": re.compile(r"formula\.firewall|formula firewall", re.IGNORECASE),
        "cause_code": "query_folding_firewall",
        "resolution_code": "refactor_m_query_staging",
        "severity": "medium",
        "owner": "model",
        "title": "M query blocked by Formula.Firewall",
        "explanation": (
            "Power BI detected that a single M query references multiple data sources or "
            "query steps in a way that cannot be folded or evaluated safely by the gateway."
        ),
        "fix_steps": [
            "Split the M query into separate staging queries so each query references one data source.",
            "Mark staging queries as 'Enable load' only when needed; use Reference instead of Duplicate.",
            "Remove cross-source joins from the same query or move the join into the upstream source.",
            "Export the TMDL/model definition, apply the staged query refactor, and republish during a change window.",
        ],
    },
    {
        "rule_id": "refresh_credentials",
        "pattern": re.compile(
            r"credential|oauth|aadsts|authentication|login failed|sign in|signin|unauthorized|"
            r"\b401\b|account key|client secret|token.*expir|expir.*token|invalid.*password|"
            r"password.*(expir|invalid)|gateway_credential",
            re.IGNORECASE,
        ),
        "cause_code": "credentials_expired",
        "resolution_code": "reauthenticate_source_credentials",
        "severity": "high",
        "owner": "source",
        "title": "Data source credentials are invalid or expired",
        "explanation": (
            "The Power BI dataset credentials for the upstream source are missing, expired, "
            "or rejected by the source system."
        ),
        "fix_steps": [
            "Open the dataset settings in Power BI Service and inspect Data source credentials.",
            "Reauthenticate the affected source (OAuth / service principal / SQL credentials).",
            "If the source is reached through a gateway, verify the gateway credentials mapping for the dataset owner.",
            "Trigger a manual refresh for the dataset and confirm the credential error clears.",
        ],
    },
    {
        "rule_id": "refresh_column_missing",
        "pattern": re.compile(
            r"(expression\.error|datasource\.error|dataformat\.error).*column|"
            r"column.*(wasn't found|was not found|not found|does not exist|doesn't exist|missing)|"
            r"the column\s+'[^']+'\s+of the table",
            re.IGNORECASE,
        ),
        "cause_code": "source_column_missing",
        "resolution_code": "align_model_and_source_columns",
        "severity": "high",
        "owner": "source",
        "title": "Referenced column is missing at the source",
        "explanation": (
            "A column referenced by the model's M query or table schema no longer exists in "
            "the upstream source (renamed, removed, or the wrong sheet/table is selected)."
        ),
        "fix_steps": [
            "Inspect the source (SharePoint/OneDrive Excel sheet or SQL view/table) and confirm whether the column was renamed or removed.",
            "If the source was renamed, either restore the original header or update the M query column reference.",
            "For Excel sources, check the selected sheet/table and the header row for the exact column name.",
            "Stage the TMDL patch if available, then republish the dataset or repair the source and refresh.",
        ],
    },
    {
        "rule_id": "refresh_sheet_or_table_missing",
        "pattern": re.compile(
            r"expression\.error.*(sheet|worksheet|table|key).*(wasn't found|was not found|not found|does not exist|doesn't exist|missing)|"
            r"key didn't match any rows|the (sheet|table|worksheet)\s+'[^']+'.*(wasn't found|not found)",
            re.IGNORECASE,
        ),
        "cause_code": "source_sheet_or_table_missing",
        "resolution_code": "restore_or_update_source_table_reference",
        "severity": "high",
        "owner": "source",
        "title": "Source sheet or table was not found",
        "explanation": (
            "The upstream workbook sheet, Excel table, or SQL table/view referenced by the M "
            "query was renamed, deleted, or is not visible with the current credentials."
        ),
        "fix_steps": [
            "Open the upstream source and confirm that the referenced sheet, Excel table, or SQL object exists.",
            "If the item was renamed, restore the original name or update the M query navigation step.",
            "For Excel files, confirm the sheet is not hidden and that the table name matches exactly.",
            "Refresh the dataset after the source or query reference is corrected.",
        ],
    },
    {
        "rule_id": "refresh_data_format",
        "pattern": re.compile(r"dataformat\.error|data format error|cannot convert|failed to convert", re.IGNORECASE),
        "cause_code": "data_format_error",
        "resolution_code": "clean_or_cast_source_values",
        "severity": "high",
        "owner": "source",
        "title": "Source values cannot be converted to the expected type",
        "explanation": (
            "The refresh failed while converting a source value. A cell contains an unexpected "
            "value (text in a numeric/date column, blank header, mixed locale) for the declared type."
        ),
        "fix_steps": [
            "Identify the offending column and row from the error message and source data.",
            "Clean the source value or add an explicit type conversion with a defensive fallback in M.",
            "Replace ambiguous locale conversions with an explicit locale argument where needed.",
            "Stage the proposed TMDL/M patch if available, then refresh and verify the error clears.",
        ],
    },
    {
        "rule_id": "refresh_capacity_throttling",
        "pattern": re.compile(
            r"capacity|throttl|\b429\b|too many requests|resource.*limit|overloaded|exceeded.*limit",
            re.IGNORECASE,
        ),
        "cause_code": "capacity_throttling",
        "resolution_code": "adjust_capacity_or_refresh_schedule",
        "severity": "high",
        "owner": "infra",
        "title": "Fabric capacity throttling or resource limit",
        "explanation": (
            "The refresh was rejected or interrupted by capacity throttling or a Fabric/Power BI "
            "resource limit, often due to concurrent refreshes or an undersized capacity."
        ),
        "fix_steps": [
            "Check Fabric capacity utilization and refresh concurrency around the failure window.",
            "Stagger dataset refresh schedules to avoid overlapping heavy refreshes.",
            "Reduce refresh scope (incremental refresh, fewer partitions) or scale the capacity.",
            "Retry the refresh once capacity utilization has normalized.",
        ],
    },
    {
        "rule_id": "refresh_memory_limit",
        "pattern": re.compile(r"out of memory|\boom\b|memory.*limit|exceeded.*memory", re.IGNORECASE),
        "cause_code": "capacity_memory_limit",
        "resolution_code": "reduce_model_or_scale_capacity",
        "severity": "high",
        "owner": "infra",
        "title": "Refresh exceeded memory limits",
        "explanation": (
            "The refresh engine ran out of memory while processing the dataset, typically due to "
            "large table scans, high cardinality, or insufficient capacity."
        ),
        "fix_steps": [
            "Review the largest tables and remove unnecessary columns/rows from the model query.",
            "Consider incremental refresh or upstream aggregation to reduce refresh volume.",
            "Scale up the capacity or run the refresh during a low-utilization window.",
            "Retry the refresh and monitor capacity memory metrics.",
        ],
    },
    {
        "rule_id": "refresh_gateway_timeout",
        "pattern": re.compile(r"dm_gwpipeline_gateway_timeout|gateway.*(timeout|timed out|time out)", re.IGNORECASE),
        "cause_code": "gateway_timeout",
        "resolution_code": "check_gateway_and_source_timeout",
        "severity": "high",
        "owner": "infra",
        "title": "On-premises data gateway refresh timed out",
        "explanation": (
            "The refresh timed out inside the gateway path, typically due to a slow source "
            "query or gateway resource saturation."
        ),
        "fix_steps": [
            "Measure the source query duration directly against the upstream source.",
            "Check gateway machine health and concurrent refresh load during the failure window.",
            "Optimize the source query or extend the gateway/dataset timeout as appropriate.",
            "Retry the refresh and confirm it completes.",
        ],
    },
    {
        "rule_id": "refresh_timeout",
        "pattern": re.compile(r"timeout|timed out|time out", re.IGNORECASE),
        "cause_code": "query_timeout",
        "resolution_code": "optimize_source_query_or_extend_timeout",
        "severity": "medium",
        "owner": "source",
        "title": "Refresh or source query timed out",
        "explanation": (
            "The source query or gateway call did not complete within the allowed timeout. "
            "Typical causes are slow SQL views, missing indexes, or large SharePoint files."
        ),
        "fix_steps": [
            "Run the underlying query directly against the source and measure execution time.",
            "Optimize the source query (indexes, pre-aggregated view, filter window).",
            "If the query is legitimately long, raise the refresh timeout for the dataset.",
            "Retry the refresh after the source optimization.",
        ],
    },
    {
        "rule_id": "refresh_access_denied",
        "pattern": re.compile(
            r"access.*denied|permission|forbidden|\b403\b|not authorized|insufficient privilege",
            re.IGNORECASE,
        ),
        "cause_code": "source_access_denied",
        "resolution_code": "grant_source_access",
        "severity": "high",
        "owner": "source",
        "title": "Access denied by the upstream source",
        "explanation": (
            "The identity used by the dataset or gateway does not have permission to read the "
            "requested source object."
        ),
        "fix_steps": [
            "Identify the identity used for refresh (dataset owner, service principal, gateway account).",
            "Grant read access to the affected database, view, SharePoint site, or file.",
            "Re-test the source connection in dataset settings.",
            "Refresh the dataset and confirm access errors are gone.",
        ],
    },
    {
        "rule_id": "refresh_gateway_generic",
        "pattern": re.compile(r"dm_gwpipeline_gateway_|gateway.*(fail|error|unavailable)", re.IGNORECASE),
        "cause_code": "gateway_refresh_failure",
        "resolution_code": "inspect_gateway_and_retry",
        "severity": "high",
        "owner": "infra",
        "title": "On-premises data gateway refresh failure",
        "explanation": (
            "The refresh failed inside the on-premises data gateway path. This can be caused by "
            "gateway service health, credential mapping, network reachability, or a timeout."
        ),
        "fix_steps": [
            "Check the gateway cluster status and the gateway logs for the refresh request ID.",
            "Confirm the dataset is bound to the correct gateway and that the gateway account can reach the source.",
            "Validate gateway credentials mapping for the dataset owner.",
            "Retry the refresh and escalate to the gateway administrator if the failure repeats.",
        ],
    },
    {
        "rule_id": "refresh_source_object_missing",
        "pattern": re.compile(
            r"(datasource\.error|source).*(not found|does not exist|doesn't exist)|"
            r"invalid object name|the table .* (does not exist|not found)",
            re.IGNORECASE,
        ),
        "cause_code": "source_object_missing",
        "resolution_code": "restore_source_object",
        "severity": "high",
        "owner": "source",
        "title": "Upstream database object is missing",
        "explanation": (
            "The source server is reachable but the referenced table, view, or schema object "
            "does not exist or is not visible to the refresh identity."
        ),
        "fix_steps": [
            "Connect read-only to the source and verify the referenced object name and schema.",
            "Restore or recreate the missing object, or update the M query to the current object name.",
            "Confirm the refresh identity has permission to see the object.",
            "Refresh the dataset and re-run upstream probes.",
        ],
    },
    {
        "rule_id": "refresh_datasource_generic",
        "pattern": re.compile(
            r"datasource\.error|data source error|couldn't connect|could not connect|connection.*(fail|error)",
            re.IGNORECASE,
        ),
        "cause_code": "source_connectivity_error",
        "resolution_code": "verify_source_connectivity",
        "severity": "high",
        "owner": "infra",
        "title": "Could not connect to the upstream data source",
        "explanation": (
            "The refresh could not open a connection to the upstream source. Possible causes are "
            "network/firewall changes, source downtime, or an invalid server/database reference."
        ),
        "fix_steps": [
            "Verify the source server is online and reachable from the gateway or Fabric network path.",
            "Confirm the server/database/URL in the dataset source settings is still correct.",
            "Run the upstream probe for this dataset to capture the concrete connectivity failure.",
            "Fix the network or source availability issue, then refresh the dataset.",
        ],
    },
    {
        "rule_id": "refresh_expression_generic",
        "pattern": re.compile(r"expression\.error|m expression|query step", re.IGNORECASE),
        "cause_code": "m_expression_error",
        "resolution_code": "review_m_query_expression",
        "severity": "medium",
        "owner": "model",
        "title": "M query expression failed",
        "explanation": (
            "The refresh failed while evaluating an M expression. The exact failing step is in "
            "the error message and should be reviewed in the exported TMDL/model definition."
        ),
        "fix_steps": [
            "Locate the failing step named in the error message inside the exported TMDL/M query.",
            "Reproduce the step with the current source schema and values.",
            "Apply a defensive type conversion or corrected reference in a staged patch.",
            "Republish the model and refresh the dataset.",
        ],
    },
]


def classify_refresh(
    error_code: str | None,
    error_message: str | None,
    error_raw: str | None = None,
) -> dict[str, Any]:
    """Classify a Power BI refresh failure from its error fields."""
    text = " ".join(str(part) for part in (error_code, error_message, error_raw) if part).strip()
    if text:
        for rule in _REFRESH_RULES:
            if rule["pattern"].search(text):
                return _result(
                    rule_id=rule["rule_id"],
                    cause_code=rule["cause_code"],
                    resolution_code=rule["resolution_code"],
                    severity=rule["severity"],
                    owner=rule["owner"],
                    title=rule["title"],
                    explanation=rule["explanation"],
                    fix_steps=rule["fix_steps"],
                )
    return _result(
        rule_id="refresh_unclassified",
        cause_code="unclassified_failure",
        resolution_code="manual_investigation",
        severity="medium",
        owner="model",
        title="Unclassified refresh failure",
        explanation="No classification rule matched the refresh error. Inspect the raw error and upstream probes.",
        fix_steps=[
            "Read the raw refresh error and inspect the dataset refresh history.",
            "Run upstream probes for the dataset to capture source-side evidence.",
            "Classify the failure and add a new rule if this error pattern repeats.",
        ],
    )


# ---------------------------------------------------------------------------
# Probe finding rules (by probe error_class)
# ---------------------------------------------------------------------------

_PROBE_RULES: dict[str, dict[str, Any]] = {
    "connectivity": {
        "cause_code": "source_unreachable",
        "resolution_code": "verify_network_and_source",
        "severity": "high",
        "owner": "infra",
        "title": "Upstream source is unreachable",
        "explanation": "The probe could not open a network connection to the upstream source.",
        "fix_steps": [
            "Confirm the source host/port or URL is reachable from the machine running the probe and from the gateway.",
            "Check VPN, firewall rules, DNS, and source service health.",
            "Retry the probe after network or source availability is restored.",
        ],
    },
    "auth": {
        "cause_code": "source_authentication_failed",
        "resolution_code": "fix_source_credentials",
        "severity": "high",
        "owner": "source",
        "title": "Upstream source authentication failed",
        "explanation": "The probe credentials or token were rejected by the upstream source.",
        "fix_steps": [
            "Validate the configured credential or token for the source.",
            "Renew expired credentials or service principal secrets.",
            "Retry the probe and confirm the connection authenticates.",
        ],
    },
    "access_denied": {
        "cause_code": "source_access_denied",
        "resolution_code": "grant_source_access",
        "severity": "high",
        "owner": "source",
        "title": "Upstream probe access denied",
        "explanation": "The probing identity lacks permission to read the target source object.",
        "fix_steps": [
            "Grant read permission on the source object to the refresh/probe identity.",
            "Re-run the probe for the affected target.",
        ],
    },
    "not_found": {
        "cause_code": "source_object_missing",
        "resolution_code": "restore_source_object",
        "severity": "high",
        "owner": "source",
        "title": "Upstream probe target not found",
        "explanation": "The referenced source object does not exist or was renamed.",
        "fix_steps": [
            "Confirm the exact object name in the source catalog.",
            "Restore the object or update the model query reference.",
        ],
    },
    "object_missing": {
        "cause_code": "source_object_missing",
        "resolution_code": "restore_source_object",
        "severity": "high",
        "owner": "source",
        "title": "Upstream probe object missing",
        "explanation": "The referenced sheet, table, view, or file is missing at the source.",
        "fix_steps": [
            "Restore the missing source object or update the model navigation step.",
            "Re-run the probe to verify the object exists.",
        ],
    },
    "column_mismatch": {
        "cause_code": "source_column_mismatch",
        "resolution_code": "align_model_columns",
        "severity": "high",
        "owner": "source",
        "title": "Source columns do not match model expectations",
        "explanation": "One or more columns expected by the model are missing or renamed at the source.",
        "fix_steps": [
            "Compare the model column list against the live source columns reported by the probe.",
            "Restore or rename the source columns, or stage the TMDL reference update.",
            "Re-run the probe and refresh the dataset.",
        ],
    },
    "type_error": {
        "cause_code": "source_type_mismatch",
        "resolution_code": "fix_source_data_types",
        "severity": "high",
        "owner": "source",
        "title": "Source data types do not match the model",
        "explanation": "The probe found values or columns whose data type conflicts with the model definition.",
        "fix_steps": [
            "Inspect the affected column and rows identified in probe evidence.",
            "Add explicit type conversion with defensive fallback in M or clean the source values.",
            "Re-run the probe and refresh the dataset.",
        ],
    },
    "bad_values": {
        "cause_code": "source_bad_values",
        "resolution_code": "clean_source_data",
        "severity": "medium",
        "owner": "source",
        "title": "Source contains invalid or unexpected values",
        "explanation": "The probe detected invalid, null, mixed, or out-of-domain values in the source.",
        "fix_steps": [
            "Inspect the bad cells/rows listed in the probe evidence.",
            "Correct the source data or add validation at the source ingestion step.",
            "Re-run the probe to confirm values are clean.",
        ],
    },
    "stale_data": {
        "cause_code": "source_stale_data",
        "resolution_code": "refresh_upstream_pipeline",
        "severity": "medium",
        "owner": "source",
        "title": "Upstream data is stale",
        "explanation": "The source is reachable but its newest data is older than expected.",
        "fix_steps": [
            "Check the upstream ingestion or ETL pipeline schedule and last successful run.",
            "Refresh the upstream source so fresh rows are available.",
            "Re-run the probe and refresh the Power BI dataset.",
        ],
    },
    "timeout": {
        "cause_code": "query_timeout",
        "resolution_code": "optimize_source_query_or_extend_timeout",
        "severity": "medium",
        "owner": "source",
        "title": "Upstream probe timed out",
        "explanation": "The probe query exceeded its allowed execution window.",
        "fix_steps": [
            "Measure the source query duration directly.",
            "Optimize the source query or narrow the probe filter window.",
            "Re-run the probe after optimization.",
        ],
    },
    "unknown": {
        "cause_code": "unclassified_failure",
        "resolution_code": "manual_investigation",
        "severity": "medium",
        "owner": "model",
        "title": "Unclassified upstream probe failure",
        "explanation": "The probe reported a failure with no specific error class.",
        "fix_steps": [
            "Inspect the probe evidence manually.",
            "Identify the failing source object and remediate or extend the probe classifier.",
        ],
    },
}

_FALLBACK_PROBE_RULE: dict[str, Any] = {
    "cause_code": "unclassified_failure",
    "resolution_code": "manual_investigation",
    "severity": "medium",
    "owner": "model",
    "title": "Unclassified upstream probe failure",
    "explanation": "The probe error class is not mapped yet.",
    "fix_steps": [
        "Inspect the probe evidence manually.",
        "Add a mapping for this error_class if it repeats.",
    ],
}


def classify_probe_result(result: dict[str, Any]) -> dict[str, Any]:
    """Classify a single probe result dict by its error_class."""
    raw_class = result.get("error_class")
    error_class = str(raw_class).strip().lower() if raw_class else ""
    rule = _PROBE_RULES.get(error_class)
    if rule is None:
        message = result.get("message")
        if message:
            fallback = classify_refresh(None, str(message), None)
            if fallback["cause_code"] != "unclassified_failure":
                fallback["rule_id"] = f"probe_message_{fallback['rule_id']}"
                return fallback
        rule = _FALLBACK_PROBE_RULE
        rule_id = f"probe_{error_class or 'unknown'}"
    else:
        rule_id = f"probe_{error_class}"
    return _result(
        rule_id=rule_id,
        cause_code=rule["cause_code"],
        resolution_code=rule["resolution_code"],
        severity=rule["severity"],
        owner=rule["owner"],
        title=rule["title"],
        explanation=rule["explanation"],
        fix_steps=rule["fix_steps"],
    )


# ---------------------------------------------------------------------------
# Detection kind classification
# ---------------------------------------------------------------------------

_KIND_RULES: dict[str, dict[str, Any]] = {
    "stale_refresh": {
        "rule_id": "detect_stale_refresh",
        "cause_code": "stale_refresh",
        "resolution_code": "refresh_dataset_or_fix_schedule",
        "severity": "medium",
        "owner": "model",
        "title": "Dataset refresh is stale",
        "explanation": "No successful refresh completed within the configured staleness window.",
        "fix_steps": [
            "Check whether a scheduled refresh is enabled and firing for this dataset.",
            "Review the last successful refresh time and any skipped schedule windows.",
            "Trigger a manual refresh or fix the schedule, then verify freshness.",
        ],
    },
    "never_refreshed": {
        "rule_id": "detect_never_refreshed",
        "cause_code": "never_refreshed",
        "resolution_code": "configure_refresh_and_run_initial",
        "severity": "medium",
        "owner": "model",
        "title": "Dataset has never been refreshed",
        "explanation": "The dataset is refreshable but has no recorded refresh attempt.",
        "fix_steps": [
            "Configure a refresh schedule appropriate for the data source update cadence.",
            "Run an initial refresh and verify it completes successfully.",
            "Confirm the schedule is enabled and assigned to the right capacity/gateway.",
        ],
    },
    "schedule_disabled": {
        "rule_id": "detect_schedule_disabled",
        "cause_code": "schedule_disabled",
        "resolution_code": "enable_refresh_schedule",
        "severity": "medium",
        "owner": "model",
        "title": "Refresh schedule is disabled",
        "explanation": "The dataset is refreshable but its scheduled refresh is disabled.",
        "fix_steps": [
            "Confirm with the dataset owner whether the schedule was intentionally disabled.",
            "Enable the refresh schedule and set valid times/timezone.",
            "Run a manual refresh and confirm the dataset becomes fresh.",
        ],
    },
}


def classify_issue(issue: Any) -> dict[str, Any]:
    """Classify a detected Issue (or dict with the same keys)."""
    get = issue.get if isinstance(issue, dict) else lambda key, default=None: getattr(issue, key, default)
    kind = str(get("kind") or "")
    if kind == "refresh_failed":
        return classify_refresh(
            get("error_code"), get("error_message"), get("error_raw")
        )
    if kind == "refresh_unknown":
        code = get("error_code")
        message = get("error_message")
        raw = get("error_raw")
        if code or message or raw:
            result = classify_refresh(code, message, raw)
            if result["cause_code"] != "unclassified_failure":
                return result
        return _result(
            rule_id="detect_refresh_unknown",
            cause_code="refresh_status_unknown",
            resolution_code="inspect_refresh_history",
            severity="medium",
            owner="model",
            title="Refresh status is unknown",
            explanation="The latest refresh is in an unknown or cancelled state with no usable error detail.",
            fix_steps=[
                "Inspect the dataset refresh history and request ID in Power BI Service.",
                "Check Fabric capacity and gateway health for the refresh window.",
                "Retry the refresh and confirm it reaches Completed.",
            ],
        )
    rule = _KIND_RULES.get(kind)
    if rule is None:
        return classify_refresh(None, None, None)
    return _result(**rule)
