# PBI Monitor MCP (`pbi-monitor-reader`)

Read-only Power BI refresh monitor exposed over MCP stdio: Fabric inventory and
upstream probes, structural Knowledge Graph, append-only Incident Memory,
remediation playbooks, and the `pbi-refresh-triage` and `pbi-workspace-capabilities`
skills.

_Leer en español: [README.es.md](README.es.md)._

Monitors semantic models published under `reportes.magallanes@aquachile.com`.
When a refresh fails or a dataset goes stale it classifies root cause, stages
safe local fix proposals, records pending incidents, and lets agents measure
blast radius and pivot to `innova-reader` or `synapse-reader` for upstream
evidence.

## Safety

- Never triggers Power BI refreshes or publishes models.
- Never edits production data sources or live TMDL definitions.
- Never stores secrets, credentials, account keys, or tokens.
- Incident memory and playbooks are append-only SQLite with `BEFORE UPDATE` /
  `BEFORE DELETE` abort triggers; confirmed/rejected revisions require
  `decided_by = 'human'`, `cause_code`, and `resolution_code`.
- Live upstream probes require `PBI_LIVE_PROBES=1`.
- Incident-memory / playbook writes require `PBI_MEMORY_WRITE=1`.

## Runtime layout (`~/.pbi-monitor-mcp/`, outside git)

```text
~/.pbi-monitor-mcp/
  graph/current.json -> pbi-graph-v1-<hash>.sqlite
  memory/pbi_memory.db            # incident_case_revisions + pbi_incident_details + playbooks
  state/fabric_inventory.json
  state/definitions/
  state/probes/
  state/fixes/
  state/cache/
  incidents/INDEX.md + <case_id>.md
```

Override the root with `PBI_MONITOR_HOME` (or legacy `PBIMON_ROOT`). Other
env vars: `PBI_GRAPH_DB`, `PBI_MEMORY_DB`, `PBI_MEMORY_WRITE`, `PBI_LIVE_PROBES`,
`PBI_WRITE_PROBE`, `PBI_FAB_CMD`, `PBI_GRAPH_BUILD`.

## MCP tools (16)

| Tool | Purpose |
| --- | --- |
| `pbi_catalog_status` | Inventory timestamp, account, counts, auth switches |
| `pbi_datasets_list` | Datasets filtered by workspace, status, source kind |
| `pbi_dataset_360` | Full dossier: workspace, reports, schedule, refresh error, sources, probes, open incidents, staged fixes |
| `pbi_refresh_failures` | Ranked failing/stale datasets with `cause_code`, `resolution_code`, staleness age |
| `pbi_probe_dataset` | On-demand read-only upstream probe (`PBI_LIVE_PROBES=1`) |
| `pbi_workspace_capabilities` | Per-workspace capacity, role, `updateDefinition` support, refresh quota |
| `pbi_excel_access` | Graph workbook read check + opt-in write probe (`PBI_LIVE_PROBES=1`, `PBI_WRITE_PROBE=1`) |
| `pbi_run_monitor` | Read-only monitor cycle (skip_collect default), pending incidents, report, KG rebuild |
| `pbi_graph_status` | Snapshot schema version, build time, node/edge counts by kind |
| `pbi_graph_search` | FTS5 + exact/substring search across nodes |
| `pbi_graph_neighbors` | Direct edges for one node |
| `pbi_graph_impact` | Blast radius (reverse), lineage (forward), both, or shortest path |
| `pbi_memory_search` | Search historical PBI refresh incidents |
| `pbi_memory_record` | Append pending/confirmed/rejected incident revision (`PBI_MEMORY_WRITE=1`) |
| `pbi_playbook_search` | Search confirmed remediation playbooks |
| `pbi_playbook_record` | Append playbook revision (`PBI_MEMORY_WRITE=1`) |

## Knowledge Graph

Nodes: `workspace`, `report`, `dataset`, `model_table`, `sql_host`,
`sql_object`, `synapse_view`, `sharepoint_file`, `excel_sheet`, `pbi_dataset`,
`gateway`, `other_source`.

Edges (all carry `impact_forward` / `impact_reverse` flags):
`belongs_to_workspace`, `uses_dataset`, `has_table`, `reads_from`,
`contains_sheet`, `hosted_on`, `uses_gateway`.

`sql_object` nodes on `historico_magallanes` carry
`cross_kg_ref=innova:table:<name>`; Synapse views carry
`cross_kg_ref=synapse:view:<schema>.<view>` so agents can pivot to the
`innova-reader` / `synapse-reader` MCPs.

Build/rebuild the snapshot:

```powershell
$env:PYTHONPATH = "C:\Users\SEBASTIAN.ALMONACID\Desktop\PBI Monitor MCP"
python -X utf8 -m pbi_monitor_reader.kg_build
```

`pbi_graph_impact` accepts an exact node id or friendly selectors such as
`172.18.121.125`, `proc_packs`, `IND.vMB51Consumos`, or
`CONTRASTACION BALANZAS DINAMICAS MAGALLANES.xlsx`.

## Run the MCP server

```powershell
$env:PYTHONPATH = "C:\Users\SEBASTIAN.ALMONACID\Desktop\PBI Monitor MCP"
python -X utf8 -m pbi_monitor_reader.server
```

Optional self-check without starting the stdio loop:

```powershell
python -X utf8 -m pbi_monitor_reader.server --check
```

### Registering in T3 Code / OpenCode

Server name: `pbi-monitor-reader`. Command: `python`. Args:
`["-X", "utf8", "-m", "pbi_monitor_reader.server"]`. Env: `PYTHONPATH` pointing
at the repository path; optional `PBI_MONITOR_HOME`, `PBI_LIVE_PROBES=1`,
`PBI_MEMORY_WRITE=1`.

## CLI (`pbimon` / `python -m pbi_monitor_reader`)

```powershell
python -X utf8 -m pbi_monitor_reader status
python -X utf8 -m pbi_monitor_reader run --dry-run --fixture-inventory <path> --fixture-probes-dir <dir>
python -X utf8 -m pbi_monitor_reader incidents list --status pending
python -X utf8 -m pbi_monitor_reader incidents show <case_id>
python -X utf8 -m pbi_monitor_reader incidents resolve <case_id> --cause <cause_code> --resolution <resolution_code> --notes "..."
```

Console entry points: `pbi-monitor-mcp`, `pbi-monitor-reader`, `pbimon`,
`pbi-monitor`.

## Install & test

```powershell
python -m pip install --user -e .
$env:PYTHONPATH = "."
python -X utf8 -m pytest tests -v
```

## Skill

`skills/pbi-refresh-triage/SKILL.md` (also installed into the user's OpenCode,
Claude, and Gemini skill directories) teaches the cross-MCP triage protocol:
start from `pbi_refresh_failures` / `pbi_dataset_360`, measure blast radius with
`pbi_graph_impact`, pivot to `innova-reader` / `synapse-reader` /
`pbi_probe_dataset`, check `pbi_memory_search` + `pbi_playbook_search`, stage
safe fixes only, then ask the human before `pbi_memory_record(status="confirmed",
decided_by="human")`.

## Layout

- `pbi_monitor_reader/config.py` - paths, account, thresholds, env overrides.
- `pbi_monitor_reader/fabric/` - read-only Fabric collector + TMDL M parser.
- `pbi_monitor_reader/probes/` - read-only SQL / Synapse / SharePoint Excel probes.
- `pbi_monitor_reader/incidents/` - detect, classify, store, fixer, report.
- `pbi_monitor_reader/kg_*.py` - Knowledge Graph model, SQLite, build, query, traversal.
- `pbi_monitor_reader/incident_memory*.py` - validation + append-only SQLite incident memory.
- `pbi_monitor_reader/playbook*.py` - validators + append-only SQLite playbooks.
- `pbi_monitor_reader/adapter.py` - catalog, dossier, failures, probe, monitor cycle.
- `pbi_monitor_reader/capabilities.py` - workspace capability checks and Graph Excel access probe.
- `pbi_monitor_reader/server.py` - 16-tool MCP stdio server.
- `playbooks/` - operational remediation runbooks (mirrored in package assets).
- `skills/pbi-refresh-triage/SKILL.md` - triage skill.
- `skills/pbi-workspace-capabilities/SKILL.md` - write-path capability skill.
