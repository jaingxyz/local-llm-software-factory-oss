#!/usr/bin/env python3
"""Decide whether factory-report.sh should ping the maintainer (factory-57).

The classifier lives in the repo at factory/autonomy_policy.py (single source
of truth); this CLI only locates the repo and imports it. Lookup order:
$FACTORY_REPO, this script's ../.. (when run from ops/hermes), then
~/code/local-llm-software-factory. If the classifier cannot be imported the
CLI exits 3 and factory-report.sh pings (fails open on notifications).

Usage:
    factory-autonomy-notify.py decide <card> <event> <summary...>
    factory-autonomy-notify.py dry-run-log [report-sent.log]
"""
from __future__ import annotations

import json
import os
import sys


def _load_policy():
    here = os.path.dirname(os.path.realpath(__file__))
    candidates = [
        os.environ.get("FACTORY_REPO", ""),
        os.path.normpath(os.path.join(here, "..", "..")),
        os.path.expanduser("~/code/local-llm-software-factory"),
    ]
    for root in candidates:
        if root and os.path.isfile(os.path.join(root, "factory", "autonomy_policy.py")):
            sys.path.insert(0, root)
            break
    from factory import autonomy_policy
    return autonomy_policy


def dry_run_log(policy, path: str) -> None:
    # report-sent.log lines: "YYYY-MM-DD HH:MM:SS <card> <event> [summary...]"
    counts = {"ping": 0, "suppress": 0}
    by_reason: dict = {}
    suppressed_events: dict = {}
    with open(path, encoding="utf-8", errors="ignore") as f:
        for line in f:
            parts = line.split()
            if len(parts) < 4:
                continue
            card, event = parts[2], parts[3]
            d = policy.decide(card, event, " ".join(parts[4:]))
            if d["ping"]:
                counts["ping"] += 1
                by_reason[d["reason"]] = by_reason.get(d["reason"], 0) + 1
            else:
                counts["suppress"] += 1
                suppressed_events[event] = suppressed_events.get(event, 0) + 1
    print(json.dumps({"log": path, "counts": counts, "ping_reasons": by_reason,
                      "suppressed_events": suppressed_events}, indent=2))


def main(argv: list) -> int:
    if not argv or argv[0] in ("-h", "--help"):
        print("usage: factory-autonomy-notify.py decide <card> <event> <summary...>",
              file=sys.stderr)
        print("       factory-autonomy-notify.py dry-run-log [report-sent.log]",
              file=sys.stderr)
        return 2
    cmd = argv[0]
    if cmd not in ("decide", "dry-run-log"):
        print(f"unknown command: {cmd}", file=sys.stderr)
        return 2
    if cmd == "decide" and len(argv) < 3:
        print("decide requires card and event", file=sys.stderr)
        return 2
    try:
        policy = _load_policy()
    except Exception as e:  # noqa: BLE001 - any import failure must be loud
        print(f"factory-autonomy-notify: cannot load classifier: {e}", file=sys.stderr)
        return 3
    if cmd == "decide":
        print(json.dumps(policy.decide(argv[1], argv[2], " ".join(argv[3:]))))
        return 0
    path = argv[1] if len(argv) > 1 else os.path.expanduser(
        "~/.hermes/handoffs/jobs/report-sent.log")
    dry_run_log(policy, path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
