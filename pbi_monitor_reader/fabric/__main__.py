"""CLI entry point: ``python -m pbimon.fabric collect``."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from .client import FabClient, FabError
from .collector import DEFAULT_ACCOUNT, DEFAULT_TOP, collect_inventory, summarize_inventory

from ..config import Config


def _default_out() -> Path:
    return Config.load().inventory_path


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pbimon.fabric",
        description="Read-only Power BI / Fabric inventory collector",
    )
    sub = parser.add_subparsers(dest="command")
    collect = sub.add_parser("collect", help="Collect Fabric inventory JSON")
    collect.add_argument("--workspace", help="Limit collection to one workspace name or id")
    collect.add_argument("--out", help="Output inventory JSON path (default: state/fabric_inventory.json)")
    collect.add_argument(
        "--definitions-dir",
        help="Definition export directory (default: <out directory>/definitions)",
    )
    collect.add_argument(
        "--top",
        type=int,
        default=DEFAULT_TOP,
        help=f"Refresh history entries per dataset (default: {DEFAULT_TOP})",
    )
    collect.add_argument(
        "--skip-definitions",
        action="store_true",
        help="Skip SemanticModel definition exports and source parsing",
    )
    collect.add_argument(
        "--account",
        default=os.environ.get("PBIMON_ACCOUNT") or DEFAULT_ACCOUNT,
        help="Account label stored in the inventory",
    )
    collect.add_argument(
        "--fab-cmd",
        default=os.environ.get("PBIMON_FAB_CMD"),
        help="Path/name of the Fabric CLI shim (default: fab.cmd on Windows)",
    )
    return parser


def _write_json_atomic(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def run_collect(args: argparse.Namespace, *, client: Any | None = None) -> int:
    out_path = Path(args.out).expanduser() if args.out else _default_out()
    if not out_path.is_absolute():
        out_path = (Path.cwd() / out_path).resolve()
    if args.definitions_dir:
        definitions_dir = Path(args.definitions_dir).expanduser()
        if not definitions_dir.is_absolute():
            definitions_dir = (Path.cwd() / definitions_dir).resolve()
    else:
        definitions_dir = out_path.parent / "definitions"

    try:
        fab_client = client if client is not None else FabClient(args.fab_cmd)
        inventory = collect_inventory(
            fab_client,
            workspace=args.workspace,
            top=args.top,
            skip_definitions=bool(args.skip_definitions),
            definitions_dir=definitions_dir,
            account=args.account,
        )
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    except FabError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    _write_json_atomic(out_path, inventory)
    summary = summarize_inventory(inventory)
    print(f"Wrote {out_path}")
    print(
        f"workspaces={summary['workspaces']} datasets={summary['datasets']} "
        f"failed={summary['failed']} no_history={summary['no_history']} "
        f"sources={summary['sources']} by_kind={summary['by_kind']}"
    )
    return 0


def reconfigure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def main(argv: list[str] | None = None) -> int:
    reconfigure_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "collect":
        return run_collect(args)
    parser.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
