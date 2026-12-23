# PBI Monitor MCP (`pbi-monitor-reader`)

Read-only Power BI refresh monitor exposed over MCP stdio: Fabric inventory and
upstream probes, structural Knowledge Graph, append-only Incident Memory,
remediation playbooks, and the `pbi-refresh-triage` and `pbi-workspace-capabilities`
skills.

_Leer en español: [README.md](README.md)._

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
env vars: `PBI_LIVE_PROBES`, `PBI_WRITE_PROBE`, `PBI_MEMORY_WRITE`, `PBI_FAB_CMD`,
`PBI_GRAPH_DB`, `PBI_MEMORY_DB`; legacy `PBIMON_*` aliases are still supported
(`PBIMON_ACCOUNT`, `PBIMON_STALE_HOURS`, `PBIMON_SCHEDULE_GRACE_HOURS`,
`PBIMON_STATE_DIR`, `PBIMON_INCIDENTS_DIR`, `PBIMON_FIXES_DIR`,
`PBIMON_INVENTORY_PATH`, `PBIMON_PROBES_DIR`, `PBIMON_FAB_CMD`,
`PBIMON_DB_PATH`).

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

## Install

```powershell
pip install -e ".[probes]"   # optional probes: pyodbc + openpyxl
```

Installed console scripts: `pbi-monitor` (unified CLI), `pbi-monitor-mcp` /
`pbi-monitor-reader` (MCP stdio server), and `pbimon` (legacy alias).

## Run the MCP server

```powershell
pbi-monitor-mcp             # stdio loop
pbi-monitor-mcp --check     # self-check without starting the stdio loop
pbi-monitor-mcp --demo      # demo mode (synthetic catalog, no network)
pbi-monitor-mcp --version
```

### Registering in T3 Code / OpenCode

Server name: `pbi-monitor-reader`. Command: `pbi-monitor-mcp` (or
`python -X utf8 -m pbi_monitor_reader.server` with `PYTHONPATH`). Env:
optional `PBI_MONITOR_HOME`, `PBI_LIVE_PROBES=1`, `PBI_WRITE_PROBE=1`,
`PBI_MEMORY_WRITE=1`.

## Unified CLI (`pbi-monitor`)

```powershell
pbi-monitor --describe
pbi-monitor [--demo] doctor
pbi-monitor [--demo] --format table|json|csv|jsonl call <tool> [--arg KEY=VALUE]
pbi-monitor kg-build
pbi-monitor run
pbi-monitor status --format json
pbi-monitor incidents list --status pending --format json
pbi-monitor incidents show <case_id>
pbi-monitor incidents resolve <case_id> --cause <code> --resolution <code> --notes "..."
pbi-monitor pbip analyze <pbip_folder>
pbi-monitor pbip diff <pbip_folder> <exported_definitions>
```

## Windows Task Scheduler (recipe)

```powershell
$action  = New-ScheduledTaskAction -Execute "pbi-monitor" -Argument "run"
$trigger = New-ScheduledTaskTrigger -Daily -At 06:30
Register-ScheduledTask -TaskName "PBI Monitor run" -Action $action -Trigger $trigger `
    -Description "Read-only Power BI refresh monitoring"
```

The `run` cycle is read-only: it collects inventory, detects failures, leaves
`pending` incidents, and refreshes the KG. It never triggers refreshes or edits
sources.

## Migration / deprecation

The standalone `pbi-monitor` (`v0.1.0`) folder is **superseded** by this
package: its runtime state moved to `~/.pbi-monitor-mcp/` and its CLI was
absorbed into `pbi-monitor`. The `pbimon` and `pbi-monitor-reader` console
scripts remain as backward-compatible aliases. See [CHANGELOG.md](CHANGELOG.md).

## Tests

```powershell
$env:PYTHONPATH = "."
python -X utf8 -m pytest tests -q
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
- `pbi_monitor_reader/server.py`, `tool_meta.py`, `demo.py` - 16-tool MCP stdio server with `ToolAnnotations`, `isError`, and `--demo` mode.
- `pbi_monitor_reader/cli.py`, `__main__.py` - unified CLI (`--describe`, `doctor`, `call`, `kg-build`, `run`, `status`, `incidents`).
- `playbooks/` - operational remediation runbooks (mirrored in package assets).
- `skills/pbi-refresh-triage/SKILL.md` - triage skill.
- `skills/pbi-workspace-capabilities/SKILL.md` - write-path capability skill.
