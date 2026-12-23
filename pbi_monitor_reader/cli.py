"""Minimal standalone argparse CLI for the PBI Monitor MCP tools.

Stdlib-only at import time: neither ``mcp`` nor ``pbi_monitor_reader.server``
is imported until a subcommand that actually needs the server runtime runs.
This mirrors the ``synapse_reader.cli`` contract (``reader.cli/v1`` /
``reader.doctor/v1``) so one ``pbi-monitor`` binary serves both agents and
operators (``run`` / ``status`` / ``incidents`` passthrough).
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import importlib.util
import io
import json
import os
import pathlib
import platform
import shutil
import sys
import tempfile

_POLICY_ERRORS = frozenset(
    {
        "live_probes_disabled",
        "write_probe_disabled",
        "memory_write_disabled",
        "demo_read_only",
    }
)
_ROW_KEYS = (
    "items",
    "events",
    "records",
    "rows",
    "nodes",
    "edges",
    "materials",
    "columns",
    "cases",
    "datasets",
    "checks",
    "routes",
    "tables",
    "workspaces",
    "results",
)
_OPERATOR_COMMANDS = frozenset({"run", "status", "incidents"})


def reconfigure_stdio() -> None:
    """Best-effort UTF-8 stdio on Windows without breaking replaced streams."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if not callable(reconfigure):
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            pass


def _write(text: str) -> None:
    if not text:
        text = "\n"
    elif not text.endswith("\n"):
        text += "\n"
    sys.stdout.write(text)


def _rows_for(payload: object) -> list[dict] | None:
    if not isinstance(payload, dict):
        return None
    for key in _ROW_KEYS:
        value = payload.get(key)
        if isinstance(value, list) and all(
            isinstance(item, dict) for item in value
        ):
            return value
    return None


def _cell(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (dict, list)):
        return json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
    return str(value)


def _tabular_rows(payload: object) -> list[dict]:
    rows = _rows_for(payload)
    if rows is not None:
        return rows
    if isinstance(payload, list):
        if all(isinstance(item, dict) for item in payload):
            return list(payload)
        return [{"value": _cell(item)} for item in payload]
    if isinstance(payload, dict):
        return [payload]
    return [{"value": _cell(payload)}]


def _headers_for(rows: list[dict]) -> list[str]:
    headers: list[str] = []
    seen: set[str] = set()
    for row in rows:
        for key in row:
            name = str(key)
            if name not in seen:
                seen.add(name)
                headers.append(name)
    return headers


def _render_jsonl(payload: object) -> str:
    rows = _rows_for(payload)
    if rows is None:
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return "\n".join(
        json.dumps(row, ensure_ascii=False, separators=(",", ":"))
        for row in rows
    )


def _render_csv(payload: object) -> str:
    rows = _tabular_rows(payload)
    headers = _headers_for(rows)
    if not rows or not headers:
        return ""
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(headers)
    for row in rows:
        writer.writerow([_cell(row.get(key)) for key in headers])
    return buffer.getvalue().rstrip("\n")


def _render_table(payload: object) -> str:
    rows = _tabular_rows(payload)
    headers = _headers_for(rows)
    if not rows or not headers:
        return ""
    matrix = [headers] + [
        [_cell(row.get(key)) for key in headers] for row in rows
    ]
    widths = [
        max(len(row[index]) for row in matrix)
        for index in range(len(headers))
    ]

    def render(row: list[str]) -> str:
        return "  ".join(
            value.ljust(widths[index]) for index, value in enumerate(row)
        ).rstrip()

    lines = [render(headers), render(["-" * width for width in widths])]
    lines.extend(render(row) for row in matrix[1:])
    return "\n".join(lines)


def format_payload(
    payload: object, fmt: str = "json", *, compact: bool = False
) -> str:
    """Render a tool payload as JSON, JSONL, CSV, or fixed-width text."""
    if fmt == "jsonl":
        return _render_jsonl(payload)
    if fmt == "csv":
        return _render_csv(payload)
    if fmt == "table":
        return _render_table(payload)
    if compact:
        return json.dumps(
            payload, ensure_ascii=False, separators=(",", ":")
        )
    return json.dumps(payload, ensure_ascii=False, indent=2)


def _emit_error(code: str, detail: str, *, compact: bool = False) -> None:
    payload = {"error": code, "detail": detail}
    _write(format_payload(payload, "json", compact=compact))


def _describe_payload() -> dict:
    from . import __version__
    from .tool_meta import TOOL_ANNOTATIONS

    commands = []
    for name, annotations in TOOL_ANNOTATIONS.items():
        alias = name[len("pbi_"):] if name.startswith("pbi_") else name
        commands.append(
            {
                "name": name,
                "alias": alias,
                "annotations": dict(annotations),
            }
        )
    return {
        "schema": "reader.cli/v1",
        "tool": "pbi-monitor",
        "version": __version__,
        "commands": commands,
    }


def _store_state(
    env_names: tuple[str, ...], resolver, *, writable: bool = False
) -> dict[str, bool]:
    configured = any(
        isinstance(os.environ.get(name), str) and bool(os.environ[name].strip())
        for name in env_names
    )
    path = None
    try:
        path = resolver()
    except Exception:
        path = None
    present = False
    readable = False
    if path is not None:
        try:
            present = bool(path.exists())
            readable = bool(present and os.access(path, os.R_OK))
        except (OSError, ValueError):
            present = False
            readable = False
    state = {
        "configured": configured,
        "present": present,
        "readable": readable,
    }
    if writable:
        can_write = False
        if path is not None and present:
            try:
                can_write = bool(os.access(path, os.W_OK))
            except (OSError, ValueError):
                can_write = False
        state["writable"] = can_write
    return state


def _spec_exists(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def _fab_available() -> bool:
    try:
        from .config import Config

        fab_cmd = Config.load().fab_cmd
    except Exception:
        return False
    if not fab_cmd:
        return False
    try:
        return shutil.which(str(fab_cmd)) is not None
    except (OSError, ValueError):
        return False


def _doctor_payload(demo: bool) -> dict:
    from . import __version__
    from .config import Config
    from .contracts import (
        explicit_switch,
        live_probes_allowed,
        memory_write_allowed,
    )
    from .incident_memory import graph_db_path, memory_db_path

    gates = {
        "PBI_LIVE_PROBES": live_probes_allowed(),
        "PBI_WRITE_PROBE": explicit_switch(None, "PBI_WRITE_PROBE"),
        "PBI_MEMORY_WRITE": memory_write_allowed(),
    }
    stores = {
        "inventory": _store_state(
            ("PBIMON_INVENTORY_PATH", "PBI_MONITOR_HOME", "PBIMON_ROOT"),
            lambda: Config.load().inventory_path,
        ),
        "graph": _store_state(
            ("PBI_GRAPH_DB", "PBI_MONITOR_HOME", "PBIMON_ROOT"),
            graph_db_path,
        ),
        "memory": _store_state(
            ("PBI_MEMORY_DB", "PBIMON_DB_PATH", "PBI_MONITOR_HOME", "PBIMON_ROOT"),
            memory_db_path,
            writable=True,
        ),
        "playbook": _store_state(
            ("PBI_MEMORY_DB", "PBIMON_DB_PATH", "PBI_MONITOR_HOME", "PBIMON_ROOT"),
            memory_db_path,
            writable=True,
        ),
    }
    if demo:
        mode = "demo"
    elif gates["PBI_LIVE_PROBES"] and stores["inventory"]["present"]:
        mode = "live"
    elif stores["inventory"]["present"]:
        mode = "cached"
    else:
        mode = "unconfigured"
    python_ok = sys.version_info >= (3, 11)
    ok = python_ok and mode != "unconfigured"
    dependencies = {
        "mcp": _spec_exists("mcp"),
        "pyodbc": _spec_exists("pyodbc"),
        "openpyxl": _spec_exists("openpyxl"),
        "fab": _fab_available(),
    }
    checks = [
        {"name": "python_3_11_or_newer", "ok": python_ok},
        {"name": "mode_configured", "ok": mode != "unconfigured"},
        {"name": "mcp_installed", "ok": dependencies["mcp"]},
    ]
    return {
        "schema": "reader.doctor/v1",
        "tool": "pbi-monitor",
        "version": __version__,
        "python": platform.python_version(),
        "platform": f"{platform.system()} {platform.release()}".strip(),
        "mode": mode,
        "ok": ok,
        "gates": gates,
        "stores": stores,
        "dependencies": dependencies,
        "checks": checks,
    }


def _read_input_file(path: str) -> str:
    if path == "-":
        buffer = getattr(sys.stdin, "buffer", None)
        if buffer is not None:
            return buffer.read().decode("utf-8")
        return sys.stdin.read()
    return pathlib.Path(path).read_text(encoding="utf-8")


def _run_doctor(args: argparse.Namespace) -> int:
    payload = _doctor_payload(bool(args.demo))
    _write(format_payload(payload, args.format, compact=args.compact))
    return 0 if payload.get("ok") else 1


def _resolve_tool_name(name: str) -> str | None:
    from .tool_meta import TOOL_ANNOTATIONS

    if name in TOOL_ANNOTATIONS:
        return name
    candidate = f"pbi_{name}"
    if candidate in TOOL_ANNOTATIONS:
        return candidate
    return None


def _parse_scalar(value: str) -> object:
    text = value.strip()
    if text == "":
        return ""
    try:
        return json.loads(text)
    except ValueError:
        return value


def _parse_call_arguments(
    args: argparse.Namespace,
) -> tuple[dict | None, str | None]:
    if args.arguments is not None:
        try:
            parsed = json.loads(args.arguments)
        except ValueError:
            return None, "arguments must be valid JSON"
        if not isinstance(parsed, dict):
            return None, "arguments JSON must be an object"
        return parsed, None
    if args.arguments_file is not None:
        try:
            text = _read_input_file(args.arguments_file)
        except (OSError, UnicodeError):
            return None, "arguments file could not be read as UTF-8 text"
        try:
            parsed = json.loads(text)
        except ValueError:
            return None, "arguments file must contain valid JSON"
        if not isinstance(parsed, dict):
            return None, "arguments JSON must be an object"
        return parsed, None
    if args.arg:
        result: dict[str, object] = {}
        for item in args.arg:
            if "=" not in item:
                return None, "--arg must use KEY=VALUE syntax"
            key, value = item.split("=", 1)
            key = key.strip()
            if not key:
                return None, "--arg requires a non-empty key"
            result[key] = _parse_scalar(value)
        return result, None
    return {}, None


def _payload_error_code(payload: object) -> str | None:
    if not isinstance(payload, dict):
        return None
    error = payload.get("error")
    if isinstance(error, str) and error:
        return error
    if isinstance(error, dict):
        code = error.get("code")
        if isinstance(code, str) and code:
            return code
    return None


def _exit_code_for(payload: object, is_error: bool) -> int:
    code = _payload_error_code(payload)
    if code is not None:
        if code in _POLICY_ERRORS:
            return 3
        if code.startswith("invalid_"):
            return 2
        return 1
    if is_error or (isinstance(payload, dict) and "error" in payload):
        return 1
    return 0


def _run_call(args: argparse.Namespace) -> int:
    resolved = _resolve_tool_name(args.tool_name)
    if resolved is None:
        _emit_error(
            "invalid_tool",
            f"unknown tool: {args.tool_name}",
            compact=args.compact,
        )
        return 2
    parsed_args, detail = _parse_call_arguments(args)
    if parsed_args is None:
        _emit_error(
            "invalid_arguments",
            detail or "arguments must be a JSON object",
            compact=args.compact,
        )
        return 2
    # The adapter calls this value a "selector"; accept it as an alias for
    # the MCP ``dataset`` parameter on the two dataset-targeted tools.
    if resolved in {"pbi_dataset_360", "pbi_probe_dataset"} and (
        "selector" in parsed_args
    ):
        selector = parsed_args.pop("selector")
        parsed_args.setdefault("dataset", selector)
    try:
        # ponytail: lazy server dispatch avoids duplicating 16 handlers and keeps CLI/MCP 100% in sync; extract service layer only if startup budget requires it
        from .server import build_server

        result = None
        if args.demo:
            from .demo import build_demo_adapter

            with tempfile.TemporaryDirectory(
                prefix="pbi-monitor-demo-"
            ) as tmp_dir:
                adapter = build_demo_adapter(pathlib.Path(tmp_dir))
                server = build_server(adapter=adapter)
                result = asyncio.run(server.call_tool(resolved, parsed_args))
                payload = json.loads(result.content[0].text)
        else:
            server = build_server()
            result = asyncio.run(server.call_tool(resolved, parsed_args))
            payload = json.loads(result.content[0].text)
    except Exception:
        print("error: unexpected internal error", file=sys.stderr)
        return 4
    _write(format_payload(payload, args.format, compact=args.compact))
    return _exit_code_for(payload, bool(getattr(result, "is_error", False)))


def _run_pbip(args: argparse.Namespace) -> int:
    from .pbip import analyze_pbip, diff_pbip_dirs

    if args.action == "analyze":
        payload = analyze_pbip(args.root)
    else:
        if not args.definitions:
            _emit_error(
                "invalid_arguments",
                "pbip diff requires <definitions_dir>",
                compact=args.compact,
            )
            return 2
        payload = diff_pbip_dirs(args.root, args.definitions)
    _write(format_payload(payload, args.format, compact=args.compact))
    return 0


def _build_parser() -> argparse.ArgumentParser:
    from . import __version__

    parser = argparse.ArgumentParser(
        prog="pbi-monitor",
        description=(
            "Standalone CLI for the PBI Monitor MCP catalog, knowledge "
            "graph, and incident-memory tools."
        ),
        epilog=(
            "Operator commands run, status, and incidents are forwarded "
            "to the pbimon monitor CLI."
        ),
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"pbi-monitor-reader {__version__}",
    )
    parser.add_argument(
        "--demo",
        action="store_true",
        help="use the deterministic synthetic offline demo catalog",
    )
    parser.add_argument(
        "--format",
        choices=("json", "jsonl", "table", "csv"),
        default="json",
        help="output format (default: json)",
    )
    parser.add_argument(
        "--compact",
        action="store_true",
        help="emit compact JSON when --format json",
    )
    parser.add_argument(
        "--describe",
        action="store_true",
        help="print the CLI and tool catalog as JSON without importing MCP",
    )
    subparsers = parser.add_subparsers(dest="command")

    subparsers.add_parser(
        "doctor",
        help="report local configuration diagnostics without network access",
    )

    kg_build = subparsers.add_parser(
        "kg-build",
        help="delegate to pbi_monitor_reader.kg_build for local graph snapshots",
    )
    kg_build.add_argument(
        "remainder",
        nargs=argparse.REMAINDER,
        help="arguments forwarded to pbi_monitor_reader.kg_build.main",
    )

    pbip = subparsers.add_parser(
        "pbip",
        help="analyze a local .pbip project and diff it against exported model definitions",
    )
    pbip.add_argument("action", choices=("analyze", "diff"))
    pbip.add_argument("root", help="local .pbip folder")
    pbip.add_argument(
        "definitions",
        nargs="?",
        default=None,
        help="exported definitions folder (required for diff)",
    )

    call = subparsers.add_parser(
        "call",
        help="invoke one validated MCP tool and print its payload",
    )
    call.add_argument("tool_name", help="full tool name or prefix-stripped alias")
    source = call.add_mutually_exclusive_group()
    source.add_argument(
        "--arguments",
        default=None,
        help="tool arguments as a JSON object string",
    )
    source.add_argument(
        "--arguments-file",
        default=None,
        help="path to a UTF-8 JSON arguments file, or - for stdin",
    )
    source.add_argument(
        "--arg",
        action="append",
        default=None,
        metavar="KEY=VALUE",
        help="single tool argument; repeatable, value parsed as JSON or text",
    )
    return parser


def _first_command_index(tokens: list[str]) -> int | None:
    """Index of the first non-global token, skipping known global flags."""
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token == "--format":
            if index + 1 >= len(tokens):
                return None
            index += 2
            continue
        if token.startswith("--format="):
            index += 1
            continue
        if token in ("--demo", "--compact", "--describe"):
            index += 1
            continue
        if token.startswith("-"):
            return None
        return index
    return None


def _run_operator(remainder: list[str]) -> int:
    from .__main__ import main as operator_main

    try:
        return int(operator_main(remainder) or 0)
    except SystemExit as exc:
        code = exc.code
        return code if isinstance(code, int) else 2


def main(argv: list[str] | None = None) -> int:
    reconfigure_stdio()
    tokens = list(sys.argv[1:] if argv is None else argv)
    kg_remainder: list[str] | None = None
    parse_tokens = tokens
    first = _first_command_index(tokens)
    if first is not None:
        command_token = tokens[first]
        if command_token in _OPERATOR_COMMANDS and "--describe" not in tokens[:first]:
            return _run_operator(tokens[first:])
        if command_token == "kg-build":
            parse_tokens, kg_remainder = tokens[: first + 1], tokens[first + 1 :]
    parser = _build_parser()
    try:
        args = parser.parse_args(parse_tokens)
    except SystemExit as exc:
        code = exc.code
        return code if isinstance(code, int) else 2
    if args.describe:
        payload = _describe_payload()
        _write(format_payload(payload, "json", compact=args.compact))
        return 0
    if args.command is None:
        parser.print_help()
        return 2
    if args.command == "doctor":
        return _run_doctor(args)
    if args.command == "kg-build":
        from .kg_build import main as kg_build_main

        remainder = kg_remainder if kg_remainder is not None else args.remainder
        try:
            return int(kg_build_main(remainder) or 0)
        except SystemExit as exc:
            code = exc.code
            return code if isinstance(code, int) else 2
    if args.command == "call":
        return _run_call(args)
    if args.command == "pbip":
        return _run_pbip(args)
    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
