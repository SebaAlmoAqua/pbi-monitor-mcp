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

```powershell
$env:PYTHONPATH = "C:\Users\SEBASTIAN.ALMONACID\Desktop\PBI Monitor MCP"
python -X utf8 -m pbi_monitor_reader.server          # MCP stdio
python -X utf8 -m pbi_monitor_reader.server --check  # self-check
python -X utf8 -m pbi_monitor_reader.kg_build        # rebuild KG
python -X utf8 -m pbi_monitor_reader status
```

- Registro MCP: nombre `pbi-monitor-reader`, comando `python`, args `["-X","utf8","-m","pbi_monitor_reader.server"]`, env `PYTHONPATH` + opcionales `PBI_MONITOR_HOME`, `PBI_LIVE_PROBES=1`, `PBI_WRITE_PROBE=1`, `PBI_MEMORY_WRITE=1`.
- Estado en `~/.pbi-monitor-mcp/` (`graph/`, `memory/`, `state/`, `incidents/`); override con `PBI_MONITOR_HOME`.
- Tests: `python -X utf8 -m pytest tests -q` (174 passed, 1 skipped en v0.2.0).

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
- `pbi_monitor_reader/adapter.py`, `server.py` — adaptador y servidor MCP (16 tools).
