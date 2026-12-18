---
name: pbi-refresh-triage
description: "Use when triaging Power BI refresh failures or stale datasets with the pbi-monitor-reader MCP: classify cause, measure blast radius, pivot to innova-reader or synapse-reader, and record human-confirmed incidents."
version: 1.0.0
---

# PBI Refresh Triage (pbi-monitor-reader MCP)

Use this skill when a Power BI dataset refresh fails, goes stale, or never
refreshes, and the `pbi-monitor-reader` MCP server is available.

## Safety boundary

- `pbi-monitor-reader` is **read-only** against Power BI Service, SQL Server,
  Azure Synapse, SharePoint, and OneDrive. It never triggers refreshes, never
  publishes models, and never edits production data sources or live TMDL.
- Never write to production SQL, SharePoint workbooks, or Power BI Service on
  your own. Stage safe local proposals only (`state/fixes/<case_id>/`).
- Never paste secrets, tokens, passwords, or connection strings into any tool
  argument or incident text.
- Live upstream probes require `PBI_LIVE_PROBES=1`; memory/playbook writes
  require `PBI_MEMORY_WRITE=1`. Without them, report the gate instead of
  looping.
- Memory and playbooks are historical precedent only. They never prove the
  current root cause.

## Triage protocol

1. **Start with the failure list.**
   - Call `pbi_refresh_failures` (optionally filter by `workspace`).
   - Pick the target dataset and call `pbi_dataset_360` with its name or id.
   - Capture: workspace, reports, schedule, last refresh status/error,
     `cause_code`/`resolution_code`, `error_message`, `age_hours`,
     `datasources`, M `sources`, probe results, open incidents, staged fixes.

2. **Measure blast radius.**
   - Call `pbi_graph_impact` with the failing source selector:
     - SQL host or table: `172.18.121.125`, `proc_packs`
     - Synapse view: `IND.vMB51Consumos`
     - Excel workbook: `CONTRASTACION BALANZAS DINAMICAS MAGALLANES.xlsx`
     - or the dataset node from `pbi_dataset_360.graph_node_hint`.
   - Default `mode="reverse"` returns impacted `model_table`, `dataset`,
     `report`, and `workspace` nodes. Use `mode="forward"` for upstream
     lineage and `pbi_graph_search` / `pbi_graph_neighbors` for detail.
   - Record which reports/users are affected before proposing remediation.

3. **Pivot to the upstream specialist MCP.**
   - If impacted SQL objects carry `cross_kg_ref=innova:table:<name>` (server
     `172.18.121.125`, database `historico_magallanes`), use `innova-reader`
     (`sql_tables`, `sql_columns`, `sql_count`, `product_360`, `lot_lookup`,
     `innova_graph_search`) and its local memory/graph.
   - If impacted objects are Synapse views (`cross_kg_ref=synapse:view:<schema>.<view>`,
     `source_kind=synapse` / `synapse_ondemand` playbook), use
     `synapse-reader` (`synapse_catalog_status`, `synapse_tables`,
     `synapse_columns`, `synapse_view_definition`, `synapse_freshness_check`).
   - If `source_kind=sharepoint_excel` or a local `file` workbook is affected,
     inspect the workbook/sheet/columns with `pbi_probe_dataset`
     (`kind="sharepoint_excel"`) when live probes are enabled.
   - If the error is gateway, credential, IP allowlist, or auth related, follow
     the `gateway_credentials` playbook.

4. **Check precedents and playbooks.**
   - `pbi_memory_search` with `dataset`, `cause_code`, `status="confirmed"`,
     `query`, or `case_id` (+ `include_history=true`) for human-confirmed
     precedent.
   - `pbi_playbook_search` with `cause_code`, `source_kind`, or `keyword` for
     remediation steps.

5. **Stage safe fixes, then confirm with a human.**
   - Propose exact, minimal remediation steps (source repair, schedule fix,
     credential re-authentication, query optimization, TMDL change reviewed by
     the owner). Do not execute writes against production sources or Power BI
     Service.
   - Ask the human to confirm the root cause and resolution before recording.
     Only after explicit confirmation call `pbi_memory_record` with
     `status="confirmed"` (or `"rejected"`), `cause_code`,
     `resolution_code`, and `decided_by="human"`.
   - Use `pbi_run_monitor` (default `skip_collect=true`) to refresh pending
     incidents, stage local fixes, regenerate reports, and rebuild the graph.

## Quick tool map

| Tool | Purpose |
| --- | --- |
| `pbi_catalog_status` | Inventory timestamp, account, counts, auth switches |
| `pbi_datasets_list` | Filter datasets by workspace/status/source kind |
| `pbi_dataset_360` | Full dossier for one dataset |
| `pbi_refresh_failures` | Ranked failing/stale datasets with classification |
| `pbi_probe_dataset` | On-demand read-only upstream probe (`PBI_LIVE_PROBES=1`) |
| `pbi_workspace_capabilities` | Workspace capacity, role, `updateDefinition` support, refresh quota, write path |
| `pbi_excel_access` | Excel read check and opt-in write probe via Graph (`PBI_LIVE_PROBES=1`, `PBI_WRITE_PROBE=1`) |
| `pbi_run_monitor` | Read-only monitor cycle + pending incidents + KG rebuild |
| `pbi_graph_status` / `pbi_graph_search` / `pbi_graph_neighbors` | Inspect KG |
| `pbi_graph_impact` | Blast radius / lineage / shortest path |
| `pbi_memory_search` / `pbi_memory_record` | Incident precedent (write gated) |
| `pbi_playbook_search` / `pbi_playbook_record` | Remediation playbooks (write gated) |

## Cause → playbook → specialist

- `source_unreachable`, `source_authentication_failed`, `source_access_denied`,
  `source_object_missing`, `source_column_missing`, `source_column_mismatch`,
  `source_stale_data` on `historico_magallanes` → playbook
  `sql_historico_magallanes` → `innova-reader`.
- `query_timeout`, `source_object_missing`, `source_column_mismatch`,
  `source_stale_data` on `ondemand` → playbook `synapse_ondemand` →
  `synapse-reader`.
- `source_sheet_or_table_missing`, `data_format_error`, `source_bad_values`,
  Excel column mismatches → playbook `sharepoint_excel` → `pbi_probe_dataset`.
- `credentials_expired`, `gateway_refresh_failure`, `gateway_timeout`,
  connectivity/auth → playbook `gateway_credentials`.
