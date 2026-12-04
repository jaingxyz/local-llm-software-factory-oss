"""CLI for factory-94 (docs/github-outage.md).

  classify  --err-file F...                 print auth|network|none; exit 0 only for an outage
  job-fail  --card C --stage S --err-file F [--round N] [--source X] [--jobs-dir D]
            outage => write C.pending-publish, record the outage (one ping per outage), exit 0;
            not an outage => exit 1 (the caller reports it as a normal failure)
  retry     [--jobs-dir --tasks-dir --repo --inbox-dir --max-merges]   one publish-retrier pass
  ok        [--card C] [--jobs-dir]         a GitHub step just worked: record github up (ends a recorded
            outage) and clear C.pending-publish (its push/PR is done; the normal merge path takes over)
  redact    --err-file F... [--in-place]    print the files with secrets stripped (or rewrite them in place)
  status    [--jobs-dir]                    github status + pending-publish markers as JSON
  adopt     --card C [--jobs-dir --tasks-dir]  hand a card blocked by an outage-era "merge failed" to the
            retrier: write C.pending-publish and drop tasks/C.failed when it only says "merge failed"
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from typing import List, Optional

from factory.publish import github, markers

HANDOFFS = os.path.expanduser("~/.hermes/handoffs")


def adopt(card: str, jobs_dir: str, tasks_dir: str) -> str:
    """Write the marker; remove tasks/<card>.failed only if it is a plain "merge failed" marker."""
    markers.write(jobs_dir, card, "merge", None, "adopted by operator after a GitHub outage", source="adopt")
    failed = os.path.join(tasks_dir, f"{card}.failed")
    try:
        with open(failed, encoding="utf-8", errors="replace") as f:
            body = f.read()
    except OSError:
        return f"{card}: pending-publish written (no .failed marker)"
    if body.strip().startswith("merge failed"):
        os.remove(failed)
        return f"{card}: pending-publish written; removed {failed} ({body.strip()[:80]})"
    return f"{card}: pending-publish written; kept {failed} (not a merge failure)"


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(prog="python -m factory.publish")
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("classify")
    c.add_argument("--err-file", nargs="+", required=True)
    j = sub.add_parser("job-fail")
    j.add_argument("--card", required=True)
    j.add_argument("--stage", required=True, choices=markers.STAGES)
    j.add_argument("--err-file", nargs="+", required=True)
    j.add_argument("--round", type=int)
    j.add_argument("--source", default="factory-job.sh")
    j.add_argument("--jobs-dir", default=os.path.join(HANDOFFS, "jobs"))
    r = sub.add_parser("retry")
    r.add_argument("--jobs-dir", default=os.path.join(HANDOFFS, "jobs"))
    r.add_argument("--tasks-dir", default=os.path.join(HANDOFFS, "tasks"))
    r.add_argument("--inbox-dir", default=os.path.join(HANDOFFS, "inbox"))
    r.add_argument("--repo", default=os.path.expanduser("~/code/local-llm-software-factory"))
    r.add_argument("--base", default=os.environ.get("FACTORY_BASE", "main"))
    r.add_argument("--max-merges", type=int, default=3)
    ok = sub.add_parser("ok")
    ok.add_argument("--card")
    ok.add_argument("--jobs-dir", default=os.path.join(HANDOFFS, "jobs"))
    rd = sub.add_parser("redact")
    rd.add_argument("--err-file", nargs="+", required=True)
    rd.add_argument("--in-place", action="store_true")
    ad = sub.add_parser("adopt")
    ad.add_argument("--card", required=True)
    ad.add_argument("--jobs-dir", default=os.path.join(HANDOFFS, "jobs"))
    ad.add_argument("--tasks-dir", default=os.path.join(HANDOFFS, "tasks"))
    s = sub.add_parser("status")
    s.add_argument("--jobs-dir", default=os.path.join(HANDOFFS, "jobs"))
    a = p.parse_args(argv)

    if a.cmd == "classify":
        kind = github.classify(github.read_text(a.err_file))
        print(kind or "none")
        return 0 if kind else 1
    if a.cmd == "job-fail":
        text = github.read_text(a.err_file)
        kind = github.classify(text)
        if not kind:
            return 1
        markers.write(a.jobs_dir, a.card, a.stage, kind, text, round_num=a.round, source=a.source)
        github.note_outage(a.jobs_dir, kind, text, f"{a.source}:{a.stage}")
        print(f"GITHUB-UNAVAILABLE ({kind}) at {a.stage}: {github.redact(text, 160)}; "
              f"{a.card} marked pending-publish")
        return 0
    if a.cmd == "retry":
        from factory.publish import retrier

        res = retrier.retry(a.jobs_dir, a.tasks_dir, a.repo, inbox_dir=a.inbox_dir, base=a.base,
                            max_merges=a.max_merges)
        print(json.dumps(res, sort_keys=True))
        return 0
    if a.cmd == "ok":
        github.note_up(a.jobs_dir)
        if a.card:
            markers.remove(a.jobs_dir, a.card, "published by a later round/step")
        return 0
    if a.cmd == "redact":
        for path in a.err_file:
            try:
                with open(path, encoding="utf-8", errors="replace") as f:
                    text = github.scrub(f.read())
            except OSError:
                continue
            if a.in_place:
                with open(path, "w", encoding="utf-8") as f:
                    f.write(text)
            else:
                sys.stdout.write(text)
        return 0
    if a.cmd == "adopt":
        print(adopt(a.card, a.jobs_dir, a.tasks_dir))
        return 0
    if a.cmd == "status":
        print(json.dumps({"github": github.read_status(a.jobs_dir), "pending": markers.list_all(a.jobs_dir)},
                         indent=1, sort_keys=True))
        return 0
    return 2


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
