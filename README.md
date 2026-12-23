# PBI Monitor MCP (`pbi-monitor-reader`)

Monitor read-only de refreshes de Power BI por MCP stdio: inventario de Fabric,
probes de fuentes (SQL `historico_magallanes`, Synapse `ondemand`, Excel en
SharePoint vía Graph), Knowledge Graph de impacto, Incident Memory append-only,
playbooks de remediación y las skills `pbi-refresh-triage` / `pbi-workspace-capabilities`.

Monitorea los modelos publicados en `reportes.magallanes@aquachile.com` (4
workspaces, 40 datasets, 199 fuentes). Detecta fallas, clasifica causa raíz,
prepara fixes locales y deja la confirmación siempre en manos humanas.

_English: [README.en.md](README.en.md)._

## Arquitectura

```mermaid
flowchart LR
  subgraph Fabric["Power BI / Fabric Service"]
    WS["4 workspaces<br/>40 datasets"]
    RF["Refresh history<br/>+ errores"]
  end
  subgraph Fuentes["Fuentes reales"]
    SQL["SQL historico_magallanes<br/>via innova-reader"]
    SYN["Synapse ondemand<br/>via synapse-reader"]
    XLS["Excel SharePoint<br/>Microsoft Graph"]
  end

  subgraph PBI["pbi-monitor-reader"]
    COL["Colector read-only<br/>-> inventory + TMDL"]
    DET["Detect + Clasificar<br/>cause_code"]
    PRB["Probes read-only<br/>schema / freshness / celdas"]
    INC["Incident Store<br/>SQLite append-only"]
    KG["Knowledge Graph<br/>blast radius"]
    MEM["Incident Memory<br/>+ Playbooks"]
    SRV["16 tools MCP"]
  end

  WS --> COL
  RF --> COL
  COL --> DET
  DET --> PRB
  PRB --> SQL
  PRB --> SYN
  PRB --> XLS
  DET --> INC
  COL --> KG
  PRB --> KG
  INC --> SRV
  KG --> SRV
  MEM --> SRV
  SRV --> MEM
```

## Flujo de triage (con agentes)

```mermaid
flowchart TD
  A["pbi_refresh_failures"] --> B["pbi_dataset_360<br/>error, schedule, fuentes"]
  B --> C["pbi_graph_impact<br/>radio de impacto"]
  C --> D{"Tipo de causa"}
  D -->|"SQL historico"| E["innova-reader"]
  D -->|"Synapse ondemand"| F["synapse-reader"]
  D -->|"Excel SharePoint"| G["pbi_probe_dataset<br/>o pbi_excel_access"]
  D -->|"Gateway / creds"| H["playbook<br/>gateway_credentials"]
  E --> I["pbi_memory_search<br/>+ pbi_playbook_search"]
  F --> I
  G --> I
  H --> I
  I --> J["Propuesta de fix<br/>en staging local"]
  J --> K{"Humano confirma?"}
  K -->|"si"| L["pbi_memory_record<br/>status=confirmed<br/>decided_by=human"]
  K -->|"no"| M["se deja pending / rejected"]
```

## Camino de escritura por workspace

```mermaid
flowchart LR
  A["pbi_workspace_capabilities"] --> B{"isOnDedicatedCapacity<br/>y rol Admin/Member/Contributor?"}
  B -->|"si"| C["update_definition_supported=true<br/>POST semanticModels/updateDefinition<br/>48 refresh/dia"]
  B -->|"no"| D["desktop_publish<br/>8 refresh/dia (Pro)"]
  E["pbi_excel_access(url)"] --> F{"write_access?"}
  F -->|"true"| G["edicion de celdas via Graph<br/>con aprobacion humana"]
  F -->|"false"| H["compartir con edicion<br/>o acceso denegado (403)"]
```

## Seguridad

- Nunca dispara refreshes ni publica modelos.
- Nunca edita fuentes productivas ni TMDL en vivo.
- Nunca guarda secretos, credenciales ni tokens.
- Incident Memory y playbooks: SQLite **append-only** (triggers abortan `UPDATE`/`DELETE`); `confirmed`/`rejected` exigen `decided_by='human'`.
- Gates: `PBI_LIVE_PROBES=1` (probes en vivo), `PBI_MEMORY_WRITE=1` (memoria/playbooks), `PBI_WRITE_PROBE=1` (probe de escritura Excel con `createSession {"persistChanges": false}`, sin editar celdas).

## Tools MCP (16)

| Tool | Propósito |
| --- | --- |
| `pbi_catalog_status` | Timestamp del inventario, cuenta, conteos, switches |
| `pbi_datasets_list` | Datasets por workspace / estado / tipo de fuente |
| `pbi_dataset_360` | Dossier completo de un dataset |
| `pbi_refresh_failures` | Fallidos/atrasados rankeados con `cause_code` |
| `pbi_probe_dataset` | Probe upstream read-only bajo demanda (`PBI_LIVE_PROBES=1`) |
| `pbi_workspace_capabilities` | Capacidad, rol, `updateDefinition`, cupo de refresh |
| `pbi_excel_access` | Lectura Graph + write probe opt-in (`PBI_WRITE_PROBE=1`) |
| `pbi_run_monitor` | Ciclo de monitoreo + incidentes pending + rebuild KG |
| `pbi_graph_status` / `pbi_graph_search` / `pbi_graph_neighbors` | Explorar el KG |
| `pbi_graph_impact` | Blast radius (reverse), linaje (forward), camino más corto |
| `pbi_memory_search` / `pbi_memory_record` | Precedentes de incidentes |
| `pbi_playbook_search` / `pbi_playbook_record` | Playbooks de remediación |

## Knowledge Graph

```mermaid
flowchart LR
  W2["workspace"] --> R["report"]
  R --> D["dataset"]
  D --> MT["model_table"]
  MT --> SO["sql_object"]
  MT --> SV["synapse_view"]
  MT --> SF["sharepoint_file"]
  SF --> ES["excel_sheet"]
  SO --> SH["sql_host"]
  SF --> GW["gateway"]
  D --> PD["pbi_dataset"]
```

`sql_object` sobre `historico_magallanes` lleva `cross_kg_ref=innova:table:<name>`;
las vistas Synapse llevan `cross_kg_ref=synapse:view:<schema>.<view>`.

## Levantar / usar

### Instalación

```powershell
pip install -e ".[probes]"   # probes opcionales: pyodbc + openpyxl
```

Console scripts instalados: `pbi-monitor` (CLI unificada), `pbi-monitor-mcp` /
`pbi-monitor-reader` (servidor MCP stdio) y `pbimon` (alias legado).

### Servidor MCP (stdio)

```powershell
pbi-monitor-mcp             # loop stdio
pbi-monitor-mcp --check     # self-check sin abrir el loop
pbi-monitor-mcp --demo      # modo demo (catalogo sintético, sin red)
pbi-monitor-mcp --version
```

### CLI unificada (`pbi-monitor`)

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
pbi-monitor pbip analyze <carpeta_pbip>
pbi-monitor pbip diff <carpeta_pbip> <definitions_exportadas>
```

- Registro MCP: nombre `pbi-monitor-reader`, comando `pbi-monitor-mcp` (o `python -m pbi_monitor_reader.server` con `PYTHONPATH`), env opcionales `PBI_MONITOR_HOME`, `PBI_LIVE_PROBES=1`, `PBI_WRITE_PROBE=1`, `PBI_MEMORY_WRITE=1`.
- Estado en `~/.pbi-monitor-mcp/` (`graph/`, `memory/`, `state/`, `incidents/`); override con `PBI_MONITOR_HOME`.
- Tests: `python -X utf8 -m pytest tests -q`.

### Variables de entorno

| Variable | Propósito |
| --- | --- |
| `PBI_MONITOR_HOME` | Raíz de estado (default `~/.pbi-monitor-mcp/`); alias legado `PBIMON_ROOT` |
| `PBI_LIVE_PROBES` | `1` habilita probes upstream en vivo (SQL / Synapse / Excel) |
| `PBI_WRITE_PROBE` | `1` habilita el probe de escritura Excel (solo `createSession` sin persistir) |
| `PBI_MEMORY_WRITE` | `1` habilita escrituras en Incident Memory / playbooks |
| `PBI_FAB_CMD` | Comando del CLI `fab` usado por el colector; alias legado `PBIMON_FAB_CMD` |
| `PBIMON_ACCOUNT` | Cuenta monitoreada (default `reportes.magallanes@aquachile.com`) |
| `PBIMON_STALE_HOURS` | Umbral de horas para marcar un dataset stale |
| `PBI_GRAPH_DB` | Ruta alternativa del snapshot SQLite del Knowledge Graph |
| `PBI_MEMORY_DB` | Ruta alternativa del SQLite de memoria; alias legado `PBIMON_DB_PATH` |
| Legado `PBIMON_*` | `PBIMON_STATE_DIR`, `PBIMON_INCIDENTS_DIR`, `PBIMON_FIXES_DIR`, `PBIMON_INVENTORY_PATH`, `PBIMON_PROBES_DIR`, `PBIMON_SCHEDULE_GRACE_HOURS` siguen soportados |

### Windows Task Scheduler (recipe)

```powershell
$action  = New-ScheduledTaskAction -Execute "pbi-monitor" -Argument "run"
$trigger = New-ScheduledTaskTrigger -Daily -At 06:30
Register-ScheduledTask -TaskName "PBI Monitor run" -Action $action -Trigger $trigger `
    -Description "Monitoreo read-only de refreshes de Power BI"
```

El ciclo `run` es read-only: colecta inventario, detecta fallas, deja incidentes
`pending` y refresca el KG. Nunca dispara refreshes ni edita fuentes.

### Migración / deprecación

El proyecto standalone `pbi-monitor` (`v0.1.0`, carpeta propia) está
**superseded** por este paquete: su runtime state se movió a
`~/.pbi-monitor-mcp/` y su CLI quedó absorbida por `pbi-monitor`. Los
console scripts `pbimon` y `pbi-monitor-reader` se mantienen como alias
backward-compatible. Ver [CHANGELOG.md](CHANGELOG.md).

## Skills

- `skills/pbi-refresh-triage/SKILL.md` — protocolo de triage cross-MCP.
- `skills/pbi-workspace-capabilities/SKILL.md` — matriz de camino de escritura y gates.

## Estructura

- `pbi_monitor_reader/fabric/` — colector Fabric read-only + parser TMDL.
- `pbi_monitor_reader/probes/` — probes SQL / Synapse / Excel (sharepoint).
- `pbi_monitor_reader/incidents/` — detect, classify, store, fixer, report.
- `pbi_monitor_reader/kg_*.py` — Knowledge Graph.
- `pbi_monitor_reader/incident_memory*.py`, `playbook*.py` — memoria/playbooks append-only.
- `pbi_monitor_reader/capabilities.py` — capacidades por workspace + acceso Graph a Excel.
- `pbi_monitor_reader/adapter.py`, `server.py`, `tool_meta.py`, `demo.py` — adaptador, servidor MCP (16 tools con `ToolAnnotations`, `isError`, `--demo`).
- `pbi_monitor_reader/cli.py`, `__main__.py` — CLI unificada (`--describe`, `doctor`, `call`, `kg-build`, `run`, `status`, `incidents`).
