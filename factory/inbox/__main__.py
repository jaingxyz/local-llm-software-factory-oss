"""CLI for ops/hermes/factory-inbox.sh: validate | submit | process | status."""
from __future__ import annotations

import argparse
import os
import shutil
import sys
import time

from factory.inbox.processor import default_inbox_dir, load_queue, load_waiting, process_inbox
from factory.inbox.schema import EXTENSIONS, validate_file

HANDOFFS = os.path.join(os.path.expanduser("~/.hermes"), "handoffs")


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="factory-inbox.sh", description="Hermes decision inbox (Card 29)")
    p.add_argument("--tasks-dir", default=os.path.join(HANDOFFS, "tasks"))
    p.add_argument("--inbox-dir", default=None)
    sub = p.add_subparsers(dest="cmd", required=True)
    v = sub.add_parser("validate", help="check a decision file without applying it")
    v.add_argument("file")
    s = sub.add_parser("submit", help="validate, then copy a decision file into the inbox (atomic)")
    s.add_argument("file")
    sub.add_parser("process", help="process the inbox now (the 5-min orchestrator tick does this too)")
    sub.add_parser("status", help="show the queue and waiting files")
    a = p.parse_args(argv)
    inbox = a.inbox_dir or default_inbox_dir(a.tasks_dir)

    if a.cmd in ("validate", "submit"):
        reason = validate_file(a.file, a.tasks_dir)
        if reason:
            print(f"invalid: {reason}")
            return 1
        if a.cmd == "validate":
            print("valid")
            return 0
        base = os.path.basename(a.file)
        stem, ext = os.path.splitext(base)
        if ext.lower() not in EXTENSIONS:
            print(f"invalid: unsupported file type '{ext}'")
            return 1
        os.makedirs(inbox, exist_ok=True)
        name = f"{time.strftime('%Y%m%d-%H%M%S')}-{stem}{ext.lower()}"
        tmp = os.path.join(inbox, f".{name}.part")
        shutil.copyfile(a.file, tmp)
        os.replace(tmp, os.path.join(inbox, name))
        print(f"submitted {name}")
        return 0

    if a.cmd == "process":
        for r in process_inbox(inbox, a.tasks_dir):
            print(r["summary"])
        return 0

    print(f"inbox: {inbox}")
    waiting = sorted(n for n in os.listdir(inbox) if not n.startswith(".") and os.path.isfile(os.path.join(inbox, n))) if os.path.isdir(inbox) else []
    print(f"waiting: {', '.join(waiting) or '(none)'}")
    stalled = load_waiting(inbox)
    for i, e in enumerate(load_queue(inbox), 1):
        after = f" after {e['after']}" if e.get("after") else ""
        w = stalled.get(e["card"])
        note = f" — waiting on {w['after']} ({w.get('after_state', '?')})" if isinstance(w, dict) and w.get("after") else ""
        print(f"{i}. {e['card']} ({e.get('order', 'listed')}{after}; from {e.get('source', '?')}){note}")
    from factory.kanban.board_order import status_lines  # lazy: keeps the CLI import light
    for line in status_lines(inbox):
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
