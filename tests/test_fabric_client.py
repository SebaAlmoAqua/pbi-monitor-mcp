"""Tests for pbimon.fabric.client."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from pbi_monitor_reader.fabric.client import (
    FabApiError,
    FabAuthError,
    FabClient,
    FabClientError,
    FabCliError,
    FabNotFoundError,
    FabParseError,
    FabRateLimitError,
    FabTimeoutError,
    resolve_fab_cmd,
)


def _make_client(monkeypatch, tmp_path, runner=None):
    fake = tmp_path / ("fab.cmd" if sys.platform == "win32" else "fab")
    fake.write_text("@echo off\n" if sys.platform == "win32" else "#!/bin/sh\n", encoding="ascii")
    sleeps: list[float] = []
    client = FabClient(str(fake), max_retries=3, backoff_base=0.5, sleep=sleeps.append)
    if runner is not None:
        monkeypatch.setattr(client, "_run", runner)
    return client, sleeps


def test_resolve_fab_cmd_uses_existing_path(tmp_path):
    fake = tmp_path / ("fab.cmd" if sys.platform == "win32" else "fab")
    fake.write_text("x", encoding="ascii")
    assert resolve_fab_cmd(str(fake)) == str(fake)


def test_resolve_fab_cmd_missing_raises(tmp_path):
    with pytest.raises(FabClientError):
        resolve_fab_cmd(str(tmp_path / "does-not-exist-fab"))


def test_api_success_returns_text_and_passes_args(monkeypatch, tmp_path):
    seen: list[list[str]] = []

    def runner(args, timeout=None):
        seen.append(list(args))
        return 0, json.dumps({"status_code": 200, "text": {"value": [1, 2]}}), ""

    client, _ = _make_client(monkeypatch, tmp_path, runner)
    result = client.api("/groups/g1/datasets?$top=2", audience="powerbi")
    assert result == {"value": [1, 2]}
    assert seen[0][0] == "api"
    assert "-A" in seen[0] and "powerbi" in seen[0]
    assert seen[0][-1] == "/groups/g1/datasets?$top=2"


def test_api_rejects_non_get_methods(monkeypatch, tmp_path):
    seen: list[list[str]] = []

    def runner(args, timeout=None):
        seen.append(list(args))
        return 0, json.dumps({"status_code": 200, "text": {}}), ""

    client, _ = _make_client(monkeypatch, tmp_path, runner)
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        with pytest.raises(ValueError, match="strictly read-only"):
            client.api("/groups", method=method)
    assert seen == []


def test_api_maps_404_and_403(monkeypatch, tmp_path):
    not_found = json.dumps(
        {"status_code": 404, "text": {"error": {"code": "PowerBIEntityNotFound", "message": "missing"}}}
    )
    client, sleeps = _make_client(monkeypatch, tmp_path, lambda args, timeout=None: (0, not_found, ""))
    with pytest.raises(FabNotFoundError) as exc_info:
        client.api("/missing")
    assert exc_info.value.status_code == 404
    assert exc_info.value.code == "PowerBIEntityNotFound"
    assert sleeps == []

    forbidden = json.dumps({"status_code": 403, "text": {"error": {"code": "Forbidden", "message": "no"}}})
    client2, _ = _make_client(monkeypatch, tmp_path, lambda args, timeout=None: (0, forbidden, ""))
    with pytest.raises(FabAuthError):
        client2.api("/forbidden")


def test_api_retries_429_then_succeeds(monkeypatch, tmp_path):
    responses = [
        (0, json.dumps({"status_code": 429, "text": {"error": {"code": "TooManyRequests"}}}), ""),
        (0, json.dumps({"status_code": 200, "text": {"ok": True}}), ""),
    ]

    def runner(args, timeout=None):
        return responses.pop(0)

    client, sleeps = _make_client(monkeypatch, tmp_path, runner)
    assert client.api("/groups") == {"ok": True}
    assert sleeps == [0.5]


def test_api_raises_rate_limit_after_retries(monkeypatch, tmp_path):
    response = (0, json.dumps({"status_code": 429, "text": {"error": {"code": "TooManyRequests"}}}), "")
    calls = {"n": 0}

    def runner(args, timeout=None):
        calls["n"] += 1
        return response

    client, sleeps = _make_client(monkeypatch, tmp_path, runner)
    with pytest.raises(FabRateLimitError):
        client.api("/groups")
    assert calls["n"] == 4
    assert sleeps == [0.5, 1.0, 2.0]


def test_api_retries_5xx_then_raises(monkeypatch, tmp_path):
    response = (0, json.dumps({"status_code": 503, "text": {"error": {"code": "Unavailable"}}}), "")
    client, sleeps = _make_client(monkeypatch, tmp_path, lambda args, timeout=None: response)
    with pytest.raises(FabApiError) as exc_info:
        client.api("/groups")
    assert exc_info.value.status_code == 503
    assert len(sleeps) == 3


def test_api_invalid_json_and_cli_errors(monkeypatch, tmp_path):
    client, _ = _make_client(monkeypatch, tmp_path, lambda args, timeout=None: (0, "not json", ""))
    client.max_retries = 0
    with pytest.raises(FabParseError):
        client.api("/groups")

    client2, _ = _make_client(monkeypatch, tmp_path, lambda args, timeout=None: (1, "", "boom"))
    client2.max_retries = 0
    with pytest.raises(FabCliError) as exc_info:
        client2.api("/groups")
    assert exc_info.value.returncode == 1


def test_api_timeout_raises(monkeypatch, tmp_path):
    def runner(args, timeout=None):
        raise FabTimeoutError("timeout")

    client, _ = _make_client(monkeypatch, tmp_path, runner)
    client.max_retries = 0
    with pytest.raises(FabTimeoutError):
        client.api("/groups")


def test_export_item_creates_dir_and_runs_expected_args(monkeypatch, tmp_path):
    seen: list[list[str]] = []

    def runner(args, timeout=None):
        seen.append(list(args))
        return 0, "exported", "warning about sensitivity label"

    client, _ = _make_client(monkeypatch, tmp_path, runner)
    out = tmp_path / "exports"
    result = client.export_item("WS.Workspace/Model.SemanticModel", out)
    assert result == out
    assert out.is_dir()
    assert seen[0][:2] == ["export", "WS.Workspace/Model.SemanticModel"]
    assert "--format" in seen[0] and "TMDL" in seen[0]
    assert "-f" in seen[0]


def test_export_item_nonzero_raises(monkeypatch, tmp_path):
    client, _ = _make_client(
        monkeypatch, tmp_path, lambda args, timeout=None: (1, "", "[NotFound] missing")
    )
    with pytest.raises(FabCliError):
        client.export_item("WS.Workspace/Model.SemanticModel", tmp_path / "exports")
