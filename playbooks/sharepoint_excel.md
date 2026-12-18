# Playbook: SharePoint / OneDrive Excel (Graph probes + cell hygiene)

Use this playbook when a Power BI dataset sources an Excel workbook stored in
SharePoint or OneDrive (for example plant shift or packing files) and the refresh
fails on sheet/table/column lookup or data format conversion.

## When to use

- Refresh errors: `Expression.Error` (column/sheet/table not found),
  `DataFormat.Error`, `DataSource.Error` against a SharePoint/OneDrive URL.
- Probe `error_class`: `column_mismatch`, `not_found`, `object_missing`,
  `type_error`, `bad_values`, `access_denied`.
- Cause codes: `source_column_missing`, `source_sheet_or_table_missing`,
  `data_format_error`, `source_column_mismatch`, `source_bad_values`,
  `source_access_denied`.

## Read-only investigation steps

1. Open the incident: `python -m pbimon incidents show <case_id>`.
2. Inspect the dataset source metadata in `state/fabric_inventory.json`:
   `url` / `site_url`, `file_path`, `sheet_or_table`, and `columns`.
3. Use Graph/Excel read-only probes (from `pbimon.probes` or the sibling Graph
   tooling) to read the workbook structure without editing production:
   - List sheets and Excel table names.
   - Read header row and sample data rows for the referenced table.
   - Compare live columns against the model's expected `columns` list.
4. Identify the exact cell-level problem:
   - missing or renamed header (`source_column_missing`, `source_column_mismatch`);
   - deleted or renamed sheet/table (`source_sheet_or_table_missing`);
   - text in numeric/date column, blank rows, mixed locale (`data_format_error`);
   - wrong site/file permission for refresh identity (`source_access_denied`).
5. Never modify the production workbook from automation without explicit human
   approval. Prefer correcting the source in a controlled copy or approved edit.

## Staged remediation

`pbimon` writes `state/fixes/<case_id>/remediation.md` listing the workbook URL,
sheet/table, observed error and probe evidence, and exact cell/column steps.
When `definition_path` exists and the cause touches columns/sheets/typing,
`pbimon` also copies exported TMDL to `state/fixes/<case_id>/tmdl_patch/` and
writes `proposed_patch.md` + `proposed_patch.diff` (for example explicit
`type text` conversion or reference alignment). The live model is never changed.

Recommended source-side actions:

- Restore the exact sheet/table/header name expected by the M query, or update
  the M reference in a reviewed model change.
- Convert Excel cells to stable text/numeric formats before ingestion; avoid
  locale-ambiguous dates.
- Ensure the workbook is closed/locked appropriately and the refresh identity
  has read access to the SharePoint site/file.

## Close the incident

```powershell
python -m pbimon incidents resolve <case_id> --cause <cause_code> --resolution <resolution_code> --notes "what fixed it"
python -m pbimon incidents verify <case_id>
```

Verification requires a successful Completed refresh within the staleness window
and clean upstream probe results.
