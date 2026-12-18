"""Thin read-only wrapper over the Fabric CLI (``fab``).

All calls are read-only REST queries or definition exports. The client never
invokes auth login/logout and never stores tokens or credentials.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Callable

DEFAULT_TIMEOUT = 120.0
DEFAULT_EXPORT_TIMEOUT = 300.0
DEFAULT_MAX_RETRIES = 3
DEFAULT_BACKOFF_BASE = 1.5

_RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


class FabError(Exception):
    """Base class for all Fabric client failures."""


class FabClientError(FabError):
    """Configuration, process execution, or response parsing failure."""


class FabCliError(FabClientError):
    """The Fabric CLI process exited with a non-zero exit code."""

    def __init__(
        self,
        message: str,
        *,
        args: list[str] | None = None,
        returncode: int | None = None,
        stdout: str | None = None,
        stderr: str | None = None,
    ) -> None:
        super().__init__(message)
        self.args_list = list(args or [])
        self.returncode = returncode
        self.stdout = stdout or ""
        self.stderr = stderr or ""


class FabTimeoutError(FabClientError):
    """The Fabric CLI process exceeded its timeout."""


class FabParseError(FabClientError):
    """The Fabric CLI returned output that could not be parsed as JSON."""

    def __init__(self, message: str, *, stdout: str | None = None, stderr: str | None = None) -> None:
        super().__init__(message)
        self.stdout = stdout or ""
        self.stderr = stderr or ""


class FabApiError(FabError):
    """A Fabric / Power BI REST API call returned an error status code."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int,
        path: str | None = None,
        code: str | None = None,
        payload: Any = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.path = path
        self.code = code
        self.payload = payload


class FabAuthError(FabApiError):
    """Authentication / authorization failure (HTTP 401 or 403)."""


class FabNotFoundError(FabApiError):
    """Resource not found (HTTP 404)."""


class FabRateLimitError(FabApiError):
    """Rate limit exhausted after retries (HTTP 429)."""


def _default_fab_name() -> str:
    return "fab.cmd" if os.name == "nt" else "fab"


def resolve_fab_cmd(fab_cmd: str | None = None) -> str:
    """Resolve the Fabric CLI executable / shim path.

    On Windows the ``fab.cmd`` shim is preferred because ``fab.exe`` is blocked.
    Bare commands are looked up first in ``~/.local/bin`` and then on PATH.
    """
    raw = (fab_cmd or os.environ.get("PBIMON_FAB_CMD") or "").strip() or _default_fab_name()
    local_bin = Path.home() / ".local" / "bin"

    if os.path.isabs(raw) or os.sep in raw or "/" in raw:
        candidate = Path(raw).expanduser()
        if candidate.is_file():
            return str(candidate)
        found = shutil.which(raw)
        if found:
            return found
        raise FabClientError(f"Fabric CLI not found: {raw}")

    names = [raw]
    if os.name == "nt" and raw.lower() in {"fab", "fab.cmd"}:
        names = ["fab.cmd", "fab"]

    for name in names:
        shim = local_bin / name
        if shim.is_file():
            return str(shim)

    search_names = list(names)
    if os.name == "nt" and "fab.cmd" not in [n.lower() for n in search_names]:
        search_names.append("fab.cmd")
    for name in search_names:
        found = shutil.which(name)
        if found:
            if os.name == "nt" and Path(found).suffix.lower() == ".exe" and Path(found).stem.lower() == "fab":
                # fab.exe is blocked on Windows; only the .cmd shim is usable.
                continue
            return found

    raise FabClientError(
        f"Fabric CLI not found: {raw!r}. Expected the shim at {local_bin / 'fab.cmd'} or on PATH."
    )


def _extract_error_details(payload: Any) -> tuple[str | None, str | None]:
    """Extract a short error code and message from an API error payload."""
    if not isinstance(payload, dict):
        return None, None
    err = payload.get("error")
    if isinstance(err, dict):
        code = err.get("code")
        message = err.get("message")
        pbi_error = err.get("pbi.error")
        if isinstance(pbi_error, dict):
            code = code or pbi_error.get("code")
        return (str(code) if code else None, str(message) if message else None)
    if isinstance(err, str):
        return None, err
    code = payload.get("code")
    message = payload.get("message")
    return (str(code) if code else None, str(message) if message else None)


class FabClient:
    """Small synchronous wrapper around ``fab api`` and ``fab export``."""

    def __init__(
        self,
        fab_cmd: str | None = None,
        *,
        timeout: float = DEFAULT_TIMEOUT,
        export_timeout: float = DEFAULT_EXPORT_TIMEOUT,
        max_retries: int = DEFAULT_MAX_RETRIES,
        backoff_base: float = DEFAULT_BACKOFF_BASE,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.fab_cmd = resolve_fab_cmd(fab_cmd)
        self.timeout = float(timeout)
        self.export_timeout = float(export_timeout)
        self.max_retries = max(0, int(max_retries))
        self.backoff_base = max(0.0, float(backoff_base))
        self._sleep = sleep

    # ------------------------------------------------------------------
    # Process helpers
    # ------------------------------------------------------------------

    def _run(self, args: list[str], *, timeout: float | None = None) -> tuple[int, str, str]:
        effective_timeout = self.timeout if timeout is None else timeout
        try:
            proc = subprocess.run(
                [self.fab_cmd, *args],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=effective_timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise FabTimeoutError(
                f"Fabric CLI timed out after {effective_timeout}s for: {' '.join(args)}"
            ) from exc
        except OSError as exc:
            raise FabClientError(f"Failed to launch Fabric CLI ({self.fab_cmd}): {exc}") from exc
        return proc.returncode, proc.stdout or "", proc.stderr or ""

    def _backoff(self, attempt: int) -> None:
        if self.backoff_base > 0:
            self._sleep(self.backoff_base * (2**attempt))

    # ------------------------------------------------------------------
    # REST API
    # ------------------------------------------------------------------

    def api(
        self,
        path: str,
        *,
        audience: str = "powerbi",
        method: str = "GET",
        body: Any | None = None,
        timeout: float | None = None,
    ) -> Any:
        """Invoke ``fab api`` and return the parsed ``text`` payload.

        Retries transient failures (timeouts, process errors, invalid JSON,
        HTTP 429 and 5xx) with exponential backoff. Non-retryable API errors
        are raised as typed exceptions.
        """
        if method.upper() != "GET":
            raise ValueError("pbimon FabricClient is strictly read-only (GET only)")
        args = ["api", "-A", audience]
        args.append(path)

        last_error: Exception | None = None
        attempts = self.max_retries + 1
        for attempt in range(attempts):
            try:
                return self._api_once(args, path)
            except (FabTimeoutError, FabParseError, FabCliError) as exc:
                last_error = exc
            except FabApiError as exc:
                if exc.status_code not in _RETRYABLE_STATUS_CODES:
                    raise
                last_error = exc
                if exc.status_code == 429 and attempt == attempts - 1:
                    raise FabRateLimitError(
                        str(exc), status_code=exc.status_code, path=exc.path, code=exc.code, payload=exc.payload
                    ) from exc

            if attempt < attempts - 1:
                self._backoff(attempt)
            elif isinstance(last_error, FabApiError):
                if last_error.status_code in _RETRYABLE_STATUS_CODES:
                    error_cls = FabRateLimitError if last_error.status_code == 429 else FabApiError
                    raise error_cls(
                        str(last_error),
                        status_code=last_error.status_code,
                        path=last_error.path,
                        code=last_error.code,
                        payload=last_error.payload,
                    ) from last_error

        assert last_error is not None
        raise last_error

    def _api_once(self, args: list[str], path: str) -> Any:
        returncode, stdout, stderr = self._run(args)
        if returncode != 0:
            message = (stderr or stdout or "").strip()
            raise FabCliError(
                f"Fabric CLI exited with code {returncode} for {path}: {message[:500]}",
                args=args,
                returncode=returncode,
                stdout=stdout,
                stderr=stderr,
            )

        cleaned = _ANSI_RE.sub("", stdout).strip()
        if not cleaned:
            raise FabParseError(
                f"Fabric CLI returned empty output for {path}", stdout=stdout, stderr=stderr
            )

        try:
            parsed = json.loads(cleaned)
        except ValueError:
            start = cleaned.find("{")
            parsed = None
            if start > 0:
                try:
                    parsed = json.loads(cleaned[start:])
                except ValueError:
                    parsed = None
            if parsed is None:
                raise FabParseError(
                    f"Fabric CLI returned invalid JSON for {path}", stdout=stdout, stderr=stderr
                )

        if not isinstance(parsed, dict) or "status_code" not in parsed:
            raise FabParseError(
                f"Fabric CLI returned unexpected JSON envelope for {path}", stdout=stdout, stderr=stderr
            )

        status_code = parsed.get("status_code")
        payload = parsed.get("text")
        if not isinstance(status_code, int):
            raise FabParseError(
                f"Fabric CLI returned non-integer status_code for {path}", stdout=stdout, stderr=stderr
            )

        if status_code >= 400:
            code, message = _extract_error_details(payload)
            detail = message or code or f"HTTP {status_code}"
            full_message = f"Fabric API error {status_code} for {path}: {detail}"
            exc_cls: type[FabApiError]
            if status_code in (401, 403):
                exc_cls = FabAuthError
            elif status_code == 404:
                exc_cls = FabNotFoundError
            elif status_code == 429:
                exc_cls = FabRateLimitError
            else:
                exc_cls = FabApiError
            raise exc_cls(
                full_message,
                status_code=status_code,
                path=path,
                code=code,
                payload=payload,
            )

        return payload

    # ------------------------------------------------------------------
    # Export
    # ------------------------------------------------------------------

    def export_item(
        self,
        item_path: str,
        out_dir: str | Path,
        *,
        fmt: str = "TMDL",
        timeout: float | None = None,
    ) -> Path:
        """Export one Fabric item definition to ``out_dir`` (read-only export)."""
        destination = Path(out_dir)
        destination.mkdir(parents=True, exist_ok=True)
        args = ["export", item_path, "-o", str(destination), "-f", "--format", fmt]
        timeout_value = self.export_timeout if timeout is None else timeout
        last_error: FabError | None = None
        attempts = min(self.max_retries, 2) + 1
        for attempt in range(attempts):
            try:
                returncode, stdout, stderr = self._run(args, timeout=timeout_value)
            except FabTimeoutError as exc:
                last_error = exc
            else:
                if returncode == 0:
                    return destination
                message = "\n".join(
                    part for part in ((stderr or "").strip(), (stdout or "").strip()) if part
                )
                last_error = FabCliError(
                    f"Fabric CLI export failed for {item_path} (exit {returncode}): {message[:1500]}",
                    args=args,
                    returncode=returncode,
                    stdout=stdout,
                    stderr=stderr,
                )
            if attempt < attempts - 1:
                self._backoff(attempt)
        assert last_error is not None
        raise last_error
