#!/usr/bin/env python3
"""Tag past Hermes rounds with the local model that served them (factory-128 backfill).

Rounds written before factory-128 name the engine (``engine=hermes``) but not the model. The
:8000 server switched from Qwen3.6-35B-A3B-4bit to Inkling 2 Mini 4bit at
2026-11-30 21:07 America/Los_Angeles, so a Hermes round is tagged by when it ran:

* finished before the cutover                -> ``mlx-community/Qwen3.6-35B-A3B-4bit``
* started at/after the cutover               -> ``mlx-community/Inkling-2-Mini-4bit``
* started before and finished after          -> ``ambiguous`` (check the round log by hand)

Start = the round log's creation (birth) time when the OS has one, else the status file
time; end = the status file mtime. Rounds that already carry ``coder_model=`` and
non-Hermes rounds (cloud rounds are out of scope) are skipped.

Read-only by default: prints one JSON row per tagged round. ``--out FILE`` appends the same
rows to a separate JSONL file (never the status files; it refuses to write inside the jobs dir).

    python scripts/backfill_round_models.py [--jobs-dir ~/.hermes/handoffs/jobs] [--out FILE]
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
from typing import Iterator, Optional

try:
    from zoneinfo import ZoneInfo
    _LA = ZoneInfo("America/Los_Angeles")
except Exception:  # pragma: no cover - no tzdata: PST is UTC-8 on 2026-11-30
    _LA = dt.timezone(dt.timedelta(hours=-8))

CUTOVER = dt.datetime(2026, 11, 30, 21, 7, tzinfo=_LA)
BEFORE_MODEL = "mlx-community/Qwen3.6-35B-A3B-4bit"
AFTER_MODEL = "mlx-community/Inkling-2-Mini-4bit"
_STATUS_RE = re.compile(r"^(?P<card>.+)\.r(?P<round>\d+)\.status$")
_ENGINE_RE = re.compile(r"(?<!\w)engine=(\w+)")


def classify(start: dt.datetime, end: dt.datetime, cutover: dt.datetime = CUTOVER) -> str:
    if end < cutover:
        return BEFORE_MODEL
    if start >= cutover:
        return AFTER_MODEL
    return "ambiguous"


def _ts(path: str, birth: bool = False) -> Optional[dt.datetime]:
    try:
        st = os.stat(path)
    except OSError:
        return None
    t = getattr(st, "st_birthtime", None) if birth else None
    return dt.datetime.fromtimestamp(t if t is not None else st.st_mtime, dt.timezone.utc)


def scan(jobs_dir: str, cutover: dt.datetime = CUTOVER) -> Iterator[dict]:
    for name in sorted(os.listdir(jobs_dir)):
        m = _STATUS_RE.match(name)
        if not m:
            continue
        path = os.path.join(jobs_dir, name)
        try:
            with open(path, errors="replace") as f:
                line = (f.readline() or "").strip()
        except OSError:
            continue
        e = _ENGINE_RE.search(line)
        if not e or e.group(1) != "hermes" or "coder_model=" in line:
            continue
        end = _ts(path)
        if end is None:
            continue
        log = os.path.join(jobs_dir, f"{m.group('card')}.r{m.group('round')}.log")
        start = min(_ts(log, birth=True) or end, end)
        yield {"card": m.group("card"), "round": int(m.group("round")), "engine": "hermes",
               "coder_model": classify(start, end, cutover), "coder_model_version": "unknown",
               "start": start.isoformat(), "end": end.isoformat(), "source": "backfill-cutover"}


def main(argv: Optional[list] = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--jobs-dir", default=os.path.expanduser("~/.hermes/handoffs/jobs"))
    p.add_argument("--out", default=None, help="append rows to this JSONL (not in the jobs dir)")
    a = p.parse_args(argv)
    if not os.path.isdir(a.jobs_dir):
        print(f"no jobs dir: {a.jobs_dir}", file=sys.stderr)
        return 1
    if a.out and os.path.realpath(os.path.dirname(os.path.abspath(a.out))) == os.path.realpath(a.jobs_dir):
        print("refusing to write inside the jobs dir", file=sys.stderr)
        return 2
    rows = list(scan(a.jobs_dir))
    for r in rows:
        print(json.dumps(r, sort_keys=True))
    if a.out:
        with open(a.out, "a") as f:
            for r in rows:
                f.write(json.dumps(r, sort_keys=True) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
