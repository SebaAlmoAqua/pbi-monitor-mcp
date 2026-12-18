# AGENTS.md - pbi-monitor-mcp

## Purpose

`pbi-monitor-reader` is a read-only Power BI Service monitor MCP server plus
CLI (`pbimon`) for semantic models published under
`reportes.magallanes@aquachile.com`. It detects failed/stale refreshes,
correlates read-only upstream probes, classifies root cause, stages safe fixes
locally, maintains an append-only incident memory and playbooks, and serves a
structural Knowledge Graph.

## Hard Rules

- NEVER trigger a refresh or publish to Power BI Service.
- NEVER edit production data sources or live TMDL/model definitions.
- NEVER store secrets, credentials, account keys, or tokens in files or reports.
- NEVER modify `pbi_memory.db` rows in place: append-only triggers enforce this.
- Confirmed/rejected incident or playbook revisions require
  `decided_by = 'human'` and (for incidents) `cause_code` + `resolution_code`.
- Runtime state lives outside git under `~/.pbi-monitor-mcp` (override with
  `PBI_MONITOR_HOME`). Never commit `state/`, `*.db`, `*.sqlite`, `*.log`.
- `PBI_LIVE_PROBES=1` gates live upstream probes; `PBI_MEMORY_WRITE=1` gates
  incident-memory and playbook writes.
- All code, comments, identifiers, docs, and commits are English. Never add
  Co-Authored-By or AI attribution; use conventional commits.
- Keep the MCP surface at 16 tools; avoid tool bloat.

## Commands

```powershell
$env:PYTHONPATH = "."
python -X utf8 -m pytest tests -v
python -X utf8 -m pbi_monitor_reader.kg_build
python -X utf8 -m pbi_monitor_reader.server --check
python -X utf8 -m pbi_monitor_reader status
```

## Key Files

- `pbi_monitor_reader/config.py` - paths, account, thresholds, env overrides.
- `pbi_monitor_reader/incidents/store.py` - append-only incident store; case IDs
  `pbi_<yyyymmdd>_<dataset-slug>_<cause_code>`.
- `pbi_monitor_reader/incidents/classify.py` - ordered refresh/probe rule tables.
- `pbi_monitor_reader/incidents/fixer.py` - local safe-fix staging.
- `pbi_monitor_reader/incident_memory*.py` - searchable append-only memory schema.
- `pbi_monitor_reader/playbook*.py` - searchable append-only playbooks + 4 seeds.
- `pbi_monitor_reader/kg_*.py` - Knowledge Graph build/query/traversal.
- `pbi_monitor_reader/adapter.py` - inventory/probes/failures/monitor cycle.
- `pbi_monitor_reader/capabilities.py` - workspace capability checks and Graph Excel access probe.
- `pbi_monitor_reader/server.py` - 16-tool MCP stdio server.
- `playbooks/` - operational runbooks (mirrored in package assets).
- `skills/pbi-refresh-triage/SKILL.md` - cross-MCP triage skill.
- `skills/pbi-workspace-capabilities/SKILL.md` - write-path capability skill.

## Workflow Notes

1. Detection findings are grouped per `(dataset_id, cause_code)`.
2. Re-running while a case is pending appends a revision to the same case.
3. `incidents resolve` appends a human-confirmed revision.
4. Fix staging never applies changes; it only copies/proposes under `state/fixes/`.
5. `pbi_graph_impact` reverse mode is the blast radius: source -> model tables ->
   datasets -> reports/workspaces. Cross-KG refs point to `innova-reader` and
   `synapse-reader`.
