#!/usr/bin/env python3
"""memory-backfill.py — import Hermes's existing built-in memories into garvis (factory-83b).

Usage (operator, main checkout, factory venv python):
    memory-backfill.py run --dry-run          # counts only; writes nothing anywhere
    memory-backfill.py run [--sample N]       # export + backup, import, verify, report
    memory-backfill.py run --snapshot FILE    # import an existing export snapshot
    memory-backfill.py rollback [--dry-run]   # remove ONLY source=hermes-backfill entries

Paths (flags win over env):
    --hermes-home  $HERMES_HOME or ~/.hermes            (read-only)
    --kb-root      $GARVIS_KB_ROOT or ~/code/garvis-memory
    --flags-path   $GARVIS_FLAGS_PATH or config/factory-flags.yaml
    --state-dir    <repo>/state/memory  (exports/, backfill-report.json; gitignored)

Built-in MEMORY.md / USER.md are never modified. Output is counts / filenames only.
Exit: 0 ok, 1 error, 2 verification failed (recall miss or source files changed).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from factory.memory import hermes_backfill as hb  # noqa: E402

ENGINE = "hermes"


def _paths(args: argparse.Namespace) -> argparse.Namespace:
    args.hermes_home = Path(args.hermes_home or hb.default_hermes_home()).expanduser()
    args.kb_root = args.kb_root or os.environ.get("GARVIS_KB_ROOT") or str(Path.home() / "code" / "garvis-memory")
    args.flags_path = (args.flags_path or os.environ.get("GARVIS_FLAGS_PATH")
                       or str(REPO / "config" / "factory-flags.yaml"))
    args.state_dir = Path(args.state_dir or REPO / "state" / "memory")
    return args


def _server(args: argparse.Namespace):
    from factory.kb.server import KBServer
    return KBServer(kb_root=args.kb_root, engine=ENGINE, flags_path=args.flags_path)


def _print(obj) -> None:
    print(json.dumps(obj, indent=2, sort_keys=True))


def cmd_run(args: argparse.Namespace) -> int:
    server = _server(args)
    sources = hb.discover_sources(args.hermes_home)
    before = hb.source_hashes(sources)

    if args.dry_run:
        if args.snapshot:
            snapshot = hb.load_snapshot(Path(args.snapshot))
        else:
            entries, _ = hb.collect_entries(sources)
            snapshot = {"version": hb.SNAPSHOT_VERSION, "export_id": "dry-run", "entries": entries}
        result = hb.import_snapshot(server, snapshot, dry_run=True)
        _print({"dry_run": True, "counts": result["counts"], "refused": result["refused"]})
        return 0

    if args.snapshot:
        snap_path = Path(args.snapshot)
        snapshot = hb.load_snapshot(snap_path)
    else:
        snap_path, snapshot = hb.export_snapshot(args.hermes_home, args.state_dir / "exports")

    result = hb.import_snapshot(server, snapshot)

    from factory.memory.provider import MemoryProvider
    core = MemoryProvider(kb_root=args.kb_root, flags_path=args.flags_path, engine=ENGINE)
    recall = hb.verify_recall(core.on_turn, server, result["imported"], sample=args.sample)

    after = hb.source_hashes(sources)
    untouched = before == after
    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "export_id": snapshot.get("export_id"),
        "snapshot": str(snap_path),
        "backups": [{k: b[k] for k in ("store", "backup", "sha256")} for b in snapshot.get("backups", [])],
        "kb_root": str(server.root),
        "source": hb.SOURCE,
        "counts": result["counts"],
        "by_store": result["by_store"],
        "refused": result["refused"],
        "errors": result["errors"],
        "imported": [{"memory_type": r["memory_type"], "filename": r["filename"]} for r in result["imported"]],
        "recall": recall,
        "builtin_stores_untouched": untouched,
    }
    path = hb.write_report(args.state_dir / "backfill-report.json", report)
    _print({"report": str(path), "counts": result["counts"], "refused": result["refused"],
            "recall": {k: recall[k] for k in ("sampled", "hits", "ok")},
            "builtin_stores_untouched": untouched})
    if result["counts"]["errors"]:
        return 1
    return 0 if (recall["ok"] and untouched) else 2


def cmd_rollback(args: argparse.Namespace) -> int:
    result = hb.rollback(_server(args), dry_run=args.dry_run)
    _print({"status": result["status"], "count": len(result["removed"]), "removed": result["removed"]})
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--hermes-home")
    ap.add_argument("--kb-root")
    ap.add_argument("--flags-path")
    ap.add_argument("--state-dir")
    sub = ap.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("run", help="export, import, verify, report")
    run.add_argument("--dry-run", action="store_true", help="print counts only; write nothing")
    run.add_argument("--snapshot", help="import this export snapshot instead of exporting now")
    run.add_argument("--sample", type=int, default=5, help="imported entries to recall-check (default 5)")
    rb = sub.add_parser("rollback", help="remove only source=hermes-backfill entries")
    rb.add_argument("--dry-run", action="store_true", help="list what would be removed")
    args = _paths(ap.parse_args(argv))
    try:
        return cmd_run(args) if args.cmd == "run" else cmd_rollback(args)
    except Exception as exc:  # no content in messages: KB/flag/path errors only
        print(f"memory-backfill: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
