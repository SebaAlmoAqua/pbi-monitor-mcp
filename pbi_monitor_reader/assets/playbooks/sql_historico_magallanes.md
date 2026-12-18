# Playbook: SQL historico_magallanes (innova-reader MCP)

Pair `pbimon` with the global `innova-reader` MCP (33 tools) and its local assets
under `~/.innova-mcp/` (Knowledge Graph and Incident Memory) to diagnose refresh
failures caused by the historical SQL source.

## When to use

- Probe `error_class` in `connectivity`, `auth`, `access_denied`, `not_found`,
  `object_missing`, `column_mismatch`, `type_error`, `bad_values`, `stale_data`.
- Refresh errors mentioning `DataSource.Error`, missing SQL objects, or timeouts.
- Cause codes: `source_unreachable`, `source_authentication_failed`,
  `source_access_denied`, `source_object_missing`, `source_column_missing`,
  `source_column_mismatch`, `source_stale_data`, `query_timeout`.

## Read-only investigation steps

1. Load `pbimon` incident context:
   `python -m pbimon incidents show <case_id>`
2. Use `innova-reader` MCP read-only tools to inspect the target object:
   - `sql_tables` / `sql_columns` for schema drift (`column_mismatch`).
   - `sql_count` for bounded row-count sanity (approximate, not proof of freshness).
   - `product_360` / `material_lookup` / `lot_lookup` for domain evidence when the
     failing model table maps to material/lot/order data.
3. Check upstream freshness:
   - `innova_graph_status` / `innova_graph_search` in `~/.innova-mcp` to locate
     the dataset's source objects and related incident history.
   - `incident_memory_search` in `~/.innova-mcp/memory/incident_memory.db` for
     human-confirmed precedent (historical routing hint, never proof alone).
4. Verify connectivity/auth/access from the same network path as the gateway/probe
   machine; never assume the analyst workstation equals the refresh identity.
5. Do not execute arbitrary SQL: use only the bounded read-only MCP tools.

## Staged remediation

`pbimon` writes `state/fixes/<case_id>/remediation.md` with the failing target,
evidence, and steps. For schema drift (`column_mismatch`, `source_column_missing`),
`pbimon` also stages `tmdl_patch/` + `proposed_patch.diff` when `definition_path`
exists in the inventory.

Typical fixes by owner:

- `source`: restore/rename column or object, refresh upstream ETL, correct bad values.
- `infra`: verify SQL server reachability, firewall, gateway path.
- `model`: align M query/column reference, add defensive typing, republish under
  normal change approval (never from `pbimon`).

## Close the incident

After remediation is applied and verified in the source:

```powershell
python -m pbimon incidents resolve <case_id> --cause <cause_code> --resolution <resolution_code> --notes "what fixed it"
python -m pbimon incidents verify <case_id>
```

`verify` checks current inventory/probes and appends verification only when healthy.
All revisions are append-only; never edit `state/incidents.db` manually.
