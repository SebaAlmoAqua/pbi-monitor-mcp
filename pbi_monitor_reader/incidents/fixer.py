"""Safe fix preparation engine.

Never publishes, never triggers refreshes, never modifies the live dataset or
production source. Writes remediation briefs and optional TMDL patch proposals
under state/fixes/<case_id>/.
"""

from __future__ import annotations

import difflib
import re
import shutil
from pathlib import Path
from typing import Any

from ..config import Config

TEXT_SUFFIXES = {".tmdl", ".pq", ".m", ".txt", ".md"}

TYPE_CAUSES = {"data_format_error", "source_type_mismatch", "source_bad_values"}
MISSING_REF_CAUSES = {"source_column_missing", "source_sheet_or_table_missing", "source_column_mismatch"}
MODEL_PATCH_CAUSES = {
    "query_folding_firewall",
    "m_expression_error",
    "source_column_missing",
    "source_sheet_or_table_missing",
    "source_column_mismatch",
    "data_format_error",
    "source_type_mismatch",
    "source_bad_values",
    "unclassified_failure",
}

_SECRET_KEY_NAMES = (
    r"password|pwd|accountkey|sharedaccesssignature|sig|secret|token|"
    r"client_secret|access_token|refresh_token|api_key|apikey|auth_token|sas_token"
)

_SECRET_PATTERNS = [
    (
        re.compile(rf'(?i)("|\')({_SECRET_KEY_NAMES})\1(\s*:\s*)\1([^"\'\n]+)\1'),
        r"\1\2\1\3\1***\1",
    ),
    (
        re.compile(rf"(?i)\b({_SECRET_KEY_NAMES})\b(\s*[:=]\s*)([^;\s&]+)"),
        r"\1\2***",
    ),
    (
        re.compile(r"(?i)\bAuthorization\s*:\s*(?:Basic|SharedKey|Bearer)\s+\S+"),
        "Authorization: ***",
    ),
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-]+"), "Bearer ***"),
]


def scrub_secrets(text: Any) -> str:
    value = "" if text is None else str(text)
    for pattern, replacement in _SECRET_PATTERNS:
        value = pattern.sub(replacement, value)
    return value


def _extract_identifiers(*texts: Any) -> list[str]:
    found: list[str] = []
    for text in texts:
        if not text:
            continue
        for match in re.findall(r"(?<![A-Za-z])'([^'\n]{1,80})'(?![A-Za-z])", str(text)):
            item = match.strip()
            if item and item == match and item not in found:
                found.append(item)
        for match in re.findall(r'(?<![A-Za-z0-9])"([^"\n]{1,80})"(?![A-Za-z0-9])', str(text)):
            item = match.strip()
            if item and item == match and item not in found:
                found.append(item)
    return found


def _format_sources(sources: list[dict[str, Any]]) -> list[str]:
    lines: list[str] = []
    if not sources:
        lines.append("- No source metadata available in the inventory.")
        return lines
    for source in sources:
        if not isinstance(source, dict):
            continue
        kind = source.get("kind") or "source"
        parts = [f"kind={kind}"]
        for key in (
            "model_table",
            "server",
            "database",
            "native_query",
            "url",
            "site_url",
            "file_path",
            "sheet_or_table",
        ):
            value = source.get(key)
            if value:
                parts.append(f"{key}={scrub_secrets(value)}")
        columns = source.get("columns")
        if columns:
            parts.append(f"columns={', '.join(str(c) for c in columns)}")
        lines.append("- " + "; ".join(parts))
    return lines


def _format_probes(probes: list[dict[str, Any]]) -> list[str]:
    lines: list[str] = []
    for probe in probes:
        if not isinstance(probe, dict):
            continue
        status = probe.get("status", "unknown")
        target = probe.get("target") or probe.get("model_table") or "unknown target"
        check = probe.get("check") or "unknown check"
        error_class = probe.get("error_class") or ""
        message = scrub_secrets(probe.get("message") or "")
        evidence = scrub_secrets(probe.get("evidence") or "")
        lines.append(
            f"- status={status}; target={target}; check={check}; error_class={error_class}; "
            f"message={message}; evidence={evidence}"
        )
    if not lines:
        lines.append("- No upstream probe findings recorded for this case.")
    return lines


def _write_remediation(
    case_dir: Path,
    finding: dict[str, Any],
    *,
    tmdl_patch_dir: Path | None,
    diff_path: Path | None,
    patch_md_path: Path | None,
) -> Path:
    classification = finding["classification"]
    dataset = finding.get("dataset") if isinstance(finding.get("dataset"), dict) else {}
    dataset_name = finding.get("dataset_name") or dataset.get("dataset_name") or "unknown"
    dataset_id = finding.get("dataset_id") or dataset.get("dataset_id") or "unknown"
    workspace_name = (
        finding.get("workspace_name")
        or finding.get("workspace")
        or dataset.get("workspace_name")
        or dataset.get("workspace")
        or "unknown"
    )
    workspace_id = finding.get("workspace_id") or dataset.get("workspace_id") or "unknown"
    case_id = finding["case_id"]
    lines: list[str] = [
        f"# Remediation Brief - `{case_id}`",
        "",
        "## Incident",
        f"- Dataset: {dataset_name} (`{dataset_id}`)",
        f"- Workspace: {workspace_name} (`{workspace_id}`)",
        f"- Detected at: {finding.get('detected_at', 'unknown')}",
        f"- Cause: `{classification['cause_code']}` - {classification['title']}",
        f"- Resolution: `{classification['resolution_code']}`",
        f"- Severity: {classification['severity']}",
        f"- Owner: {classification['owner']}",
        "",
        "## Explanation",
        classification["explanation"],
        "",
        "## Upstream Targets",
        *_format_sources(finding.get("sources") or []),
        "",
        "## Error Evidence",
    ]
    error_message = finding.get("error_message")
    error_code = finding.get("error_code")
    if error_code:
        lines.append(f"- Error code: `{scrub_secrets(error_code)}`")
    if error_message:
        lines.append(f"- Error message: {scrub_secrets(error_message)}")
    last_refresh_time = finding.get("last_refresh_time")
    age_hours = finding.get("age_hours")
    if last_refresh_time:
        ago = f" ({age_hours}h ago)" if age_hours is not None else ""
        lines.append(f"- Last refresh time: {scrub_secrets(last_refresh_time)}{ago}")
    schedule_summary = finding.get("schedule_summary")
    if schedule_summary:
        lines.append(f"- Schedule: {scrub_secrets(schedule_summary)}")
    if not error_code and not error_message and not last_refresh_time:
        lines.append("- No refresh error message recorded.")
    lines.extend(
        [
            "",
            "## Probe Findings",
            *_format_probes(finding.get("probes") or []),
            "",
            "## Required Steps",
        ]
    )
    for idx, step in enumerate(classification.get("fix_steps") or [], start=1):
        lines.append(f"{idx}. {step}")

    lines.extend(["", "## Safe Fix Staging"])
    if tmdl_patch_dir is not None:
        lines.append(f"- TMDL copy (staged only): `{tmdl_patch_dir}`")
    else:
        lines.append("- No model definition was copied (definition_path absent or cause is source-side only).")
    if patch_md_path is not None:
        lines.append(f"- Proposed patch notes: `{patch_md_path}`")
    if diff_path is not None:
        lines.append(f"- Proposed diff: `{diff_path}`")
    lines.extend(
        [
            "- This package never publishes to Power BI Service and never triggers refreshes.",
            "",
            "## Verification",
            f"- After applying the fix, run: `pbi-monitor incidents verify {case_id}`",
            "- Then confirm the dataset refresh history shows a successful refresh and probes are clean.",
            "",
        ]
    )
    path = case_dir / "remediation.md"
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def _select_relevant_tmdl_files(
    files: dict[Path, str],
    finding: dict[str, Any],
    cause_code: str,
    target_identifier: str | None,
) -> list[Path]:
    """Pick only the table/expressions TMDL files relevant to this finding."""
    table_files = [p for p in files if p.suffix.lower() == ".tmdl" and "tables" in {part.lower() for part in p.parts}]
    model_tables = {
        str(source.get("model_table") or "").strip().casefold()
        for source in (finding.get("sources") or [])
        if isinstance(source, dict) and source.get("model_table")
    }
    relevant_tables = [p for p in table_files if p.stem.strip().casefold() in model_tables]
    if relevant_tables and target_identifier:
        narrowed = [p for p in relevant_tables if target_identifier in files[p] or target_identifier in p.stem]
        if narrowed:
            relevant_tables = narrowed
    if not relevant_tables and target_identifier:
        relevant_tables = [p for p in table_files if target_identifier in files[p]]
    if not relevant_tables and len(table_files) == 1:
        relevant_tables = table_files
    selected = list(relevant_tables)
    expressions = next((p for p in files if p.name.casefold() == "expressions.tmdl"), None)
    if expressions is not None and (
        cause_code in {"query_folding_firewall", "m_expression_error"} or not selected
    ):
        if expressions not in selected:
            selected.append(expressions)
    return selected


def _unsafe_definition_source(source: Path) -> bool:
    """Detect parent traversal, symlinks, or junction components in a definition path."""
    if ".." in source.parts:
        return True
    probe = source
    while probe.parent != probe:
        if probe.is_symlink():
            return True
        is_junction = getattr(probe, "is_junction", None)
        if callable(is_junction) and is_junction():
            return True
        probe = probe.parent
    return False


def _stage_tmdl_patch(
    case_dir: Path,
    definition_path: str,
    finding: dict[str, Any],
    allowed_root: Path | str | None = None,
) -> tuple[Path | None, Path | None, Path | None]:
    source = Path(definition_path)
    if _unsafe_definition_source(source) or not source.exists():
        return None, None, None
    resolved_source = source.resolve()
    if allowed_root is not None and not resolved_source.is_relative_to(
        Path(allowed_root).resolve()
    ):
        return None, None, None
    patch_dir = case_dir / "tmdl_patch"
    patch_dir.mkdir(parents=True, exist_ok=True)
    try:
        if source.is_dir():
            shutil.copytree(source, patch_dir, dirs_exist_ok=True)
        else:
            shutil.copy2(source, patch_dir / source.name)
    except OSError:
        return None, None, None

    text_files: list[Path] = []
    if source.is_dir():
        for path in sorted(patch_dir.rglob("*")):
            if path.is_file() and path.suffix.lower() in TEXT_SUFFIXES:
                text_files.append(path)
    elif source.suffix.lower() in TEXT_SUFFIXES:
        text_files.append(patch_dir / source.name)

    before: dict[Path, str] = {}
    for path in text_files:
        try:
            before[path] = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue

    classification = finding["classification"]
    cause_code = classification["cause_code"]
    identifiers = _extract_identifiers(
        finding.get("error_message"), finding.get("error_raw"), classification.get("explanation")
    )
    target_identifier = identifiers[0] if identifiers else None
    selected = _select_relevant_tmdl_files(before, finding, cause_code, target_identifier)
    for path in selected:
        original = before[path]
        updated = original
        if cause_code in TYPE_CAUSES and target_identifier:
            ident = re.escape(target_identifier)
            updated = re.sub(
                rf'("\s*{ident}\s*"\s*,\s*)type any',
                r"\1type text",
                updated,
            )
        if updated == original:
            comment = f"// pbimon proposal: {cause_code} -> {classification['resolution_code']}"
            if target_identifier:
                comment += f" (target identifier: {target_identifier})"
            if not original.startswith(comment):
                updated = comment + "\n" + original
        if updated != original:
            try:
                path.write_text(updated, encoding="utf-8")
            except OSError:
                continue

    diff_lines: list[str] = []
    changed_files: list[str] = []
    for path, original in before.items():
        try:
            new_text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if new_text == original:
            continue
        rel = path.relative_to(patch_dir).as_posix()
        changed_files.append(rel)
        diff_lines.extend(
            difflib.unified_diff(
                original.splitlines(keepends=True),
                new_text.splitlines(keepends=True),
                fromfile=f"a/{rel}",
                tofile=f"b/{rel}",
            )
        )

    diff_path = case_dir / "proposed_patch.diff"
    if diff_lines:
        diff_path.write_text("".join(diff_lines), encoding="utf-8")
    else:
        diff_path.write_text(
            "# No automatic textual patch was generated. Apply the steps in remediation.md manually.\n",
            encoding="utf-8",
        )

    patch_md_path = case_dir / "proposed_patch.md"
    md_lines = [
        f"# Proposed Patch - `{finding['case_id']}`",
        "",
        f"- Cause: `{cause_code}`",
        f"- Resolution: `{classification['resolution_code']}`",
        f"- Definition source: `{definition_path}`",
        f"- Staged TMDL copy: `{patch_dir}`",
        f"- Changed files in proposal: {', '.join(f'`{f}`' for f in changed_files) if changed_files else 'none (manual edit required)'}",
        "",
        "## Proposed Edit Summary",
        classification["explanation"],
        "",
    ]
    if cause_code in TYPE_CAUSES and target_identifier:
        md_lines.append(
            f"- Applied proposal: convert `{target_identifier}` from `type any` to explicit `type text` in the staged copy."
        )
    elif changed_files:
        md_lines.append(
            "- Added a proposal marker comment in the staged copy to make the pending review explicit."
        )
    else:
        md_lines.append("- No deterministic textual mutation was possible; follow remediation.md manually.")
    md_lines.extend(
        [
            "",
            "## Guardrails",
            "- The live model was NOT modified.",
            "- Nothing was published and no refresh was triggered.",
            "- Review `proposed_patch.diff`, apply the change in source control, then publish through the normal approved process.",
            "",
            "## Suggested M/Model Steps",
        ]
    )
    for idx, step in enumerate(classification.get("fix_steps") or [], start=1):
        md_lines.append(f"{idx}. {step}")
    patch_md_path.write_text("\n".join(md_lines) + "\n", encoding="utf-8")
    return patch_dir, diff_path, patch_md_path


def stage_fix(config: Config, finding: dict[str, Any]) -> dict[str, Any]:
    """Stage safe remediation artifacts for one finding. Returns paths created."""
    case_id = finding["case_id"]
    case_dir = config.fixes_dir / case_id
    case_dir.mkdir(parents=True, exist_ok=True)
    classification = finding["classification"]

    patch_dir: Path | None = None
    diff_path: Path | None = None
    patch_md_path: Path | None = None
    definition_path = finding.get("definition_path")
    should_patch = (
        definition_path
        and (
            classification["cause_code"] in MODEL_PATCH_CAUSES
            or classification.get("owner") == "model"
        )
        and classification["cause_code"]
        not in {"stale_refresh", "schedule_disabled", "never_refreshed", "refresh_status_unknown"}
    )
    if should_patch:
        allowed_root: Path | None = None
        if config.definitions_dir.exists():
            allowed_root = config.definitions_dir
        patch_dir, diff_path, patch_md_path = _stage_tmdl_patch(
            case_dir, str(definition_path), finding, allowed_root=allowed_root
        )

    remediation_path = _write_remediation(
        case_dir,
        finding,
        tmdl_patch_dir=patch_dir,
        diff_path=diff_path,
        patch_md_path=patch_md_path,
    )
    return {
        "case_dir": str(case_dir),
        "remediation_md": str(remediation_path),
        "tmdl_patch_dir": str(patch_dir) if patch_dir else None,
        "proposed_patch_diff": str(diff_path) if diff_path else None,
        "proposed_patch_md": str(patch_md_path) if patch_md_path else None,
    }
