"""Command line for the pilot build, inspection and search workflows."""

from __future__ import annotations

import argparse
import importlib.metadata
import json
import shutil
import sqlite3
import sys
from typing import Any

from .build import build_pilot, inspect_index
from .contracts import record_to_dict
from .index_package import inspect_installed, install_index
from .search import search_api


def _fts5_available() -> bool:
    try:
        with sqlite3.connect(":memory:") as connection:
            connection.execute("CREATE VIRTUAL TABLE fts_probe USING fts5(text)")
            connection.execute("INSERT INTO fts_probe(text) VALUES ('probe')")
            return connection.execute("SELECT count(*) FROM fts_probe WHERE fts_probe MATCH 'probe'").fetchone()[0] == 1
    except sqlite3.Error:
        return False


def doctor() -> int:
    """Report local prerequisites without walking user or project directories."""
    try:
        sdk = importlib.metadata.version("mcp")
        sdk_status, sdk_available = f"available ({sdk})", True
    except importlib.metadata.PackageNotFoundError:
        sdk_status, sdk_available = "missing", False
    fts5_available = _fts5_available()
    print(f"Python: {sys.version.split()[0]}")
    print(f"MCP SDK: {sdk_status}")
    print(f"SQLite FTS5: {'available' if fts5_available else 'unavailable'}")
    for tool in ("clang", "doxygen", "cmake", "c++"):
        print(f"Optional {tool}: {shutil.which(tool) or 'not found on PATH'}")
    return 0 if sdk_available and fts5_available else 1


def _hit_dict(hit: Any) -> dict[str, object]:
    entity = record_to_dict(hit.entity)
    entity["display_text"] = entity["display_text"][:1200]
    entity["qualified_name"] = entity["qualified_name"][:512]
    entity["canonical_key"] = entity["canonical_key"][:1024]
    if entity["signature"] is not None:
        entity["signature"] = entity["signature"][:1000]
    return {
        "entity": entity,
        "score": hit.score,
        "matched_by": list(hit.matched_by),
        "evidence": [record_to_dict(item) for item in hit.evidence],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="mcp-dealii")
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("doctor", help="report runtime and optional tool availability")
    build = subparsers.add_parser("build", help="build and atomically activate a local index")
    build.add_argument("--profile", choices=("pilot",), required=True)
    build.add_argument("--input", required=True)
    build.add_argument("--snapshot", required=True)
    build.add_argument("--output", required=True)
    inspect = subparsers.add_parser("inspect", help="validate and summarize an index")
    inspect.add_argument("--index", required=True)
    search = subparsers.add_parser("search", help="search a read-only index")
    search.add_argument("--index", required=True)
    search.add_argument("--query", required=True)
    search.add_argument("--limit", type=int, default=10)
    search.add_argument("--json", action="store_true", dest="as_json")
    index = subparsers.add_parser("index", help="install or inspect a local published index")
    index_commands = index.add_subparsers(dest="index_command", required=True)
    install = index_commands.add_parser("install", help="install an explicitly pinned index release")
    install.add_argument("--tag", required=True)
    install.add_argument("--manifest-sha256", required=True)
    install.add_argument("--offline-dir", help="read release assets from a local directory")
    install.add_argument("--data-dir", help="local reader data directory")
    index_inspect = index_commands.add_parser("inspect", help="validate and report the active local index")
    index_inspect.add_argument("--data-dir", help="local reader data directory")
    args = parser.parse_args(argv)
    if args.command == "doctor":
        return doctor()
    try:
        if args.command == "build":
            result = build_pilot(args.input, args.snapshot, args.output)
            print(json.dumps(result, sort_keys=True, ensure_ascii=False))
        elif args.command == "inspect":
            result = inspect_index(args.index)
            print(json.dumps(result, sort_keys=True, ensure_ascii=False))
        elif args.command == "search":
            hits = search_api(args.query, limit=args.limit, index=args.index)
            result = {"query": args.query, "count": len(hits), "results": [_hit_dict(hit) for hit in hits]}
            if args.as_json:
                print(json.dumps(result, sort_keys=True, ensure_ascii=False))
            else:
                for position, hit in enumerate(hits, 1):
                    print(f"{position}. {hit.entity.qualified_name} [{', '.join(hit.matched_by)}]")
                    if hit.entity.signature:
                        print(f"   {hit.entity.signature}")
                    for evidence in hit.evidence[:3]:
                        pointer = evidence.json_pointer or ""
                        line = f":{evidence.start_line}-{evidence.end_line}" if evidence.start_line else ""
                        locator = evidence.path or evidence.artifact_key or evidence.source
                        print(f"   {evidence.producer}@{evidence.revision}: {locator}{line}{pointer} ({evidence.extraction_method})")
        elif args.command == "index" and args.index_command == "install":
            result = install_index(
                args.tag,
                args.manifest_sha256,
                offline_dir=args.offline_dir,
                data_dir=args.data_dir,
            )
            print(json.dumps(result, sort_keys=True, ensure_ascii=False))
        elif args.command == "index" and args.index_command == "inspect":
            print(json.dumps(inspect_installed(args.data_dir), sort_keys=True, ensure_ascii=False))
        return 0
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        print(f"mcp-dealii: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
