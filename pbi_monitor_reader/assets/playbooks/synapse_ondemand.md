# Playbook: Azure Synapse ondemand (synapse-reader MCP)

Pair `pbimon` with the `synapse-reader` MCP (23 tools) and its local assets under
`~/.synapse-mcp/` (Knowledge Graph and Incident Memory) for datasets whose refresh
depends on Azure Synapse serverless/ondemand SQL.

## When to use

- Refresh error timeout, serverless query failure, missing external table, or
  stale data behind a Synapse view.
- Probe `error_class` in `timeout`, `not_found`, `object_missing`,
  `column_mismatch`, `auth`, `access_denied`, `stale_data`.
- Cause codes: `query_timeout`, `source_object_missing`, `source_column_mismatch`,
  `source_stale_data`, `source_authentication_failed`.

## Read-only investigation steps

1. Open the incident: `python -m pbimon incidents show <case_id>`.
2. Use `synapse-reader` MCP read-only tools:
   - `synapse_catalog_status` to confirm source mode and schema availability.
   - `synapse_tables` / `synapse_columns` for external table/view drift.
   - `synapse_view_definition` for view SQL hash and referenced objects
     (opt-in SQL reveal only when explicitly required).
   - `synapse_freshness_check` to verify dataset marker freshness.
   - `synapse_material_master`, `synapse_order_status`, `synapse_lot_trace`,
     `synapse_product_360` for bounded domain evidence tied to the failing model.
   - `synapse_memory_search` for human-confirmed precedent from
     `~/.synapse-mcp/memory`; precedent is historical, never proof of current state.
3. For timeout causes, inspect query shape and date window the model requests; the
   ondemand catalog only handles bounded reads.
4. Never run arbitrary SQL. There is no arbitrary SQL endpoint by design.

## Staged remediation

`pbimon` stages `state/fixes/<case_id>/remediation.md` with the failing object or
query shape, probe evidence, and step-by-step fix. If the issue is model-side and
`definition_path` exists, a copy of exported TMDL plus `proposed_patch.md` and
`proposed_patch.diff` is placed under `state/fixes/<case_id>/tmdl_patch/`.

Common root causes and fixes:

- Missing/renamed view or external table: restore object or update M reference
  (`source_object_missing`, `source_column_mismatch`).
- Slow serverless query: narrow the window, pre-aggregate, or optimize the view
  (`query_timeout`).
- Stale Synapse snapshot: refresh upstream ingestion/view (`source_stale_data`).
- Auth/access: fix service principal or workspace identity permissions
  (`source_authentication_failed`).

## Close the incident

```powershell
python -m pbimon incidents resolve <case_id> --cause <cause_code> --resolution <resolution_code> --notes "what fixed it"
python -m pbimon incidents verify <case_id>
```

Verification must pass against current inventory/probes before the case records a
verified revision. Never publish or refresh from `pbimon`.
