---
name: pbi-workspace-capabilities
description: "Use when deciding whether a Power BI workspace supports updateDefinition via Fabric REST or needs a Desktop/publish fallback, and whether an Excel workbook on SharePoint can be read or written via Microsoft Graph; covers capacity, role, refresh quota, and write-access checks with pbi-monitor-reader."
version: 1.0.0
---

# PBI Workspace Capabilities and Excel Access

Use this skill before proposing any Power BI write path (updateDefinition or
publish) or any fix that edits an Excel workbook hosted on SharePoint/OneDrive.

## When to use

- You need to know whether a workspace is on dedicated Fabric capacity and what
  role the monitored account (`reportes.magallanes@aquachile.com`) holds there.
- You are deciding between `updateDefinition` via Fabric REST and a
  Desktop/publish fallback.
- You need the daily refresh quota for the workspace before planning refreshes.
- You need to confirm an Excel URL is readable, or whether the Graph identity
  has write access for a proposed cell fix.

## Tool map

| Tool | Purpose |
| --- | --- |
| `pbi_workspace_capabilities` | Per-workspace dedicated capacity, capacityId, monitored-account role, updateDefinition support, refresh quota, recommended write path. Optional `workspace` substring filter on name/id. |
| `pbi_excel_access` | List worksheet names for an Excel URL via Graph (`read_access`). With `probe_write=true` and both gates enabled, opens/closes a temporary non-persistent workbook session to report `write_access` and `error_class`. |
| `pbi_datasets_list` / `pbi_dataset_360` | Find the workspace and dataset metadata that a capability check applies to. |
| `pbi_probe_dataset` | Read-only upstream content probe (SharePoint/Excel, SQL, Synapse) when `PBI_LIVE_PROBES=1`. |

## Decision matrix

| Workspace / access finding | Capability result | Recommended path |
| --- | --- | --- |
| Dedicated capacity + role `Admin`, `Member`, or `Contributor` | `update_definition_supported=true`, `refresh_limit_per_day=48`, `recommended_write_path="update_definition"` | `updateDefinition` via Fabric REST is viable after explicit human approval. |
| Dedicated capacity + no matched role or read-only role | `update_definition_supported=false`, `refresh_limit_per_day=48`, `recommended_write_path="desktop_publish"` | Do not attempt REST writes; use Desktop/publish fallback with owner approval. |
| Shared/non-dedicated capacity (`isOnDedicatedCapacity=false`) | `update_definition_supported=false`, `refresh_limit_per_day=8`, `recommended_write_path="desktop_publish"` | REST `updateDefinition` is not supported; use Desktop/publish fallback. |
| Role missing because access is only via a group/security principal | `role=null` (UPN match only), `update_definition_supported=false` | Treat as not directly authorized; confirm ownership before Desktop/publish. |
| Excel `read_access=true`, `write_access=true` | Graph can read worksheets and open a write session | Allowed to propose Excel cell fixes (still requires explicit human approval and the write gates). |
| Excel `read_access=true`, `write_access=false` (`access_denied`) | Read-only identity | Do not edit; ask the workbook owner or use a publish/owner path. |
| Excel `error_class` = `not_found` | URL/item could not be resolved | Verify the SharePoint URL, filename, and location. |
| Excel `error_class` = `auth` | Graph token unavailable | Re-authenticate Azure CLI for the Graph identity; do not paste tokens. |
| Excel `error_class` = `connectivity` or `timeout` | Transient network/Graph failure | Retry later; do not treat as a permission denial. |

## Safety gates and boundaries

- `pbi_excel_access` requires `PBI_LIVE_PROBES=1`; without it the tool returns
  `source_unavailable` / `live_probes_disabled`.
- `probe_write=true` additionally requires `PBI_WRITE_PROBE=1`; without it the
  tool returns `source_unavailable` / `write_probe_disabled`.
- The write probe only calls Graph `createSession` with
  `{"persistChanges": false}` and best-effort `closeSession`; it never edits
  cells, never writes content, and never persists a session.
- `pbi-monitor-reader` is read-only by contract. Any Power BI publish,
  `updateDefinition`, refresh-triggering change, or Excel edit must be approved
  by a human owner and executed outside this tool surface.
- Never paste secrets, tokens, passwords, or connection strings into tool
  arguments or reports. `pbi_excel_access` never returns or logs the Graph
  token.
- Memory and playbooks are historical precedent only; they never prove current
  root cause or authorize writes.
