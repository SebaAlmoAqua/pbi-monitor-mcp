# PBI Monitor MCP (`pbi-monitor-reader`)

Monitor read-only de refreshes de Power BI expuesto por MCP stdio: inventario de
Fabric y probes de fuentes, Knowledge Graph estructural, Incident Memory
append-only, playbooks de remediación y las skills `pbi-refresh-triage` y
`pbi-workspace-capabilities`.

Monitorea los modelos semánticos publicados en
`reportes.magallanes@aquachile.com`. Cuando un refresh falla o un dataset queda
atrasado, clasifica la causa raíz, prepara propuestas de fix locales y seguras,
registra incidentes `pending` y permite a los agentes medir el radio de impacto
y saltar a `innova-reader` o `synapse-reader` para obtener evidencia upstream.

## Seguridad

- Nunca dispara refreshes de Power BI ni publica modelos.
- Nunca edita fuentes productivas ni definiciones TMDL en vivo.
- Nunca guarda secretos, credenciales, API keys ni tokens.
- La Incident Memory y los playbooks son SQLite append-only con triggers que
  abortan `BEFORE UPDATE` / `BEFORE DELETE`; las revisiones `confirmed` /
  `rejected` exigen `decided_by = 'human'`, `cause_code` y `resolution_code`.
- Los probes upstream en vivo requieren `PBI_LIVE_PROBES=1`.
- Las escrituras de Incident Memory / playbook requieren `PBI_MEMORY_WRITE=1`.
- El probe de escritura de Excel (`pbi_excel_access`, `probe_write=true`)
  requiere además `PBI_WRITE_PROBE=1` y solo abre/cierra una sesión de Excel no
  persistente (`createSession {"persistChanges": false}`), sin editar celdas.

## Estado en runtime (`~/.pbi-monitor-mcp/`, fuera de git)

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

Se puede cambiar la raíz con `PBI_MONITOR_HOME` (o el legado `PBIMON_ROOT`).
Otras variables de entorno: `PBI_GRAPH_DB`, `PBI_MEMORY_DB`, `PBI_MEMORY_WRITE`,
`PBI_LIVE_PROBES`, `PBI_WRITE_PROBE`, `PBI_FAB_CMD`, `PBI_GRAPH_BUILD`.

## Tools MCP (16)

| Tool | Propósito |
| --- | --- |
| `pbi_catalog_status` | Timestamp del inventario, cuenta, conteos, switches de auth |
| `pbi_datasets_list` | Datasets filtrables por workspace, estado y tipo de fuente |
| `pbi_dataset_360` | Dossier completo: workspace, reportes, schedule, error de refresh, fuentes, probes, incidentes abiertos y fixes en staging |
| `pbi_refresh_failures` | Datasets fallidos/atrasados rankeados con `cause_code`, `resolution_code` y antigüedad |
| `pbi_probe_dataset` | Probe upstream read-only bajo demanda (`PBI_LIVE_PROBES=1`) |
| `pbi_workspace_capabilities` | Capacidad dedicada, rol, soporte de `updateDefinition` y cupo de refresh por workspace |
| `pbi_excel_access` | Chequeo de lectura de workbook en Graph + probe de escritura opt-in (`PBI_LIVE_PROBES=1`, `PBI_WRITE_PROBE=1`) |
| `pbi_run_monitor` | Ciclo de monitoreo read-only (`skip_collect` por defecto), incidentes pending, reporte y rebuild del KG |
| `pbi_graph_status` | Versión de esquema, fecha de construcción y conteos de nodos/aristas |
| `pbi_graph_search` | Búsqueda FTS5 + exacta/substring sobre nodos |
| `pbi_graph_neighbors` | Aristas directas de un nodo |
| `pbi_graph_impact` | Radio de impacto (reverse), linaje (forward), ambos o camino más corto |
| `pbi_memory_search` | Busca incidentes históricos de refresh PBI |
| `pbi_memory_record` | Agrega una revisión pending/confirmed/rejected (`PBI_MEMORY_WRITE=1`) |
| `pbi_playbook_search` | Busca playbooks de remediación confirmados |
| `pbi_playbook_record` | Agrega una revisión de playbook (`PBI_MEMORY_WRITE=1`) |

## Knowledge Graph

Nodos: `workspace`, `report`, `dataset`, `model_table`, `sql_host`,
`sql_object`, `synapse_view`, `sharepoint_file`, `excel_sheet`, `pbi_dataset`,
`gateway`, `other_source`.

Aristas (todas con flags `impact_forward` / `impact_reverse`):
`belongs_to_workspace`, `uses_dataset`, `has_table`, `reads_from`,
`contains_sheet`, `hosted_on`, `uses_gateway`.

Los nodos `sql_object` sobre `historico_magallanes` llevan
`cross_kg_ref=innova:table:<name>`; las vistas de Synapse llevan
`cross_kg_ref=synapse:view:<schema>.<view>`, para que los agentes puedan saltar a
los MCP `innova-reader` / `synapse-reader`.

Reconstruir el snapshot:

```powershell
$env:PYTHONPATH = "C:\Users\SEBASTIAN.ALMONACID\Desktop\PBI Monitor MCP"
python -X utf8 -m pbi_monitor_reader.kg_build
```

`pbi_graph_impact` acepta un node id exacto o selectores amigables como
`172.18.121.125`, `proc_packs`, `IND.vMB51Consumos` o
`CONTRASTACION BALANZAS DINAMICAS MAGALLANES.xlsx`.

## Levantar el servidor MCP

```powershell
$env:PYTHONPATH = "C:\Users\SEBASTIAN.ALMONACID\Desktop\PBI Monitor MCP"
python -X utf8 -m pbi_monitor_reader.server
```

Autochequeo opcional sin iniciar el loop stdio:

```powershell
python -X utf8 -m pbi_monitor_reader.server --check
```

### Registro en T3 Code / OpenCode

Nombre del servidor: `pbi-monitor-reader`. Comando: `python`. Args:
`["-X", "utf8", "-m", "pbi_monitor_reader.server"]`. Env: `PYTHONPATH` apuntando
a la ruta del repositorio; opcionales `PBI_MONITOR_HOME`, `PBI_LIVE_PROBES=1`,
`PBI_WRITE_PROBE=1`, `PBI_MEMORY_WRITE=1`.

## CLI (`pbimon` / `python -m pbi_monitor_reader`)

```powershell
python -X utf8 -m pbi_monitor_reader status
python -X utf8 -m pbi_monitor_reader run --dry-run --fixture-inventory <path> --fixture-probes-dir <dir>
python -X utf8 -m pbi_monitor_reader incidents list --status pending
python -X utf8 -m pbi_monitor_reader incidents show <case_id>
python -X utf8 -m pbi_monitor_reader incidents resolve <case_id> --cause <cause_code> --resolution <resolution_code> --notes "..."
```

Entry points de consola: `pbi-monitor-mcp`, `pbi-monitor-reader`, `pbimon`,
`pbi-monitor`.

## Instalación y tests

```powershell
python -m pip install --user -e .
$env:PYTHONPATH = "."
python -X utf8 -m pytest tests -v
```

## Skills

- `skills/pbi-refresh-triage/SKILL.md` (instalada también en los directorios de
  skills de OpenCode, Claude y Gemini) enseña el protocolo de triage
  cross-MCP: partir de `pbi_refresh_failures` / `pbi_dataset_360`, medir radio
  de impacto con `pbi_graph_impact`, saltar a `innova-reader` /
  `synapse-reader` / `pbi_probe_dataset`, revisar `pbi_memory_search` +
  `pbi_playbook_search`, preparar solo fixes seguros y pedir confirmación humana
  antes de `pbi_memory_record(status="confirmed", decided_by="human")`.
- `skills/pbi-workspace-capabilities/SKILL.md` decide el camino de escritura por
  workspace: capacidad dedicada + rol habilitan `updateDefinition` vía Fabric
  REST (`recommended_write_path="update_definition"`); si no, fallback
  Desktop/publicar; e indica cuándo Graph permite editar celdas del Excel.

## Estructura

- `pbi_monitor_reader/config.py` - rutas, cuenta, umbrales y overrides de entorno.
- `pbi_monitor_reader/fabric/` - colector Fabric read-only + parser M de TMDL.
- `pbi_monitor_reader/probes/` - probes read-only de SQL / Synapse / Excel en SharePoint.
- `pbi_monitor_reader/incidents/` - detect, classify, store, fixer, report.
- `pbi_monitor_reader/kg_*.py` - modelo, SQLite, build, query y traversal del Knowledge Graph.
- `pbi_monitor_reader/incident_memory*.py` - validación + Incident Memory SQLite append-only.
- `pbi_monitor_reader/playbook*.py` - validadores + playbooks SQLite append-only.
- `pbi_monitor_reader/adapter.py` - catálogo, dossier, fallas, probe y ciclo de monitoreo.
- `pbi_monitor_reader/capabilities.py` - chequeo de capacidades por workspace y probe de acceso Graph a Excel.
- `pbi_monitor_reader/server.py` - servidor MCP stdio de 16 tools.
- `playbooks/` - runbooks operativos de remediación (espejados en assets del paquete).
- `skills/pbi-refresh-triage/SKILL.md` - skill de triage.
- `skills/pbi-workspace-capabilities/SKILL.md` - skill de capacidades y camino de escritura.
