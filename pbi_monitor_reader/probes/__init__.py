"""Read-only data-source probes for diagnosing Power BI refresh problems.

Every probe is strictly read-only: SQL probes only run guarded SELECT queries with
capped TOP samples, Synapse uses Entra tokens in memory only, and SharePoint probes
only perform Microsoft Graph GET requests.
"""

from __future__ import annotations

import datetime as _dt
import os
import shutil
import subprocess
import time
from typing import Any

PROBE_STATUSES = ("ok", "warn", "fail", "skipped")
ERROR_CLASSES = (
    "connectivity",
    "auth",
    "access_denied",
    "not_found",
    "object_missing",
    "column_mismatch",
    "type_error",
    "bad_values",
    "stale_data",
    "timeout",
    "unknown",
)
SUPPORTED_KINDS = ("sql", "synapse", "sharepoint_excel")


class AuthTokenError(RuntimeError):
    """Raised when an Azure CLI access token cannot be acquired."""


def utc_now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def make_result(
    *,
    dataset_id: str,
    model_table: str,
    kind: str,
    target: str,
    check: str,
    status: str,
    error_class: str | None = None,
    message: str = "",
    evidence: dict[str, Any] | None = None,
    probed_at: str | None = None,
    latency_ms: int = 0,
) -> dict[str, Any]:
    """Build one probe result following the pbimon probe JSON contract."""
    if status not in PROBE_STATUSES:
        raise ValueError(f"Invalid probe status: {status!r}")
    if error_class is not None and error_class not in ERROR_CLASSES:
        raise ValueError(f"Invalid probe error_class: {error_class!r}")
    return {
        "dataset_id": dataset_id,
        "model_table": model_table,
        "kind": kind,
        "target": target,
        "check": check,
        "status": status,
        "error_class": error_class,
        "message": message,
        "evidence": evidence or {},
        "probed_at": probed_at or utc_now_iso(),
        "latency_ms": int(latency_ms),
    }


def elapsed_ms(started: float, clock=time.monotonic) -> int:
    return max(0, int(round((clock() - started) * 1000)))


def sanitize_message(value: Any, limit: int = 600) -> str:
    text = " ".join(str(value).split())
    return text[:limit]


def _odbc_sqlstate(exc: BaseException) -> str | None:
    args = getattr(exc, "args", ())
    if args and isinstance(args[0], str) and len(args[0]) <= 8 and args[0].strip():
        candidate = args[0].strip()
        if candidate.isalnum():
            return candidate.upper()
    return None


def classify_db_error(exc: BaseException) -> tuple[str, str]:
    """Classify a pyodbc/ODBC failure into the probe error_class taxonomy."""
    sqlstate = _odbc_sqlstate(exc)
    message = sanitize_message(exc)
    lower = message.lower()

    if sqlstate == "42S02" or "invalid object name" in lower:
        return "object_missing", message
    if sqlstate == "42S22" or "invalid column name" in lower:
        return "column_mismatch", message
    if sqlstate in ("28000", "28001") or "login failed" in lower or "18456" in lower or "not a trusted" in lower:
        return "auth", message
    if "cannot open database" in lower or "4060" in lower or (
        "permission" in lower and ("denied" in lower or "not have" in lower)
    ) or "access denied" in lower or "not authorized" in lower:
        return "access_denied", message
    network_markers = (
        "could not open a connection",
        "tcp provider",
        "named pipes",
        "no such host",
        "ssl",
        "certificate",
        "network-related",
        "server does not exist",
        "server is not accessible",
        "connection refused",
        "unable to connect",
    )
    if sqlstate and sqlstate.startswith("08"):
        return "connectivity", message
    if any(marker in lower for marker in network_markers):
        return "connectivity", message
    if sqlstate in ("HYT00", "HYT01") or "timeout" in lower or "timed out" in lower or "time out" in lower:
        return "timeout", message
    if "conversion failed" in lower or "error converting" in lower or (
        "data type" in lower and "invalid" in lower
    ):
        return "type_error", message
    return "unknown", message


def get_az_access_token(kind: str, *, timeout: int = 30) -> str:
    """Acquire a short-lived access token from the existing Azure CLI session.

    Never runs `az login`/`az logout` and never persists the token.
    `kind` is "synapse" (Azure SQL resource) or "graph" (Microsoft Graph).
    """
    if kind == "synapse":
        args = [
            "--resource",
            "https://database.windows.net/",
            "--query",
            "accessToken",
            "-o",
            "tsv",
        ]
    elif kind == "graph":
        args = [
            "--resource-type",
            "ms-graph",
            "--query",
            "accessToken",
            "-o",
            "tsv",
        ]
    else:
        raise ValueError(f"Unknown token kind: {kind!r}")

    az = shutil.which("az")
    if not az:
        raise AuthTokenError("Azure CLI (az) is not available on PATH")
    try:
        result = subprocess.run(
            [az, "account", "get-access-token", *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env={**os.environ, "PYTHONUTF8": "1"},
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        raise AuthTokenError(f"Azure CLI token acquisition failed: {sanitize_message(exc, 200)}") from None
    token = (result.stdout or "").strip()
    if result.returncode != 0 or not token or any(ch.isspace() for ch in token):
        detail = sanitize_message(result.stderr or "empty token", 300)
        raise AuthTokenError(f"Azure CLI token acquisition failed: {detail}")
    return token


def classify_http_status(status: int) -> tuple[str, str]:
    if status == 401:
        return "auth", "authentication failed (HTTP 401)"
    if status == 403:
        return "access_denied", "access denied (HTTP 403)"
    if status == 404:
        return "not_found", "not found (HTTP 404)"
    if status == 429:
        return "connectivity", "throttled (HTTP 429)"
    if status >= 500:
        return "connectivity", f"upstream server error (HTTP {status})"
    return "unknown", f"unexpected HTTP status {status}"
