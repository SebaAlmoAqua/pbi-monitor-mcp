# Feature: workspace-capabilities (eligible workspaces + Excel write probe)

- Feature ID: workspace-capabilities
- Repo: `C:\Users\SEBASTIAN.ALMONACID\Desktop\PBI Monitor MCP` (`SebaAlmoAqua/pbi-monitor-mcp`)
- Base commit: `5cec000`
- Route: delegated direct (writer = OpenCode Go DeepSeek V4.1 Flash high)

## Objective

Put the live-verified capability checks into `pbi-monitor-reader` so any agent can ask, for every workspace: is it on a dedicated Fabric capacity, what is the monitored account's role, is `updateDefinition` supported, what refresh quota applies; and, for any Excel URL: is it readable, and (explicit opt-in) does the Graph identity have write access.

## Why

Live checks on 2026-12-18 proved:

- `Reportes Analista CP`, `Produccion Agua Mar`, `AQ_IND_MAG_Reportes` are dedicated (capacity `97E37F08-3C3B-404D-AEA6-D446CAB1BA0E`) and `reportes.magallanes` is Admin in `Reportes Analista CP` -> `updateDefinition` viable.
- `Control Produccion Informes` is shared/Pro (`isOnDedicatedCapacity=false`) -> REST write path not supported; fallback Desktop/publish.
- Sebastian's Graph token can read and write a shared workbook (probe upload+delete / workbook `createSession`).

## Scope / checklist

- [x] T1. Add `pbimon_reader/capabilities.py`:
  - `workspace_capabilities(config, *, workspace=None, account=None, client=None) -> dict`
    - source of workspaces: inventory (`inventory_path`) when available (dedupe `workspace_id`/`workspace_name`), else `FabClient.api("groups", audience="powerbi")`.
    - per workspace (optional substring filter on name/id): `GET groups/{id}` (powerbi audience) -> `isOnDedicatedCapacity`, `capacityId`; `GET workspaces/{id}/roleAssignments` (fabric audience) -> `role`, `role_assignments_count` (match principal `userPrincipalName` against `account`, case-insensitive; `role` null if not found).
    - derive: `update_definition_supported` (dedicated and role in Admin/Member/Contributor), `refresh_limit_per_day` (48 dedicated else 8), `recommended_write_path` (`update_definition` else `desktop_publish`).
    - per-workspace errors are captured (`status: "error"`, error code) and never abort the whole list.
  - `excel_access(url, *, probe_write=False, token=None) -> dict`
    - Graph token via `probes.get_az_access_token("graph")`; item resolution reuses `probes.sharepoint.resolve_drive_item`.
    - read check: list worksheets names via `/drives/{drive_id}/items/{item_id}/workbook/worksheets`.
    - `probe_write`: POST `/workbook/createSession` with `{"persistChanges": false}` and best-effort close via `workbook-session-id` header (ignore close errors). Report `write_access`: true/false/None and error_class per taxonomy (`auth`, `access_denied`, `not_found`, `connectivity`, `timeout`, `unknown`).
    - No cell edits, no content writes, token never returned/logged.
- [x] T2. Adapter methods + MCP tools in `server.py`:
  - `pbi_workspace_capabilities(workspace: optional str)` -> adapter.workspace_capabilities
  - `pbi_excel_access(url: str, probe_write: bool = false)` -> adapter.excel_access (requires `PBI_LIVE_PROBES=1`; probe_write also requires `PBI_WRITE_PROBE=1`; otherwise `source_unavailable`/`live_probes_disabled`/`write_probe_disabled`)
  - update `EXPECTED_TOOLS` in `tests/test_server.py` and module docstring/instructions counts.
- [x] T3. Skill `skills/pbi-workspace-capabilities/SKILL.md`: when to use, tool map, decision matrix (capacity + role -> updateDefinition vs Desktop fallback; Graph write -> Excel cell fixes; refresh quota), safety gates.
- [x] T4. Update `skills/pbi-refresh-triage/SKILL.md` tool map with the new capability rows.
- [x] T5. Tests first in `tests/test_capabilities.py` covering: dedicated Admin -> updateDefinition ok/48; shared -> false/8; role via group/None -> false; workspace filter; per-workspace API error isolated; excel read ok; write probe 201 -> write_access true; 403 -> false/access_denied; item 404; token failure -> auth; live-probe and write-probe env gates.

## Constraints

- TDD: write failing tests first, then minimal implementation (Ponytail: no new deps, no new abstractions beyond one module).
- Read-only by contract: no writes to Power BI data, no edits to files/sources; only GET + Excel `createSession(persistChanges=false)` behind explicit opt-in.
- Do not store tokens/secrets.
- No `git commit` by the writer; parent commits after verification.

## Verification

- `python -X utf8 -m pytest tests -q` (all tests pass, existing 159 + new)
- Live smoke: `pbi_workspace_capabilities()` over real `fab`; `pbi_excel_access(<CONTRASTACION url>, probe_write=True)` with gates on.

## Progress

- Created 2026-12-18.
- 2026-12-18: Implemented T1-T5 with TDD (tests first in `tests/test_capabilities.py`, RED then GREEN), adapter/MCP tools, skills, and tool-count updates. Live smoke left for parent.
- 2026-12-18 parent smoke: fixed Fabric role matcher to read `principal.userDetails.userPrincipalName` (real roleAssignments shape) + aligned test fixture. `pytest tests -q` -> 174 passed, 1 skipped. Live: 3 dedicated workspaces (cap 97E37F08-...) role Admin, `update_definition_supported=true`, 48/day; Control Produccion Informes shared -> false, 8/day, `desktop_publish`. `excel_access(CONTRASTACION..., probe_write=true)` -> read=true, write=true, sheets MAREL/MARELEC/LENKE N.1-4; gates verified (`live_probes_disabled` without `PBI_LIVE_PROBES`). Skill copied to opencode/.claude/.gemini skill dirs.
- 2026-12-18 ponytail pass: removed duplicated Graph HTTP helper from capabilities.py (109 lines) and extended `probes.sharepoint._http_json` with method/body/headers + returned headers; tests updated to patch shared helper; `pytest tests -q` -> 174 passed, 1 skipped; live smoke unchanged (caps + excel probe + gate).
- 2026-12-18: commit amended (1eb847c -> final SHA) and pushed to origin/main.
