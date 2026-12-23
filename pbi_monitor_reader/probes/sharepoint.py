"""Read-only probe for Excel workbooks on SharePoint / OneDrive via Microsoft Graph."""

from __future__ import annotations

import base64
import datetime as _dt
import json
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Callable, Iterable
from xml.etree import ElementTree as ET

from . import (
    AuthTokenError,
    classify_http_status,
    elapsed_ms,
    get_az_access_token,
    make_result,
    sanitize_message,
)
from .sql import column_name, compare_columns, normalize_column

GRAPH_BASE = "https://graph.microsoft.com/v1.0"
EXCEL_ERRORS = ("#REF!", "#N/A", "#VALUE!", "#DIV/0!", "#NAME?", "#NUM!", "#NULL!", "#SPILL!", "#CALC!", "#FIELD!")
MAX_CELLS = 200_000
MAX_ROWS = 50_000
MAX_COLUMNS = 200
HEADER_SCAN_ROWS = 15
MAX_FINDING_CELLS = 25
STALE_FILE_DAYS = 30
DOWNLOAD_TIMEOUT = 30
HTTP_TIMEOUT = 30

_NUMERIC_TEXT_RE = re.compile(r"^[+-]?\d+(?:[.,;]+\d+)+$")
_SINGLE_DECIMAL_RE = re.compile(r"^[+-]?\d+[.,]\d+$")
_MALFORMED_TIME_RE = re.compile(r"^\d{1,2};\d{1,2}(?:;\d{1,2})?$")


# ---------------------------------------------------------------------------
# Pure content analyzers
# ---------------------------------------------------------------------------


def looks_malformed_number(text: str) -> bool:
    """Detect numeric-looking text with malformed separators, e.g. '6,,0175'."""
    stripped = text.strip()
    if not stripped or ";" in stripped:
        return False
    if not _NUMERIC_TEXT_RE.match(stripped):
        return False
    return not _SINGLE_DECIMAL_RE.match(stripped)


def looks_malformed_time(text: str) -> bool:
    """Detect time-looking text with semicolon separators, e.g. '14;00', '00;20'."""
    stripped = text.strip()
    return bool(_MALFORMED_TIME_RE.match(stripped))


def is_excel_error_value(value: Any) -> bool:
    return isinstance(value, str) and value.strip().upper() in EXCEL_ERRORS


def _column_letter(index: int) -> str:
    letters = ""
    while index > 0:
        index, remainder = divmod(index - 1, 26)
        letters = chr(65 + remainder) + letters
    return letters


def cell_ref(sheet_name: str, row: int, col: int) -> str:
    return f"{sheet_name}!{_column_letter(col)}{row}"


def _new_sheet_findings(name: str) -> dict[str, Any]:
    return {
        "name": name,
        "header": None,
        "error_cells": [],
        "malformed_numbers": [],
        "malformed_times": [],
        "header_whitespace": [],
        "cells_scanned": 0,
        "truncated": False,
    }


def scan_sheet_rows(
    sheet_name: str,
    rows: Iterable[Iterable[Any]],
    *,
    max_cells: int = MAX_CELLS,
    max_rows: int = MAX_ROWS,
    max_columns: int = MAX_COLUMNS,
    formula_mode: bool = False,
    findings: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Scan worksheet rows for Excel error cells, malformed values and headers.

    Pure function used by both the openpyxl path and the Graph workbook API fallback.
    In `formula_mode` only error literals inside formula strings are recorded.
    """
    result = findings if findings is not None else _new_sheet_findings(sheet_name)
    budget = max_cells - int(result.get("cells_scanned") or 0)
    candidate_header: tuple[int, list[str]] | None = None
    for row_index, row in enumerate(rows, start=1):
        if row_index > max_rows:
            result["truncated"] = True
            break
        if row is None:
            continue
        values = list(row)
        if len(values) > max_columns:
            result["truncated"] = True
            values = values[:max_columns]
        cost = max(1, len(values))
        if budget - cost < 0:
            result["truncated"] = True
            break
        budget -= cost
        if not formula_mode:
            result["cells_scanned"] = int(result.get("cells_scanned") or 0) + cost
        non_empty = [v for v in values if v is not None and not (isinstance(v, str) and v == "")]
        if not formula_mode and row_index <= HEADER_SCAN_ROWS and non_empty:
            if candidate_header is None or len(non_empty) > sum(1 for v in candidate_header[1] if v):
                header_values = ["" if v is None else str(v) for v in values]
                candidate_header = (row_index, header_values)
        if not non_empty:
            continue
        for col_index, value in enumerate(values, start=1):
            if value is None:
                continue
            if isinstance(value, str):
                stripped = value.strip()
                if not stripped:
                    continue
                if formula_mode:
                    if value.startswith("=") or value.startswith("+"):
                        upper = value.upper()
                        if any(err in upper for err in EXCEL_ERRORS):
                            ref = cell_ref(sheet_name, row_index, col_index)
                            entry = {"sheet": sheet_name, "cell": ref, "value": value, "kind": "formula_error"}
                            if not any(e["cell"] == ref and e["value"] == value for e in result["error_cells"]):
                                result["error_cells"].append(entry)
                    continue
                if is_excel_error_value(value):
                    ref = cell_ref(sheet_name, row_index, col_index)
                    entry = {"sheet": sheet_name, "cell": ref, "value": value, "kind": "error_value"}
                    if not any(e["cell"] == ref and e["value"] == value for e in result["error_cells"]):
                        result["error_cells"].append(entry)
                    continue
                if value.startswith("="):
                    continue
                if looks_malformed_time(stripped):
                    result["malformed_times"].append(
                        {"sheet": sheet_name, "cell": cell_ref(sheet_name, row_index, col_index), "value": value}
                    )
                elif looks_malformed_number(stripped):
                    result["malformed_numbers"].append(
                        {"sheet": sheet_name, "cell": cell_ref(sheet_name, row_index, col_index), "value": value}
                    )
    if not formula_mode and candidate_header is not None:
        header_row_index, header_values = candidate_header
        # If two rows tie, keep the earliest (condition only replaces on strictly larger).
        if result.get("header") is None:
            result["header"] = {"row": header_row_index, "values": header_values}
            whitespace = []
            for col_index, text in enumerate(header_values, start=1):
                if text and text != text.strip():
                    whitespace.append(
                        {
                            "sheet": sheet_name,
                            "cell": cell_ref(sheet_name, header_row_index, col_index),
                            "value": text,
                            "trimmed": text.strip(),
                        }
                    )
            result["header_whitespace"] = whitespace
    elif not formula_mode and result.get("header") is not None:
        # Subsequent scan call (e.g. Graph values chunk); keep existing header.
        pass
    return result


def extract_tables_from_xlsx(path: Path) -> list[dict[str, Any]]:
    """Extract Excel table names/sheets/columns from xlsx XML without full openpyxl load."""
    tables: list[dict[str, Any]] = []
    ns_main = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    ns_rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    ns_pkg = "http://schemas.openxmlformats.org/package/2006/relationships"
    try:
        with zipfile.ZipFile(path) as zf:
            names = set(zf.namelist())
            if "xl/workbook.xml" not in names:
                return tables
            wb_root = ET.fromstring(zf.read("xl/workbook.xml"))
            rels_root = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
            rel_map = {rel.get("Id"): rel.get("Target", "") for rel in rels_root.findall(f"{{{ns_pkg}}}Relationship")}

            def _resolve(target: str) -> str:
                target = target.lstrip("/")
                if target.startswith("xl/"):
                    return target
                return "xl/" + target

            for sheet_el in wb_root.findall(f".//{{{ns_main}}}sheet"):
                sheet_name = sheet_el.get("name") or ""
                rid = sheet_el.get(f"{{{ns_rel}}}id")
                target = rel_map.get(rid or "", "")
                if not target:
                    continue
                sheet_path = _resolve(target)
                sheet_dir = sheet_path.rsplit("/", 1)[0]
                sheet_file = sheet_path.rsplit("/", 1)[-1]
                sheet_rels_path = f"{sheet_dir}/_rels/{sheet_file}.rels"
                if sheet_rels_path not in names:
                    continue
                sheet_rels = ET.fromstring(zf.read(sheet_rels_path))
                for rel in sheet_rels.findall(f"{{{ns_pkg}}}Relationship"):
                    if "table" not in (rel.get("Type") or "").lower():
                        continue
                    table_target = rel.get("Target", "")
                    table_path = table_target.lstrip("/")
                    if not table_path.startswith("xl/"):
                        table_path = f"{sheet_dir}/{table_target.lstrip('./')}"
                    if table_path not in names:
                        continue
                    table_root = ET.fromstring(zf.read(table_path))
                    table_name = table_root.get("name") or table_root.get("displayName") or ""
                    columns = []
                    for col_el in table_root.findall(f".//{{{ns_main}}}tableColumn"):
                        col_name = col_el.get("name") or ""
                        columns.append(col_name)
                    tables.append({"name": table_name, "sheet": sheet_name, "columns": columns})
    except (zipfile.BadZipFile, KeyError, ET.ParseError, OSError):
        return tables
    return tables


def inspect_openpyxl(
    path: Path,
    *,
    max_cells: int = MAX_CELLS,
    max_rows: int = MAX_ROWS,
    max_columns: int = MAX_COLUMNS,
) -> dict[str, Any]:
    """Inspect a downloaded workbook with openpyxl (values + formulas)."""
    import openpyxl  # type: ignore

    facts: dict[str, Any] = {
        "inspection_source": "openpyxl",
        "sheet_names": [],
        "sheets": {},
        "tables": extract_tables_from_xlsx(Path(path)),
        "truncated": False,
    }
    wb_values = openpyxl.load_workbook(path, data_only=True, read_only=True)
    wb_formulas = None
    try:
        sheet_names = list(wb_values.sheetnames)
        facts["sheet_names"] = sheet_names
        remaining = max_cells
        for name in sheet_names:
            ws = wb_values[name]
            rows = ws.iter_rows(values_only=True)
            findings = scan_sheet_rows(
                name,
                rows,
                max_cells=remaining,
                max_rows=max_rows,
                max_columns=max_columns,
            )
            remaining = max(0, remaining - int(findings.get("cells_scanned") or 0))
            facts["sheets"][name] = findings
            if findings.get("truncated") or remaining <= 0:
                facts["truncated"] = True
        try:
            wb_formulas = openpyxl.load_workbook(path, data_only=False, read_only=True)
            for name in sheet_names:
                ws = wb_formulas[name]
                scan_sheet_rows(
                    name,
                    ws.iter_rows(values_only=True),
                    max_cells=remaining,
                    max_rows=max_rows,
                    max_columns=max_columns,
                    formula_mode=True,
                    findings=facts["sheets"][name],
                )
        except Exception:
            pass
    finally:
        try:
            wb_values.close()
        except Exception:
            pass
        if wb_formulas is not None:
            try:
                wb_formulas.close()
            except Exception:
                pass
    return facts


# ---------------------------------------------------------------------------
# HTTP/Graph helpers
# ---------------------------------------------------------------------------


def share_id(url: str) -> str:
    return base64.urlsafe_b64encode(url.encode("utf-8")).decode("ascii").rstrip("=")


def _http_json(
    url: str,
    token: str,
    timeout: int = HTTP_TIMEOUT,
    *,
    method: str = "GET",
    body: Any | None = None,
    headers: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Call Microsoft Graph for JSON; never raises for HTTP/network errors."""
    request_headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    }
    data: bytes | None = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        request_headers["Content-Type"] = "application/json"
    if headers:
        request_headers.update({str(key): str(value) for key, value in headers.items()})
    request = urllib.request.Request(url, headers=request_headers, data=data, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
            try:
                payload = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                payload = None
            response_headers = (
                {str(key).lower(): value for key, value in response.headers.items()}
                if response.headers
                else {}
            )
            return {
                "ok": True,
                "status": response.status,
                "data": payload,
                "headers": response_headers,
                "error_class": None,
                "message": "",
            }
    except urllib.error.HTTPError as exc:
        body = b""
        try:
            body = exc.read(600)
        except Exception:
            pass
        detail = ""
        try:
            parsed = json.loads(body.decode("utf-8")) if body else {}
            err = parsed.get("error") if isinstance(parsed, dict) else None
            if isinstance(err, dict):
                detail = f"{err.get('code', '')}: {err.get('message', '')}".strip(": ")
        except Exception:
            detail = sanitize_message(body.decode("utf-8", "replace"), 200)
        error_class, base_msg = classify_http_status(exc.code)
        message = f"{base_msg}: {sanitize_message(detail, 220)}" if detail else base_msg
        return {"ok": False, "status": exc.code, "data": None, "error_class": error_class, "message": message}
    except (socket.timeout, TimeoutError):
        return {"ok": False, "status": None, "data": None, "error_class": "timeout", "message": "Graph request timed out"}
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", exc)
        is_timeout = isinstance(reason, (socket.timeout, TimeoutError)) or "timed out" in str(reason).lower()
        return {
            "ok": False,
            "status": None,
            "data": None,
            "error_class": "timeout" if is_timeout else "connectivity",
            "message": f"Graph request failed: {sanitize_message(reason, 200)}",
        }
    except OSError as exc:
        return {
            "ok": False,
            "status": None,
            "data": None,
            "error_class": "connectivity",
            "message": f"Graph request failed: {sanitize_message(exc, 200)}",
        }


def _site_fallback_urls(url: str) -> list[str]:
    """Build Graph site-path candidates for a SharePoint URL (shares API fallback)."""
    try:
        parsed = urllib.parse.urlparse(url)
    except ValueError:
        return []
    host = parsed.hostname or ""
    segments = [urllib.parse.unquote(seg) for seg in parsed.path.split("/") if seg]
    if not host or len(segments) < 3:
        return []
    if segments[0] not in ("sites", "teams"):
        return []
    site_path = f"{segments[0]}/{segments[1]}"
    rest = segments[2:]
    candidates: list[list[str]] = []
    prefixes = ("Documentos compartidos", "Shared Documents", "Documentos", "Shared", "Documentos de la biblioteca")
    for prefix in prefixes:
        if rest and rest[0].casefold() == prefix.casefold():
            candidates.append(rest[1:])
    candidates.append(rest)
    urls: list[str] = []
    for candidate in candidates:
        if not candidate:
            continue
        encoded_path = "/".join(urllib.parse.quote(seg, safe="") for seg in candidate)
        urls.append(
            f"{GRAPH_BASE}/sites/{host}:/{site_path}:/drive/root:/{encoded_path}"
        )
    return urls


def resolve_drive_item(token: str, url: str) -> dict[str, Any]:
    """Resolve a SharePoint/OneDrive URL to a driveItem metadata dict.

    Returns {"ok": bool, "item": dict|None, "method": str, "drive_id": str,
             "error_class": str|None, "message": str}
    """
    share_encoded = share_id(url)
    shares_url = (
        f"{GRAPH_BASE}/shares/u!{share_encoded}/driveItem"
        "?$select=id,name,size,lastModifiedDateTime,lastModifiedBy,webUrl,parentReference,file,folder"
    )
    first = _http_json(shares_url, token)
    if first["ok"] and isinstance(first.get("data"), dict):
        item = first["data"]
        drive_id = ((item.get("parentReference") or {}).get("driveId")) or ""
        return {
            "ok": True,
            "item": item,
            "method": "shares_u",
            "drive_id": drive_id,
            "error_class": None,
            "message": "",
        }
    shares_error = (first.get("error_class") or "unknown", first.get("message") or "")
    if shares_error[0] in ("auth", "access_denied"):
        # An access denial on the share link is itself a clear diagnosis.
        return {"ok": False, "item": None, "method": "shares_u", "drive_id": "", "error_class": shares_error[0], "message": shares_error[1]}

    # Fallback: resolve via site path.
    fallback_errors: list[str] = []
    for candidate_url in _site_fallback_urls(url):
        result = _http_json(candidate_url + "?$select=id,name,size,lastModifiedDateTime,lastModifiedBy,webUrl,parentReference,file,folder", token)
        if result["ok"] and isinstance(result.get("data"), dict):
            item = result["data"]
            drive_id = ((item.get("parentReference") or {}).get("driveId")) or ""
            return {
                "ok": True,
                "item": item,
                "method": "site_path",
                "drive_id": drive_id,
                "error_class": None,
                "message": "",
            }
        if result.get("error_class") in ("auth", "timeout", "connectivity"):
            return {
                "ok": False,
                "item": None,
                "method": "site_path",
                "drive_id": "",
                "error_class": result.get("error_class"),
                "message": result.get("message") or "Graph request failed",
            }
        fallback_errors.append(str(result.get("message") or result.get("status")))
    error_class = shares_error[0] if shares_error[0] != "unknown" else "not_found"
    message = shares_error[1] or "Share link could not be resolved"
    if fallback_errors:
        message += f" (site-path fallback: {sanitize_message('; '.join(fallback_errors), 180)})"
    return {"ok": False, "item": None, "method": "shares_u+site_path", "drive_id": "", "error_class": error_class, "message": message}


def _prune_download_cache(
    cache_dir: Path,
    *,
    keep_path: Path | None = None,
    max_age_days: int = 14,
    max_files: int = 50,
) -> int:
    """Delete expired/excess ``sp_*`` cache files; never touches keep_path or .tmp."""
    cache_dir = Path(cache_dir)
    if not cache_dir.is_dir():
        return 0
    keep = keep_path.resolve() if keep_path is not None else None
    entries: list[tuple[float, Path]] = []
    try:
        candidates = list(cache_dir.glob("sp_*"))
    except OSError:
        return 0
    for path in candidates:
        if path.name.endswith(".tmp"):
            continue
        try:
            if not path.is_file():
                continue
            mtime = path.stat().st_mtime
            if keep is not None and path.resolve() == keep:
                continue
        except OSError:
            continue
        entries.append((mtime, path))
    removed = 0
    cutoff = time.time() - max_age_days * 86400
    survivors: list[tuple[float, Path]] = []
    for mtime, path in entries:
        if max_age_days > 0 and mtime < cutoff:
            try:
                path.unlink()
                removed += 1
                continue
            except OSError:
                pass
        survivors.append((mtime, path))
    if max_files > 0 and len(survivors) > max_files:
        survivors.sort(key=lambda item: (item[0], item[1].name))
        for _mtime, path in survivors[: len(survivors) - max_files]:
            try:
                path.unlink()
                removed += 1
            except OSError:
                pass
    return removed


def download_item_to_cache(
    *,
    token: str,
    drive_id: str,
    item: dict[str, Any],
    cache_dir: Path,
    timeout: int = DOWNLOAD_TIMEOUT,
) -> dict[str, Any]:
    """Download a driveItem into cache_dir when needed; returns path/info without raising."""
    item_id = str(item.get("id") or "item")
    name = str(item.get("name") or "workbook.xlsx")
    ext = Path(name).suffix.lower() or ".xlsx"
    safe_id = re.sub(r"[^A-Za-z0-9._-]", "_", item_id)
    modified = re.sub(r"[^0-9A-Za-z]", "", str(item.get("lastModifiedDateTime") or ""))
    cache_name = f"sp_{safe_id}_{modified}{ext}" if modified else f"sp_{safe_id}{ext}"
    cache_path = Path(cache_dir) / cache_name
    expected_size = item.get("size")
    if cache_path.is_file() and (not isinstance(expected_size, int) or cache_path.stat().st_size == expected_size):
        _prune_download_cache(Path(cache_dir), keep_path=cache_path)
        return {"path": cache_path, "reused_cache": True, "downloaded": False, "error": None}

    download_url = item.get("@microsoft.graph.downloadUrl")
    if not download_url and drive_id and item_id:
        full = _http_json(f"{GRAPH_BASE}/drives/{urllib.parse.quote(drive_id, safe='')}/items/{urllib.parse.quote(item_id, safe='')}", token)
        if full["ok"] and isinstance(full.get("data"), dict):
            item.update(full["data"])
            download_url = item.get("@microsoft.graph.downloadUrl")
    if not download_url:
        # Try item metadata without $select as a second chance for the downloadUrl annotation.
        return {"path": None, "reused_cache": False, "downloaded": False, "error": "download_url_unavailable"}
    try:
        request = urllib.request.Request(download_url, headers={"User-Agent": "pbimon-probe/1.0"}, method="GET")
        tmp_path = cache_path.with_suffix(cache_path.suffix + ".tmp")
        with urllib.request.urlopen(request, timeout=timeout) as response:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            with open(tmp_path, "wb") as handle:
                total = 0
                while True:
                    chunk = response.read(65536)
                    if not chunk:
                        break
                    handle.write(chunk)
                    total += len(chunk)
                    if total > 200 * 1024 * 1024:  # 200 MB safety cap
                        raise OSError("download exceeded 200 MB safety cap")
        tmp_path.replace(cache_path)
        _prune_download_cache(Path(cache_dir), keep_path=cache_path)
        return {"path": cache_path, "reused_cache": False, "downloaded": True, "error": None}
    except urllib.error.HTTPError as exc:
        return {"path": None, "reused_cache": False, "downloaded": False, "error": f"HTTP {exc.code}: {sanitize_message(exc.reason, 120)}"}
    except (socket.timeout, TimeoutError):
        return {"path": None, "reused_cache": False, "downloaded": False, "error": "download timed out"}
    except (urllib.error.URLError, OSError) as exc:
        return {"path": None, "reused_cache": False, "downloaded": False, "error": sanitize_message(exc, 200)}


def _graph_table_url(table_name: str) -> str:
    escaped = table_name.replace("'", "''")
    return urllib.parse.quote(escaped, safe="")


def inspect_via_graph(
    token: str,
    drive_id: str,
    item_id: str,
    *,
    max_cells: int = MAX_CELLS,
    timeout: int = HTTP_TIMEOUT,
) -> dict[str, Any]:
    """Fallback workbook inspection through the read-only Graph workbook API."""
    base = f"{GRAPH_BASE}/drives/{urllib.parse.quote(drive_id, safe='')}/items/{urllib.parse.quote(item_id, safe='')}/workbook"
    facts: dict[str, Any] = {
        "inspection_source": "graph_workbook_api",
        "sheet_names": [],
        "sheets": {},
        "tables": [],
        "truncated": False,
    }
    ws_result = _http_json(f"{base}/worksheets", token, timeout=timeout)
    if not ws_result["ok"]:
        return {
            "error_class": ws_result.get("error_class") or "unknown",
            "message": ws_result.get("message") or "Graph workbook worksheets request failed",
            "facts": None,
        }
    worksheets = ((ws_result.get("data") or {}).get("value")) or []
    sheet_names = [str(ws.get("name") or "") for ws in worksheets]
    facts["sheet_names"] = sheet_names

    tables_result = _http_json(f"{base}/tables", token, timeout=timeout)
    if tables_result["ok"]:
        for table in ((tables_result.get("data") or {}).get("value")) or []:
            table_name = str(table.get("name") or "")
            columns: list[str] = []
            if table_name:
                cols_url = f"{base}/tables('{_graph_table_url(table_name)}')/columns"
                cols_result = _http_json(cols_url, token, timeout=timeout)
                if cols_result["ok"]:
                    columns = [str(c.get("name") or "") for c in ((cols_result.get("data") or {}).get("value")) or []]
            facts["tables"].append({"name": table_name, "sheet": None, "columns": columns})

    remaining = max_cells
    for sheet_name in sheet_names:
        if remaining <= 0:
            facts["truncated"] = True
            facts["sheets"][sheet_name] = _new_sheet_findings(sheet_name)
            continue
        escaped = sheet_name.replace("'", "''")
        range_url = f"{base}/worksheets('{urllib.parse.quote(escaped, safe='')}')/usedRange(valuesOnly=true)"
        range_result = _http_json(range_url, token, timeout=timeout)
        findings = _new_sheet_findings(sheet_name)
        if range_result["ok"] and isinstance(range_result.get("data"), dict):
            data = range_result["data"]
            cell_count = data.get("cellCount")
            values = data.get("values") or []
            if isinstance(cell_count, int) and cell_count > remaining:
                findings["truncated"] = True
                facts["truncated"] = True
            else:
                scan_sheet_rows(
                    sheet_name,
                    values,
                    max_cells=remaining,
                    max_rows=MAX_ROWS,
                    max_columns=MAX_COLUMNS,
                    findings=findings,
                )
                remaining = max(0, remaining - int(findings.get("cells_scanned") or 0))
                if findings.get("truncated"):
                    facts["truncated"] = True
        facts["sheets"][sheet_name] = findings
    return {"error_class": None, "message": "", "facts": facts}


# ---------------------------------------------------------------------------
# Check builders
# ---------------------------------------------------------------------------


def _facts_from_full_scan(facts: dict[str, Any]) -> dict[str, Any]:
    return facts


def build_workbook_checks(
    *,
    dataset_id: str,
    model_table: str,
    kind: str,
    target: str,
    facts: dict[str, Any],
    expected_columns: Iterable[Any] | None = None,
    expected_sheet: str | None = None,
) -> list[dict[str, Any]]:
    """Turn workbook facts into probe results (structure, names, columns, cell hygiene)."""
    results: list[dict[str, Any]] = []
    sheet_names = [str(n) for n in facts.get("sheet_names") or []]
    sheets: dict[str, Any] = facts.get("sheets") or {}
    tables: list[dict[str, Any]] = facts.get("tables") or []

    results.append(
        make_result(
            dataset_id=dataset_id,
            model_table=model_table,
            kind=kind,
            target=target,
            check="workbook",
            status="ok",
            error_class=None,
            message=f"Workbook inspected: {len(sheet_names)} worksheet(s), {len(tables)} table(s)",
            evidence={
                "inspection_source": facts.get("inspection_source"),
                "worksheets": sheet_names,
                "tables": [
                    {"name": t.get("name"), "sheet": t.get("sheet"), "columns": t.get("columns") or []}
                    for t in tables
                ],
                "truncated": bool(facts.get("truncated")),
                "cache_path": facts.get("cache_path"),
                "download_error": facts.get("download_error"),
                "scan": {
                    "cells_scanned": sum(int((s or {}).get("cells_scanned") or 0) for s in sheets.values()),
                    "max_cells": MAX_CELLS,
                },
            },
        )
    )

    # 1. Worksheet names with leading/trailing whitespace.
    whitespace_sheets = [
        {"name": name, "repr": repr(name), "trimmed": name.strip()}
        for name in sheet_names
        if name != name.strip()
    ]
    if whitespace_sheets:
        results.append(
            make_result(
                dataset_id=dataset_id,
                model_table=model_table,
                kind=kind,
                target=target,
                check="worksheet_names",
                status="fail",
                error_class="bad_values",
                message=(
                    "Worksheet name(s) contain leading/trailing whitespace: "
                    + ", ".join(repr(w["name"]) for w in whitespace_sheets)
                ),
                evidence={"whitespace_names": whitespace_sheets, "worksheets": sheet_names},
            )
        )
    else:
        results.append(
            make_result(
                dataset_id=dataset_id,
                model_table=model_table,
                kind=kind,
                target=target,
                check="worksheet_names",
                status="ok",
                error_class=None,
                message="Worksheet names have no leading/trailing whitespace",
                evidence={"worksheets": sheet_names},
            )
        )

    # 2. Expected sheet or table exists.
    if expected_sheet:
        available = list(sheet_names) + [str(t.get("name") or "") for t in tables]
        if expected_sheet in available:
            results.append(
                make_result(
                    dataset_id=dataset_id,
                    model_table=model_table,
                    kind=kind,
                    target=target,
                    check="expected_sheet",
                    status="ok",
                    error_class=None,
                    message=f"Expected sheet/table {expected_sheet!r} found",
                    evidence={"expected": expected_sheet, "matched": expected_sheet, "available": available},
                )
            )
        else:
            needle = expected_sheet.strip().casefold()
            close = [name for name in available if name.strip().casefold() == needle or name.casefold() == expected_sheet.casefold()]
            if close:
                message = (
                    f"Expected sheet/table {expected_sheet!r} not found; closest name(s) differ by whitespace/case: "
                    + ", ".join(repr(n) for n in close)
                )
            else:
                message = f"Expected sheet/table {expected_sheet!r} not found in workbook"
            results.append(
                make_result(
                    dataset_id=dataset_id,
                    model_table=model_table,
                    kind=kind,
                    target=target,
                    check="expected_sheet",
                    status="fail",
                    error_class="not_found",
                    message=message,
                    evidence={"expected": expected_sheet, "closest_matches": close, "available": available},
                )
            )

    # 3. Columns comparison: union of table columns and header rows.
    expected_list = [column_name(c) for c in (expected_columns or []) if column_name(c)]
    table_columns: list[str] = []
    for table in tables:
        table_columns.extend(str(c) for c in (table.get("columns") or []))
    header_columns_by_sheet: dict[str, list[str]] = {}
    for name, sheet in sheets.items():
        header = (sheet or {}).get("header") or {}
        header_columns_by_sheet[name] = [str(v) for v in (header.get("values") or []) if str(v).strip()]
    available_columns: list[str] = []
    seen_norm: set[str] = set()
    for col in table_columns + [c for cols in header_columns_by_sheet.values() for c in cols]:
        norm = normalize_column(col)
        if norm and norm not in seen_norm:
            seen_norm.add(norm)
            available_columns.append(col)
    if not expected_list:
        results.append(
            make_result(
                dataset_id=dataset_id,
                model_table=model_table,
                kind=kind,
                target=target,
                check="columns",
                status="skipped",
                error_class=None,
                message="No expected columns in inventory to compare",
                evidence={"available_columns": available_columns},
            )
        )
    else:
        diff = compare_columns(expected_list, available_columns)
        evidence = {
            **diff,
            "table_columns": table_columns,
            "header_columns": header_columns_by_sheet,
        }
        if diff["missing"]:
            results.append(
                make_result(
                    dataset_id=dataset_id,
                    model_table=model_table,
                    kind=kind,
                    target=target,
                    check="columns",
                    status="fail",
                    error_class="column_mismatch",
                    message=f"Expected column(s) missing from workbook headers/tables: {', '.join(diff['missing'])}",
                    evidence=evidence,
                )
            )
        else:
            results.append(
                make_result(
                    dataset_id=dataset_id,
                    model_table=model_table,
                    kind=kind,
                    target=target,
                    check="columns",
                    status="ok",
                    error_class=None,
                    message="Workbook headers/tables contain all expected columns",
                    evidence=evidence,
                )
            )

    # 4. Error cells / malformed numbers / malformed times / header whitespace.
    error_cells: list[dict[str, Any]] = []
    malformed_numbers: list[dict[str, Any]] = []
    malformed_times: list[dict[str, Any]] = []
    header_whitespace: list[dict[str, Any]] = []
    for name, sheet in sheets.items():
        sheet = sheet or {}
        error_cells.extend(sheet.get("error_cells") or [])
        malformed_numbers.extend(sheet.get("malformed_numbers") or [])
        malformed_times.extend(sheet.get("malformed_times") or [])
        header_whitespace.extend(sheet.get("header_whitespace") or [])

    def _finding_check(check: str, items: list[dict[str, Any]], description: str, status: str, error_class: str) -> dict[str, Any]:
        if items:
            cells = items[:MAX_FINDING_CELLS]
            return make_result(
                dataset_id=dataset_id,
                model_table=model_table,
                kind=kind,
                target=target,
                check=check,
                status=status,
                error_class=error_class,
                message=f"{len(items)} {description}; first: {items[0].get('cell')} = {items[0].get('value')!r}",
                evidence={"count": len(items), "cells": cells, "sample_limit": MAX_FINDING_CELLS},
            )
        return make_result(
            dataset_id=dataset_id,
            model_table=model_table,
            kind=kind,
            target=target,
            check=check,
            status="ok",
            error_class=None,
            message=f"No {description} found",
            evidence={"count": 0},
        )

    results.append(_finding_check("error_cells", error_cells, "Excel error cell(s)", "fail", "bad_values"))
    results.append(
        _finding_check("malformed_numeric_text", malformed_numbers, "malformed numeric text cell(s)", "fail", "bad_values")
    )
    results.append(
        _finding_check("malformed_time_text", malformed_times, "malformed time text cell(s)", "fail", "bad_values")
    )
    results.append(
        _finding_check("header_whitespace", header_whitespace, "header(s) with leading/trailing whitespace", "warn", "bad_values")
    )
    return results


def _parse_iso(value: Any) -> _dt.datetime | None:
    if not isinstance(value, str) or not value:
        return None
    text = value.strip().replace("Z", "+00:00")
    try:
        parsed = _dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=_dt.timezone.utc)
    return parsed


# ---------------------------------------------------------------------------
# Probe entry point
# ---------------------------------------------------------------------------


def probe_source(
    source: dict[str, Any],
    dataset_id: str,
    *,
    context: dict[str, Any] | None = None,
    token_loader: Callable[[], str] | None = None,
    cache_dir: str | Path | None = None,
    reference_date: _dt.date | None = None,
    max_cells: int = MAX_CELLS,
) -> list[dict[str, Any]]:
    """Probe one SharePoint Excel source and return result dicts (never raises)."""
    context = context if context is not None else {}
    model_table = str(source.get("model_table") or "")
    kind = str(source.get("kind") or "sharepoint_excel")
    url = str(source.get("url") or "").strip()
    if not url:
        site_url = str(source.get("site_url") or "").strip()
        file_path = str(source.get("file_path") or "").strip()
        if site_url and file_path:
            url = site_url.rstrip("/") + "/" + file_path.lstrip("/")
        else:
            url = site_url or file_path
    target = url or "<missing-url>"
    expected_columns = source.get("columns") or []
    expected_sheet = str(source.get("sheet_or_table") or "").strip() or None
    results: list[dict[str, Any]] = []
    started = time.monotonic()

    if not url:
        results.append(
            make_result(
                dataset_id=dataset_id,
                model_table=model_table,
                kind=kind,
                target=target,
                check="connectivity",
                status="fail",
                error_class="not_found",
                message="Source has no SharePoint URL or file path",
                evidence={"url": source.get("url"), "site_url": source.get("site_url"), "file_path": source.get("file_path")},
                latency_ms=elapsed_ms(started),
            )
        )
        return results

    try:
        token = (token_loader or (lambda: get_az_access_token("graph")))()
    except AuthTokenError as exc:
        results.append(
            make_result(
                dataset_id=dataset_id,
                model_table=model_table,
                kind=kind,
                target=target,
                check="connectivity",
                status="fail",
                error_class="auth",
                message=f"Microsoft Graph token unavailable: {exc}",
                latency_ms=elapsed_ms(started),
            )
        )
        return results
    except Exception as exc:
        results.append(
            make_result(
                dataset_id=dataset_id,
                model_table=model_table,
                kind=kind,
                target=target,
                check="connectivity",
                status="fail",
                error_class="auth",
                message=f"Microsoft Graph token unavailable: {sanitize_message(exc, 200)}",
                latency_ms=elapsed_ms(started),
            )
        )
        return results

    try:
        resolved = resolve_drive_item(token, url)
        if not resolved["ok"]:
            results.append(
                make_result(
                    dataset_id=dataset_id,
                    model_table=model_table,
                    kind=kind,
                    target=target,
                    check="connectivity",
                    status="fail",
                    error_class=resolved.get("error_class") or "unknown",
                    message=f"Could not resolve SharePoint URL: {resolved.get('message') or 'unknown error'}",
                    evidence={"url": url, "method": resolved.get("method")},
                    latency_ms=elapsed_ms(started),
                )
            )
            return results
        item = dict(resolved["item"])
        drive_id = str(resolved.get("drive_id") or ((item.get("parentReference") or {}).get("driveId")) or "")
        item_id = str(item.get("id") or "")
        results.append(
            make_result(
                dataset_id=dataset_id,
                model_table=model_table,
                kind=kind,
                target=target,
                check="connectivity",
                status="ok",
                error_class=None,
                message=f"Resolved SharePoint file {item.get('name')!r}",
                evidence={
                    "url": url,
                    "resolution_method": resolved.get("method"),
                    "item_id": item_id,
                    "drive_id": drive_id,
                    "name": item.get("name"),
                    "web_url": item.get("webUrl"),
                },
                latency_ms=elapsed_ms(started),
            )
        )

        # Metadata / last modified.
        meta_started = time.monotonic()
        modified = _parse_iso(item.get("lastModifiedDateTime"))
        ref_date = reference_date or _dt.date.today()
        modified_age_days = None
        if modified is not None:
            modified_age_days = (ref_date - modified.date()).days
        last_modified_by = item.get("lastModifiedBy") or {}
        modifier = None
        if isinstance(last_modified_by, dict):
            user = last_modified_by.get("user") or {}
            if isinstance(user, dict):
                modifier = user.get("email") or user.get("displayName")
            if not modifier:
                app = last_modified_by.get("application") or {}
                if isinstance(app, dict):
                    modifier = app.get("displayName")
        stale_file = modified_age_days is not None and modified_age_days > STALE_FILE_DAYS
        results.append(
            make_result(
                dataset_id=dataset_id,
                model_table=model_table,
                kind=kind,
                target=target,
                check="metadata",
                status="warn" if stale_file else "ok",
                error_class="stale_data" if stale_file else None,
                message=(
                    f"File last modified {item.get('lastModifiedDateTime')} ({modified_age_days} days ago)"
                    + (" - source workbook appears stale" if stale_file else "")
                    if modified_age_days is not None
                    else f"File last modified {item.get('lastModifiedDateTime')}"
                ),
                evidence={
                    "name": item.get("name"),
                    "size": item.get("size"),
                    "last_modified": item.get("lastModifiedDateTime"),
                    "last_modified_by": modifier,
                    "modified_age_days": modified_age_days,
                    "stale_threshold_days": STALE_FILE_DAYS,
                    "file": item.get("file"),
                    "web_url": item.get("webUrl"),
                    "item_id": item_id,
                    "drive_id": drive_id,
                },
                latency_ms=elapsed_ms(meta_started),
            )
        )

        # Workbook content inspection: download into cache + openpyxl, fallback Graph workbook API.
        wb_started = time.monotonic()
        cache_path = Path(cache_dir) if cache_dir is not None else Path("state/cache")
        download_info = download_item_to_cache(token=token, drive_id=drive_id, item=item, cache_dir=cache_path)
        facts: dict[str, Any] | None = None
        inspection_error: tuple[str, str] | None = None
        downloaded_path = download_info.get("path")
        openpyxl_error: str | None = None
        if downloaded_path is not None:
            try:
                facts = inspect_openpyxl(Path(downloaded_path), max_cells=max_cells)
                facts["cache_path"] = str(downloaded_path)
                facts["download_error"] = download_info.get("error")
            except Exception as exc:
                openpyxl_error = sanitize_message(exc, 220)
        if facts is None and downloaded_path is not None:
            # openpyxl import/parse failure: fall through to the Graph workbook API.
            graph_result = inspect_via_graph(token, drive_id, item_id, max_cells=max_cells)
            if graph_result.get("facts") is not None:
                facts = graph_result["facts"]
                facts["download_error"] = download_info.get("error")
                facts["cache_path"] = None
            else:
                inspection_error = (
                    "bad_values",
                    f"openpyxl parsing failed ({openpyxl_error or 'unknown'}); "
                    f"Graph workbook API fallback failed: {graph_result.get('message')}",
                )
        if facts is None and downloaded_path is None:
            download_error = download_info.get("error") or "download failed"
            graph_result = inspect_via_graph(token, drive_id, item_id, max_cells=max_cells)
            if graph_result.get("facts") is not None:
                facts = graph_result["facts"]
                facts["download_error"] = download_error
                facts["cache_path"] = None
            else:
                inspection_error = (
                    graph_result.get("error_class") or "unknown",
                    f"Workbook download failed ({download_error}); Graph workbook API fallback failed: {graph_result.get('message')}",
                )
        if facts is None:
            error_class, message = inspection_error or ("unknown", "Workbook inspection failed")
            results.append(
                make_result(
                    dataset_id=dataset_id,
                    model_table=model_table,
                    kind=kind,
                    target=target,
                    check="workbook",
                    status="fail",
                    error_class=error_class,
                    message=message,
                    evidence={
                        "url": url,
                        "download_error": download_info.get("error"),
                        "cache_path": str(downloaded_path) if downloaded_path else None,
                    },
                    latency_ms=elapsed_ms(wb_started),
                )
            )
            return results

        checks = build_workbook_checks(
            dataset_id=dataset_id,
            model_table=model_table,
            kind=kind,
            target=target,
            facts=facts,
            expected_columns=expected_columns,
            expected_sheet=expected_sheet,
        )
        for check in checks:
            check["latency_ms"] = elapsed_ms(wb_started)
        results.extend(checks)
    except Exception as exc:
        results.append(
            make_result(
                dataset_id=dataset_id,
                model_table=model_table,
                kind=kind,
                target=target,
                check="probe",
                status="fail",
                error_class="unknown",
                message=f"Unexpected SharePoint probe error: {sanitize_message(exc, 240)}",
                latency_ms=elapsed_ms(started),
            )
        )
    return results


def list_shared_with_me(token: str, *, top: int = 25) -> dict[str, Any]:
    """Read-only helper listing files shared with the signed-in user."""
    result = _http_json(f"{GRAPH_BASE}/me/drive/sharedWithMe?$top={int(top)}", token)
    if not result["ok"]:
        return result
    items = []
    for item in ((result.get("data") or {}).get("value") or []):
        remote = item.get("remoteItem") or {}
        items.append(
            {
                "name": item.get("name") or remote.get("name"),
                "web_url": item.get("webUrl") or remote.get("webUrl"),
                "size": remote.get("size"),
                "last_modified": remote.get("lastModifiedDateTime"),
                "id": item.get("id") or remote.get("id"),
                "drive_id": ((remote.get("parentReference") or {}).get("driveId")),
            }
        )
    return {"ok": True, "items": items, "status": result.get("status"), "error_class": None, "message": ""}
