"""Semantic model definition export and TMDL/M source extraction.

Exports are read-only copies of published model definitions into local state.
The parser is intentionally heuristic: it extracts what is statically visible
in TMDL/M (SQL/Synapse connections, native queries, SharePoint/Web Excel
workbooks, files, SharePoint lists and Power BI dataset shortcuts).
"""

from __future__ import annotations

import copy
import json
import re
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from .client import FabAuthError, FabError

_INVALID_PATH_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_TMDL_ESCAPE_RE = re.compile(r"#\(([^)]*)\)")
_M_STRING_TOKEN_RE = re.compile(r'"(?:[^"]|"")*"')
_CONNECTOR_RE = re.compile(
    r"\b("
    r"Sql\.Database|Sql\.Databases|"
    r"AnalysisServices\.Database|AnalysisServices\.Databases|"
    r"SharePoint\.Files|SharePoint\.Contents|SharePoint\.Tables|SharePoint\.Lists|"
    r"Web\.Contents|Web\.Page|OData\.Feed|"
    r"Folder\.Files|Folder\.Contents|File\.Contents|"
    r"AzureStorage\.Blobs|AzureDataExplorer\.Query"
    r")\s*\("
)
_NATIVE_QUERY_RE = re.compile(r"\bValue\.NativeQuery\s*\(")
_QUERY_FIELD_RE = re.compile(r'\bQuery\s*=\s*("(?:[^"]|"")*"|[A-Za-z_][A-Za-z0-9_]*)')
_ITEM_PAIR_RE1 = re.compile(
    r'\bItem\s*=\s*"((?:[^"]|"")*)"(?:\s*,\s*(?:Kind|CaseSensitive)\s*=\s*"([^"]*)")?'
)
_ITEM_PAIR_RE2 = re.compile(r'\bKind\s*=\s*"([^"]*)"\s*,\s*Item\s*=\s*"((?:[^"]|"")*)"')
_FILE_NAME_RE = re.compile(r'(?:\[Name\]|\bName)\s*=\s*"((?:[^"]|"")*)"')

_EXCEL_EXTENSIONS = (".xlsx", ".xlsm", ".xls", ".xlsb")


# ---------------------------------------------------------------------------
# Generic helpers
# ---------------------------------------------------------------------------


def sanitize_path_segment(name: Any, fallback: str = "item") -> str:
    """Return a Windows-safe single path segment."""
    cleaned = _INVALID_PATH_CHARS.sub("_", str(name or ""))
    cleaned = re.sub(r"\s+", " ", cleaned).strip().rstrip(". ")
    if not cleaned:
        cleaned = fallback
    return cleaned[:120]


def decode_tmdl_escapes(value: str) -> str:
    """Decode TMDL/M escape sequences such as ``#(lf)``, ``#(tab)``, ``#(0022)``."""

    def repl(match: re.Match[str]) -> str:
        inner = match.group(1).strip()
        low = inner.lower()
        if low == "lf":
            return "\n"
        if low == "cr":
            return "\r"
        if low == "tab":
            return "\t"
        if low in {"cr,lf", "cr, lf", "lf,cr"}:
            return "\r\n"
        if re.fullmatch(r"[0-9a-fA-F]{4}", inner):
            try:
                return chr(int(inner, 16))
            except ValueError:
                return match.group(0)
        return match.group(0)

    return _TMDL_ESCAPE_RE.sub(repl, value)


def _dedent_tabs(lines: list[str]) -> str:
    non_empty = [line for line in lines if line.strip()]
    if not non_empty:
        return "\n".join(lines).strip()
    min_indent = min(len(line) - len(line.lstrip("\t")) for line in non_empty)
    out: list[str] = []
    for line in lines:
        if line.startswith("\t" * min_indent):
            out.append(line[min_indent:])
        else:
            out.append(line.lstrip("\t"))
    return "\n".join(out).strip()


def _indent(line: str) -> int:
    count = 0
    for ch in line:
        if ch == "\t":
            count += 1
        elif ch == " ":
            count += 1
        else:
            break
    return count


def _parse_tmdl_identifier(text: str, start: int = 0) -> tuple[str, int]:
    """Parse a TMDL identifier (bare or single-quoted) starting at ``start``."""
    i = start
    n = len(text)
    while i < n and text[i] in " \t":
        i += 1
    if i < n and text[i] == "'":
        i += 1
        out: list[str] = []
        while i < n:
            if text[i] == "'":
                if i + 1 < n and text[i + 1] == "'":
                    out.append("'")
                    i += 2
                    continue
                i += 1
                break
            out.append(text[i])
            i += 1
        return "".join(out), i
    j = i
    while j < n and text[j] not in " \t=:":
        j += 1
    return text[i:j], j


def _property_value(raw: str) -> str:
    """Parse a TMDL property value (bare text or single/double quoted)."""
    value = raw.strip()
    if not value:
        return ""
    if value[0] == "'":
        parsed, _ = _parse_tmdl_identifier(value)
        return parsed
    if value[0] == '"':
        out: list[str] = []
        i = 1
        while i < len(value):
            if value[i] == '"':
                if i + 1 < len(value) and value[i + 1] == '"':
                    out.append('"')
                    i += 2
                    continue
                return "".join(out)
            out.append(value[i])
            i += 1
        return "".join(out)
    return value


def _header_name(line: str, keyword: str) -> tuple[str, str] | None:
    stripped = line.strip()
    if not stripped.startswith(keyword):
        return None
    rest = stripped[len(keyword) :]
    if rest and rest[0] not in " \t":
        return None
    name, end = _parse_tmdl_identifier(rest)
    if not name:
        return None
    return name, rest[end:].strip()


def _parse_m_string(text: str, pos: int) -> tuple[str | None, int]:
    """Parse a double-quoted M string literal starting at ``pos``."""
    if pos >= len(text) or text[pos] != '"':
        return None, pos
    i = pos + 1
    out: list[str] = []
    while i < len(text):
        ch = text[i]
        if ch == '"':
            if i + 1 < len(text) and text[i + 1] == '"':
                out.append('"')
                i += 2
                continue
            return decode_tmdl_escapes("".join(out)), i + 1
        out.append(ch)
        i += 1
    return None, pos


def _as_string_literal(arg: str) -> str | None:
    arg = arg.strip()
    if not arg.startswith('"'):
        return None
    value, end = _parse_m_string(arg, 0)
    if value is not None and not arg[end:].strip():
        return value
    return None


def _split_top_level_args(args_text: str) -> list[str]:
    parts: list[str] = []
    depth = 0
    start = 0
    in_string = False
    i = 0
    while i < len(args_text):
        ch = args_text[i]
        if in_string:
            if ch == '"':
                if i + 1 < len(args_text) and args_text[i + 1] == '"':
                    i += 2
                    continue
                in_string = False
        elif ch == '"':
            in_string = True
        elif ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth = max(0, depth - 1)
        elif ch == "," and depth == 0:
            parts.append(args_text[start:i].strip())
            start = i + 1
        i += 1
    tail = args_text[start:].strip()
    if tail or parts:
        parts.append(tail)
    return parts


def _extract_call_args(text: str, open_idx: int) -> tuple[str, int]:
    """Given index of ``(`` return ``(args_text, index_after_closing)``."""
    depth = 0
    i = open_idx
    in_string = False
    while i < len(text):
        ch = text[i]
        if in_string:
            if ch == '"':
                if i + 1 < len(text) and text[i + 1] == '"':
                    i += 2
                    continue
                in_string = False
        elif ch == '"':
            in_string = True
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return text[open_idx + 1 : i], i + 1
        i += 1
    return text[open_idx + 1 :], len(text)


def _resolve_variable(name: str, chunks: list[str]) -> str | None:
    """Resolve a simple M variable bound to a string literal in chunks."""
    pattern = re.compile(r"\b" + re.escape(name) + r'\s*=\s*("(?:[^"]|"")*"|[A-Za-z_][A-Za-z0-9_]*)')
    for chunk in chunks:
        match = pattern.search(chunk)
        if not match:
            continue
        token = match.group(1).strip()
        literal = _as_string_literal(token)
        if literal is not None:
            return literal
        if token != name:
            nested = _resolve_variable(token, chunks)
            if nested is not None:
                return nested
    return None


# ---------------------------------------------------------------------------
# TMDL parsing
# ---------------------------------------------------------------------------


def _parse_expressions(definition_dir: Path) -> dict[str, str]:
    expressions: dict[str, str] = {}
    for path in sorted(definition_dir.glob("*.tmdl")):
        try:
            text = path.read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            continue
        lines = text.splitlines()
        i = 0
        while i < len(lines):
            line = lines[i]
            if line.startswith("expression "):
                header = _header_name(line, "expression")
                if header is not None:
                    name, after = header
                    inline = after[1:].strip() if after.startswith("=") else ""
                    body_lines: list[str] = []
                    if inline:
                        body_lines.append(inline)
                    i += 1
                    while i < len(lines):
                        nxt = lines[i]
                        if nxt and not nxt[0].isspace():
                            break
                        body_lines.append(nxt)
                        i += 1
                    expressions[name] = _dedent_tabs(body_lines)
                    continue
            i += 1
    return expressions


def _parse_partition(block_lines: list[str], partition_type: str) -> dict[str, Any]:
    """Parse partition block lines (including the header) for source info."""
    result: dict[str, Any] = {"type": partition_type, "source_m": None, "expression_source": None, "entity_name": None}
    source_idx: int | None = None
    source_inline = ""
    for idx, line in enumerate(block_lines):
        stripped = line.strip()
        indent = _indent(line)
        if indent <= 1:
            continue
        if stripped == "source" or stripped.startswith("source ") or stripped.startswith("source="):
            source_idx = idx
            if "=" in stripped:
                source_inline = stripped.split("=", 1)[1].strip()
            break
    if source_idx is None:
        return result

    tail: list[str] = []
    j = source_idx + 1
    while j < len(block_lines):
        nxt = block_lines[j]
        if not nxt.strip():
            tail.append(nxt)
            j += 1
            continue
        if _indent(nxt) <= 1:
            break
        tail.append(nxt)
        j += 1

    if partition_type == "m":
        body_parts: list[str] = []
        if source_inline:
            body_parts.append(source_inline)
        if tail:
            body_parts.append(_dedent_tabs(tail))
        result["source_m"] = "\n".join(part for part in body_parts if part).strip()
        return result

    # entity partition: source block has property lines such as entityName / expressionSource
    props = tail
    for line in props:
        stripped = line.strip()
        if stripped.startswith("entityName:"):
            result["entity_name"] = _property_value(stripped[len("entityName:") :])
        elif stripped.startswith("expressionSource:"):
            result["expression_source"] = _property_value(stripped[len("expressionSource:") :])
    return result


_COLUMN_REF_RE = re.compile(
    r"(?:'((?:[^']|'')+)'|\"([^\"]+)\"|([A-Za-z_][A-Za-z0-9_.]*))\s*\[\s*([^\]]*?)\s*\]"
)
_BRACKET_REF_RE = re.compile(r"\[([^\]]+)\]")
_PROPERTY_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\s*[:=]\s*(.*)$")


_TMDL_NON_DAX_PREFIXES = ("annotation ", "///")


def _split_table_column(value: str) -> tuple[str, str] | None:
    """Split a TMDL ``Table.Column`` reference (table may be single-quoted)."""
    text = str(value or "").strip()
    if not text:
        return None
    if text.startswith("'"):
        table, end = _parse_tmdl_identifier(text)
        rest = text[end:].strip()
        if not rest.startswith("."):
            return None
        column = rest[1:].strip()
    else:
        table, sep, column = text.rpartition(".")
        if not sep:
            return None
    table, column = table.strip(), column.strip()
    return (table, column) if table and column else None


def _measure_references(
    expression: str,
    measure_names: dict[str, str],
    self_name: str,
) -> tuple[list[str], list[str]]:
    """Resolve [Measure] and Table[Column] references in a DAX expression."""
    columns: list[str] = []
    seen_columns: set[str] = set()
    column_spans: list[tuple[int, int]] = []
    for match in _COLUMN_REF_RE.finditer(expression):
        column_spans.append((match.start(), match.end()))
        column = match.group(4).strip()
        if match.group(1) is not None:
            table_ref = "'" + match.group(1).replace("''", "'") + "'"
        elif match.group(2) is not None:
            table_ref = f'"{match.group(2)}"'
        else:
            table_ref = match.group(3)
        ref = f"{table_ref}[{column}]"
        key = ref.casefold()
        if key not in seen_columns:
            seen_columns.add(key)
            columns.append(ref)

    measures: list[str] = []
    seen_measures: set[str] = set()
    self_key = self_name.casefold()
    for match in _BRACKET_REF_RE.finditer(expression):
        if any(start <= match.start() < end for start, end in column_spans):
            continue
        canonical = measure_names.get(match.group(1).strip().casefold())
        if canonical is None or canonical.casefold() == self_key:
            continue
        if canonical.casefold() not in seen_measures:
            seen_measures.add(canonical.casefold())
            measures.append(canonical)
    return measures, columns


def _parse_table_file(path: Path) -> dict[str, Any] | None:
    try:
        text = path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return None
    lines = text.splitlines()
    table_name: str | None = None
    columns: list[str] = []
    tmdl_columns: list[dict[str, Any]] = []
    measures: list[dict[str, Any]] = []
    partitions: list[dict[str, Any]] = []

    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith("table "):
            header = _header_name(line, "table")
            if header is not None:
                table_name = header[0]
            i += 1
            continue
        indent = _indent(line)
        stripped = line.strip()
        if indent == 1 and stripped.startswith("column "):
            rest = stripped[len("column ") :]
            name, end = _parse_tmdl_identifier(rest)
            after = rest[end:].strip()
            tmdl_column: dict[str, Any] = {
                "name": name,
                "data_type": None,
                "source_column": None,
                "is_hidden": False,
                "expression": None,
            }
            expr_parts: list[str] = []
            if after.startswith("=") and after[1:].strip():
                expr_parts.append(after[1:].strip())
            j = i + 1
            while j < len(lines):
                nxt = lines[j]
                if not nxt.strip():
                    j += 1
                    continue
                if _indent(nxt) <= 1:
                    break
                s = nxt.strip()
                if s == "isHidden":
                    tmdl_column["is_hidden"] = True
                    j += 1
                    continue
                if s.startswith(_TMDL_NON_DAX_PREFIXES):
                    j += 1
                    continue
                prop = _PROPERTY_RE.match(s)
                key = prop.group(1).casefold() if prop else ""
                if key == "datatype":
                    tmdl_column["data_type"] = _property_value(prop.group(2)) or None
                elif key == "sourcecolumn":
                    tmdl_column["source_column"] = _property_value(prop.group(2)) or None
                elif key == "ishidden":
                    tmdl_column["is_hidden"] = _property_value(prop.group(2)).casefold() == "true"
                elif key == "expression":
                    if prop.group(2).strip():
                        expr_parts.append(prop.group(2).strip())
                elif prop and ":" in s.split("=", 1)[0]:
                    # Other colon properties (summarizeBy, ...) are not DAX.
                    pass
                else:
                    expr_parts.append(nxt)
                j += 1
            if expr_parts and any(part.strip() for part in expr_parts):
                tmdl_column["expression"] = _dedent_tabs(expr_parts)
            tmdl_columns.append(tmdl_column)
            source_col = tmdl_column["source_column"]
            if source_col and source_col not in columns:
                columns.append(source_col)
            i = j
            continue
        if indent == 1 and stripped.startswith("measure "):
            rest = stripped[len("measure ") :]
            name, end = _parse_tmdl_identifier(rest)
            after = rest[end:].strip()
            expr_parts = []
            if after.startswith("=") and after[1:].strip():
                expr_parts.append(after[1:].strip())
            measure: dict[str, Any] = {
                "name": name,
                "expression": "",
                "format_string": None,
                "is_hidden": False,
                "referenced_measures": [],
                "referenced_columns": [],
            }
            j = i + 1
            while j < len(lines):
                nxt = lines[j]
                if not nxt.strip():
                    j += 1
                    continue
                s = nxt.strip()
                prop = _PROPERTY_RE.match(s)
                key = prop.group(1).casefold() if prop else ""
                if key in {"formatstring", "ishidden"} and _indent(nxt) >= 1:
                    if key == "formatstring":
                        measure["format_string"] = _property_value(prop.group(2)) or None
                    else:
                        measure["is_hidden"] = _property_value(prop.group(2)).casefold() == "true"
                    j += 1
                    continue
                if _indent(nxt) <= 1:
                    break
                if s == "isHidden":
                    measure["is_hidden"] = True
                    j += 1
                    continue
                if s.startswith(_TMDL_NON_DAX_PREFIXES):
                    j += 1
                    continue
                if prop and ":" in s:
                    j += 1
                    continue
                expr_parts.append(nxt)
                j += 1
            if expr_parts:
                measure["expression"] = _dedent_tabs(expr_parts)
            measures.append(measure)
            i = j
            continue
        if indent == 1 and stripped.startswith("partition "):
            rest = stripped[len("partition ") :]
            _pname, end = _parse_tmdl_identifier(rest)
            after = rest[end:].strip()
            ptype = ""
            match = re.match(r"=\s*(\w+)", after)
            if match:
                ptype = match.group(1).lower()
            block = [line]
            j = i + 1
            while j < len(lines):
                nxt = lines[j]
                if not nxt.strip():
                    block.append(nxt)
                    j += 1
                    continue
                if _indent(nxt) <= 1:
                    break
                block.append(nxt)
                j += 1
            if ptype:
                partitions.append(_parse_partition(block, ptype))
            i = j
            continue
        i += 1

    if table_name is None:
        table_name = path.stem
    return {
        "table_name": table_name,
        "columns": columns,
        "partitions": partitions,
        "tmdl_columns": tmdl_columns,
        "measures": measures,
    }


# ---------------------------------------------------------------------------
# M source extraction
# ---------------------------------------------------------------------------


def _extract_m_rename_map(chunks: list[str]) -> dict[str, str]:
    """Map M-renamed display column names back to their raw source names."""
    combined = "\n".join(chunks)
    mapping: dict[str, str] = {}
    for match in re.finditer(r"\bTable\.RenameColumns\s*\(", combined):
        args_text, _ = _extract_call_args(combined, match.end() - 1)
        parts = _split_top_level_args(args_text)
        if len(parts) < 2:
            continue
        tokens: list[str] = []
        for token_match in _M_STRING_TOKEN_RE.finditer(parts[1]):
            literal = _as_string_literal(token_match.group(0))
            if literal is not None:
                tokens.append(literal)
        for idx in range(0, len(tokens) - 1, 2):
            old_name, new_name = tokens[idx], tokens[idx + 1]
            if old_name and new_name:
                mapping[new_name] = old_name
    return mapping


def _extract_m_added_columns(chunks: list[str]) -> set[str]:
    """Return columns created inside M (AddColumn/Index/Duplicate/Expand)."""
    combined = "\n".join(chunks)
    added: set[str] = set()
    for func in ("Table.AddColumn", "Table.AddIndexColumn"):
        for match in re.finditer(rf"\b{re.escape(func)}\s*\(", combined):
            args_text, _ = _extract_call_args(combined, match.end() - 1)
            parts = _split_top_level_args(args_text)
            if len(parts) >= 2:
                literal = _as_string_literal(parts[1].strip())
                if literal:
                    added.add(literal)
    for match in re.finditer(r"\bTable\.DuplicateColumn\s*\(", combined):
        args_text, _ = _extract_call_args(combined, match.end() - 1)
        parts = _split_top_level_args(args_text)
        if len(parts) >= 3:
            literal = _as_string_literal(parts[2].strip())
            if literal:
                added.add(literal)
    for match in re.finditer(r"\bTable\.ExpandTableColumn\s*\(", combined):
        args_text, _ = _extract_call_args(combined, match.end() - 1)
        parts = _split_top_level_args(args_text)
        if len(parts) >= 3:
            for token_match in _M_STRING_TOKEN_RE.finditer(parts[2]):
                literal = _as_string_literal(token_match.group(0))
                if literal:
                    added.add(literal)
    return added


def _filter_source_columns(columns: list[str], chunks: list[str]) -> list[str]:
    """Keep only genuine raw source columns from TMDL metadata."""
    rename_map = _extract_m_rename_map(chunks)
    rename_cf = {key.casefold(): value for key, value in rename_map.items()}
    added = _extract_m_added_columns(chunks)
    added_cf = {name.casefold() for name in added}
    result: list[str] = []
    for column in columns:
        candidate = column
        seen: set[str] = set()
        while candidate:
            if candidate in rename_map and candidate not in seen:
                seen.add(candidate)
                candidate = rename_map[candidate]
                continue
            lowered = candidate.casefold()
            if lowered in rename_cf and candidate not in seen:
                seen.add(candidate)
                candidate = rename_cf[lowered]
                continue
            break
        if not candidate or candidate.casefold() in added_cf:
            continue
        if candidate not in result:
            result.append(candidate)
    return result


def _find_referenced_expressions(body: str, names: list[str]) -> list[str]:
    found: list[str] = []
    for name in names:
        quoted = re.escape(name).replace('"', '""')
        patterns = [re.compile(r'#"' + quoted + r'"')]
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            patterns.append(re.compile(r"(?<![A-Za-z0-9_.])" + re.escape(name) + r"(?![A-Za-z0-9_])"))
        if any(pattern.search(body) for pattern in patterns):
            found.append(name)
    return found


def _collect_table_chunks(
    partition_body: str,
    direct_refs: list[str],
    expressions: dict[str, str],
) -> list[str]:
    chunks: list[str] = []
    if partition_body.strip():
        chunks.append(partition_body)
    names = sorted(expressions.keys(), key=len, reverse=True)
    queue: list[str] = list(direct_refs)
    queue.extend(_find_referenced_expressions(partition_body, names))
    visited: set[str] = set()
    while queue:
        name = queue.pop(0)
        if name in visited or name not in expressions:
            continue
        visited.add(name)
        body = expressions[name]
        chunks.append(body)
        for ref in _find_referenced_expressions(body, names):
            if ref not in visited:
                queue.append(ref)
    return chunks


def _extract_native_query(args_text: str, chunks: list[str]) -> str | None:
    match = _QUERY_FIELD_RE.search(args_text)
    if match:
        token = match.group(1).strip()
        literal = _as_string_literal(token)
        if literal is not None:
            return literal
        resolved = _resolve_variable(token, chunks)
        if resolved is not None:
            return resolved
    for chunk in chunks:
        for nq in _NATIVE_QUERY_RE.finditer(chunk):
            open_idx = nq.end() - 1
            nq_args, _ = _extract_call_args(chunk, open_idx)
            parts = _split_top_level_args(nq_args)
            if len(parts) < 2:
                continue
            token = parts[1].strip()
            literal = _as_string_literal(token)
            if literal is not None:
                return literal
            resolved = _resolve_variable(token, chunks)
            if resolved is not None:
                return resolved
    return None


def _derive_site_url(url: str) -> str:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return url
    host = parsed.netloc.lower()
    parts = [p for p in parsed.path.split("/") if p]
    if "sharepoint.com" in host:
        if len(parts) >= 2 and parts[0].lower() in {"sites", "teams", "personal"}:
            return f"{parsed.scheme}://{parsed.netloc}/{parts[0]}/{parts[1]}"
    return f"{parsed.scheme}://{parsed.netloc}" if parsed.netloc else url


def _url_path(url: str) -> str | None:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    if not parsed.path:
        return None
    return unquote(parsed.path)


def _has_excel_extension(url_or_path: str | None) -> bool:
    if not url_or_path:
        return False
    clean = url_or_path.split("?", 1)[0].split("#", 1)[0].lower()
    return clean.endswith(_EXCEL_EXTENSIONS)


def _extract_items(chunks: list[str]) -> list[str]:
    items: list[str] = []
    for chunk in chunks:
        for match in _ITEM_PAIR_RE1.finditer(chunk):
            raw = match.group(1).replace('""', '"')
            value = decode_tmdl_escapes(raw)
            if value and value.lower() != "root" and value not in items:
                items.append(value)
        for match in _ITEM_PAIR_RE2.finditer(chunk):
            raw = match.group(2).replace('""', '"')
            value = decode_tmdl_escapes(raw)
            if value and value.lower() != "root" and value not in items:
                items.append(value)
    return items


def _extract_file_name(chunks: list[str]) -> str | None:
    for chunk in chunks:
        for match in _FILE_NAME_RE.finditer(chunk):
            raw = match.group(1).replace('""', '"')
            value = decode_tmdl_escapes(raw)
            if value and "." in value and not value.strip().startswith("http"):
                return value
    return None


def _base_source(model_table: str, columns: list[str]) -> dict[str, Any]:
    return {
        "model_table": model_table,
        "kind": "other",
        "server": None,
        "database": None,
        "native_query": None,
        "url": None,
        "site_url": None,
        "file_path": None,
        "sheet_or_table": None,
        "columns": list(columns),
    }


def _classify_sql_kind(server: str | None) -> str:
    host = (server or "").strip().lower()
    host = host.split("\\", 1)[0]
    if host.endswith(".sql.azuresynapse.net") or ".sql.azuresynapse.net" in host or "synapse" in host:
        return "synapse"
    return "sql"


def _extract_connectors_for_table(
    table_name: str,
    columns: list[str],
    chunks: list[str],
) -> list[dict[str, Any]]:
    combined = "\n".join(chunks)
    has_excel_workbook = "Excel.Workbook" in combined
    connectors: list[dict[str, Any]] = []

    for chunk_index, chunk in enumerate(chunks):
        for match in _CONNECTOR_RE.finditer(chunk):
            func = match.group(1)
            open_idx = match.end() - 1
            args_text, _end = _extract_call_args(chunk, open_idx)
            args = _split_top_level_args(args_text)
            entry: dict[str, Any] = _base_source(table_name, columns)
            excel_related = False

            if func in {"Sql.Database", "Sql.Databases"}:
                server = _as_string_literal(args[0]) if args else None
                database = _as_string_literal(args[1]) if func == "Sql.Database" and len(args) > 1 else None
                entry.update(
                    {
                        "kind": _classify_sql_kind(server),
                        "server": server,
                        "database": database,
                        "native_query": _extract_native_query(args_text, chunks),
                    }
                )
            elif func in {"AnalysisServices.Database", "AnalysisServices.Databases"}:
                endpoint = _as_string_literal(args[0]) if args else None
                database = _as_string_literal(args[1]) if func == "AnalysisServices.Database" and len(args) > 1 else None
                entry.update({"kind": "pbi_dataset", "url": endpoint, "database": database})
            elif func in {"SharePoint.Files", "SharePoint.Contents", "SharePoint.Tables", "SharePoint.Lists"}:
                site_url = _as_string_literal(args[0]) if args else None
                if func in {"SharePoint.Tables", "SharePoint.Lists"}:
                    kind = "sharepoint_list"
                elif func == "SharePoint.Files" or has_excel_workbook:
                    kind = "sharepoint_excel"
                    excel_related = True
                else:
                    kind = "sharepoint_list"
                entry.update({"kind": kind, "site_url": site_url, "url": site_url})
            elif func in {"Web.Contents", "Web.Page", "OData.Feed"}:
                url = _as_string_literal(args[0]) if args else None
                host = ""
                if url:
                    try:
                        host = urlsplit(url).netloc.lower()
                    except ValueError:
                        host = ""
                is_sharepoint_host = "sharepoint.com" in host or "onedrive" in host
                if is_sharepoint_host and (_has_excel_extension(url) or has_excel_workbook):
                    entry.update(
                        {
                            "kind": "sharepoint_excel",
                            "url": url,
                            "site_url": _derive_site_url(url),
                            "file_path": _url_path(url),
                        }
                    )
                    excel_related = True
                else:
                    entry.update({"kind": "web", "url": url})
            elif func in {"File.Contents", "Folder.Files", "Folder.Contents"}:
                path = _as_string_literal(args[0]) if args else None
                entry.update(
                    {
                        "kind": "file",
                        "file_path": path,
                        "url": path if path and "://" in path else None,
                    }
                )
                if has_excel_workbook and _has_excel_extension(path):
                    excel_related = True
            else:
                url = _as_string_literal(args[0]) if args else None
                entry.update({"kind": "other", "url": url})

            entry["_chunk_index"] = chunk_index
            entry["_excel_related"] = excel_related
            entry["_func"] = func
            connectors.append(entry)

    if not connectors:
        entry = _base_source(table_name, columns)
        connectors.append(entry)

    # Extract sheet/table items and workbook file names from table-level chunks.
    items = _extract_items(chunks[:1]) or _extract_items(chunks)
    file_name = _extract_file_name(chunks[:1]) or _extract_file_name(chunks)
    excel_connectors: list[dict[str, Any]] = []
    for connector in connectors:
        if connector.pop("_excel_related", False):
            excel_connectors.append(connector)
        connector.pop("_chunk_index", None)
        connector.pop("_func", None)

    if items and excel_connectors:
        excel_connectors[0]["_items"] = items
    if file_name:
        for connector in connectors:
            if connector.get("kind") == "sharepoint_excel" and not connector.get("file_path"):
                connector["file_path"] = file_name
                break

    final: list[dict[str, Any]] = []
    for connector in connectors:
        items_for_connector = connector.pop("_items", None)
        if items_for_connector:
            for item in items_for_connector:
                copy_entry = dict(connector)
                copy_entry["sheet_or_table"] = item
                final.append(copy_entry)
        else:
            final.append(connector)

    # Deduplicate while preserving order.
    deduped: list[dict[str, Any]] = []
    seen: set[tuple[Any, ...]] = set()
    for entry in final:
        key = (
            entry.get("model_table"),
            entry.get("kind"),
            entry.get("server"),
            entry.get("database"),
            entry.get("native_query"),
            entry.get("url"),
            entry.get("site_url"),
            entry.get("file_path"),
            entry.get("sheet_or_table"),
        )
        if key in seen:
            continue
        seen.add(key)
        deduped.append(entry)
    return deduped


def parse_model_definition(model_dir: str | Path) -> list[dict[str, Any]]:
    """Parse an exported TMDL model directory into a list of source dicts."""
    root = Path(model_dir)
    definition_dir = root / "definition" if (root / "definition").is_dir() else root
    tables_dir = definition_dir / "tables"
    if not tables_dir.is_dir():
        return []

    expressions = _parse_expressions(definition_dir)
    tables: list[dict[str, Any]] = []
    for path in sorted(tables_dir.glob("*.tmdl"), key=lambda p: p.name.casefold()):
        table = _parse_table_file(path)
        if table is not None:
            tables.append(table)

    measure_names: dict[str, str] = {}
    for table in tables:
        for measure in table["measures"]:
            measure_names.setdefault(measure["name"].casefold(), measure["name"])
    for table in tables:
        for measure in table["measures"]:
            refs, cols = _measure_references(measure["expression"], measure_names, measure["name"])
            measure["referenced_measures"] = refs
            measure["referenced_columns"] = cols

    def attach(entry: dict[str, Any], table: dict[str, Any]) -> dict[str, Any]:
        entry["tmdl_columns"] = copy.deepcopy(table["tmdl_columns"])
        entry["measures"] = copy.deepcopy(table["measures"])
        return entry

    sources: list[dict[str, Any]] = []

    for table in tables:
        emitted_before = len(sources)
        table_name = table["table_name"]
        raw_columns = table["columns"]
        for partition in table["partitions"]:
            ptype = partition.get("type")
            if ptype == "calculated":
                continue
            chunks: list[str] = []
            if ptype == "m":
                body = partition.get("source_m") or ""
                if not body.strip():
                    continue
                chunks = _collect_table_chunks(body, [], expressions)
            elif ptype == "entity":
                expr_name = partition.get("expression_source")
                chunks = _collect_table_chunks("", [expr_name] if expr_name else [], expressions)
                if not chunks:
                    sources.append(attach(_base_source(table_name, raw_columns), table))
                    continue
            else:
                continue

            if not chunks:
                continue
            columns = _filter_source_columns(raw_columns, chunks)
            for entry in _extract_connectors_for_table(table_name, columns, chunks):
                sources.append(attach(entry, table))

        if len(sources) == emitted_before and table["measures"]:
            sources.append(attach(_base_source(table_name, raw_columns), table))

    return sources


def parse_model_relationships(model_dir: str | Path) -> list[dict[str, Any]]:
    """Parse TMDL relationship blocks from a model directory; missing input yields []."""
    root = Path(model_dir)
    definition_dir = root / "definition" if (root / "definition").is_dir() else root
    if not definition_dir.is_dir():
        return []
    relationships_path = definition_dir / "relationships.tmdl"
    files: list[Path] = []
    if relationships_path.is_file():
        files.append(relationships_path)
    files.extend(
        path
        for path in sorted(definition_dir.glob("*.tmdl"), key=lambda p: p.name.casefold())
        if path.name.casefold() != "relationships.tmdl"
    )

    relationships: list[dict[str, Any]] = []
    for path in files:
        try:
            lines = path.read_text(encoding="utf-8-sig", errors="replace").splitlines()
        except OSError:
            continue
        i = 0
        while i < len(lines):
            line = lines[i]
            stripped = line.strip()
            if (
                _indent(line) == 0
                and stripped.startswith("relationship")
                and (len(stripped) == len("relationship") or stripped[len("relationship")] in " \t")
            ):
                header = _header_name(line, "relationship")
                relationship: dict[str, Any] = {
                    "name": header[0] if header else "",
                    "from_table": "",
                    "from_column": "",
                    "to_table": "",
                    "to_column": "",
                    "cross_filter_direction": None,
                    "is_active": True,
                }
                i += 1
                while i < len(lines):
                    nxt = lines[i]
                    if not nxt.strip():
                        i += 1
                        continue
                    if _indent(nxt) == 0:
                        break
                    prop = _PROPERTY_RE.match(nxt.strip())
                    if prop:
                        key = prop.group(1).casefold()
                        raw_value = prop.group(2).strip()
                        value = _property_value(prop.group(2))
                        if key == "fromtable":
                            relationship["from_table"] = value
                        elif key == "fromcolumn":
                            split = _split_table_column(raw_value)
                            if split and not relationship["from_table"]:
                                relationship["from_table"], relationship["from_column"] = split
                            else:
                                relationship["from_column"] = value
                        elif key == "totable":
                            relationship["to_table"] = value
                        elif key == "tocolumn":
                            split = _split_table_column(raw_value)
                            if split and not relationship["to_table"]:
                                relationship["to_table"], relationship["to_column"] = split
                            else:
                                relationship["to_column"] = value
                        elif key in {"crossfilteringbehavior", "crossfilterdirection"}:
                            relationship["cross_filter_direction"] = value or None
                        elif key == "isactive":
                            relationship["is_active"] = value.casefold() != "false"
                    i += 1
                relationships.append(relationship)
                continue
            i += 1
    return relationships


# ---------------------------------------------------------------------------
# Export orchestration
# ---------------------------------------------------------------------------


def export_model_definition(
    client: Any,
    workspace_name: str,
    dataset_name: str,
    dest_dir: str | Path,
    *,
    timeout: float = 300.0,
    fmt: str = "TMDL",
) -> Path:
    """Export a SemanticModel definition via ``fab export`` into ``dest_dir``.

    Staging happens in a temporary sibling directory and is moved into place
    only after a successful export so partial exports never overwrite state.
    """
    destination = Path(dest_dir)
    parent = destination.parent
    parent.mkdir(parents=True, exist_ok=True)
    # Short temp staging avoids Windows MAX_PATH limits for long model names.
    staging = Path(tempfile.mkdtemp(prefix="pbimon_export_"))
    try:
        item_path = f"{workspace_name}.Workspace/{dataset_name}.SemanticModel"
        client.export_item(item_path, staging, fmt=fmt, timeout=timeout)
        candidates = [
            child
            for child in staging.iterdir()
            if child.is_dir() and (child / "definition").is_dir()
        ]
        if not candidates and (staging / "definition").is_dir():
            candidates = [staging]
        if not candidates:
            raise FabError(
                f"Export for {workspace_name}/{dataset_name} produced no definition folder"
            )
        model_dir = candidates[0]
        if destination.exists():
            shutil.rmtree(destination, ignore_errors=True)
        shutil.move(str(model_dir), str(destination))
        return destination
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def collect_definition_sources(
    client: Any,
    workspace_name: str,
    dataset_name: str,
    dest_dir: str | Path,
    *,
    timeout: float = 300.0,
) -> tuple[list[dict[str, Any]], str | None]:
    """Export and parse a model definition; graceful fallback on unsupported export."""
    try:
        model_dir = export_model_definition(
            client, workspace_name, dataset_name, dest_dir, timeout=timeout
        )
    except FabAuthError as exc:
        if exc.status_code == 401:
            raise
        print(
            f"warning: definition export skipped for {workspace_name}/{dataset_name}: {exc}",
            file=sys.stderr,
        )
        return [], None
    except (FabError, OSError) as exc:
        print(
            f"warning: definition export failed for {workspace_name}/{dataset_name}: {exc}",
            file=sys.stderr,
        )
        return [], None

    try:
        sources = parse_model_definition(model_dir)
    except (OSError, UnicodeError, ValueError) as exc:
        print(
            f"warning: definition parse failed for {workspace_name}/{dataset_name}: {exc}",
            file=sys.stderr,
        )
        sources = []
    return sources, str(model_dir.resolve())
