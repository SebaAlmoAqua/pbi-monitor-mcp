# Changelog

All notable changes to `pbi-monitor-reader` are documented in this file.

Format based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/);
versioning follows [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.0.0] - 2026-12-23

First stable release. Supersedes the standalone `pbi-monitor` v0.1.0 folder;
runtime state lives under `~/.pbi-monitor-mcp/` and `pbimon` /
`pbi-monitor-reader` remain as backward-compatible console-script aliases.

### Added
- Unified `pbi-monitor` CLI (`pbi_monitor_reader.cli`, stdlib-only at import):
  `--describe` (`reader.cli/v1`), `doctor` (`reader.doctor/v1`), `call <tool>`
  across all 16 MCP tools (`--format json|jsonl|table|csv`, `--compact`,
  structured exit codes `0/1/2/3/4`), `kg-build`, plus `run`, `status --format json`,
  and `incidents` passthrough.
- MCP protocol parity with sibling servers: static `ToolAnnotations`
  (`tool_meta.py`), payload-preserving `CallToolResult(is_error=True)`,
  Windows UTF-8 stdio reconfiguration, `--version`, non-zero exit code on
  `--check` failure, and deterministic offline `--demo` mode (`demo.py`).
- Real Knowledge Graph hub gating (`include_hubs`, `HUB_KINDS`, `is_hub_node`,
  `hub_skipped`, `edges_examined`) across traversal and shortest-path queries.
- Automatic KG snapshot generation pruning (`keep_generations=3`) and
  SharePoint download cache eviction (`max_age_days=14`, `max_files=50`).
- Injectable `--now` clock override for deterministic `run` and `incidents verify`.
- Dynamic packaging (`pbi_monitor_reader.__version__` as single source of truth),
  MIT `LICENSE`, `CHANGELOG.md`, `MANIFEST.in`, and `[tool.ruff]` config.

### Fixed & Hardened
- Serialized `IncidentStore` writes via `BEGIN IMMEDIATE` + `busy_timeout=5000`
  and `PRAGMA user_version = 1` schema migrations; atomic temp-file writes for
  reports, probes, and Fabric inventory.
- Expanded `scrub_secrets` (including JSON-quoted credentials and Authorization
  headers) and enforced redaction across SQLite persistence boundaries
  (`IncidentStore`, `incident_memory`, `playbook`).
- Validated `definition_path` against `..` traversal, symlinks/junctions, and
  `definitions_dir` containment before TMDL staging.
- Declared `openpyxl>=3.1` in `[probes]` and fixed SharePoint probe fallback
  to the Microsoft Graph workbook API when `openpyxl` fails or is absent.
- Closed SQLite read handle properly in `PBIMonitorAdapter._incident_counts`
  (`contextlib.closing`).

## [0.2.0] - 2026-12-18

### Added
- Workspace capability checks (`updateDefinition` support, refresh quota) and
  read-only Graph Excel access/write probe (`PBI_WRITE_PROBE=1`).
- Spanish README with Mermaid architecture and triage-flow diagrams.
- `pbi-workspace-capabilities` skill.

## [0.1.0] - 2026-12-18

### Added
- Initial `pbi-monitor-mcp` server: read-only Fabric inventory collector with
  TMDL parsing, structural Knowledge Graph (SQLite + FTS5), append-only
  Incident Memory, remediation playbooks, and the `pbi-refresh-triage` skill.

[1.0.0]: https://github.com/SebaAlmoAqua/pbi-monitor-mcp/releases/tag/v1.0.0
[0.2.0]: https://github.com/SebaAlmoAqua/pbi-monitor-mcp/releases/tag/v0.2.0
[0.1.0]: https://github.com/SebaAlmoAqua/pbi-monitor-mcp/releases/tag/v0.1.0
