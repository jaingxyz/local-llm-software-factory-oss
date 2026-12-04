"""Per-PR design-impact gate (factory-97), including the plan-update check.

Every PR must either

  (a) touch at least one path under ``docs/design/``, or
  (b) carry a one-line exemption in its PR body or in one of the commit
      messages being merged::

          Design impact: none — <reason>

The dash may be an em dash (—), an en dash (–), ``--`` or ``-``. ``<reason>``
must be a real reason: empty text, the literal ``<reason>`` placeholder and
filler such as ``n/a`` / ``tbd`` do not count.

When the PR does have a design-doc change, it must also either

  (c) change the Current plan section in
      ``docs/design/factory-design-consolidated.md`` (the living work plan), or
  (d) carry a one-line exemption::

          Plan update: none — <reason>

A valid ``Design impact: none`` exemption already covers the plan when the
PR touches no ``docs/design/`` file. The plan rule is the same gate, not a
second merge script.

This complements the factory-55b drift gate (factory/docs/drift.py), which
checks that the docs match the code; it does not replace it.

Inputs (all read-only, no network):
  --files-file F     changed paths, one per line (else: git diff --name-only
                     --no-renames BASE...HEAD)
  --messages-file F  commit messages being merged (else: git log --format=%B
                     BASE..HEAD)
  --body-file F      PR body (optional; missing => commit messages only)
  --diff-file F      unified diff used to see whether the Current plan
                     section actually changed (else: git diff BASE...HEAD
                     -- the plan doc, when git range mode is used)
  --plan-file F      the plan doc at HEAD, used with --diff-file to map
                     hunk line numbers onto the Current plan section
  --plan-mode MODE   enforce | advisory (default: FACTORY_PLAN_UPDATE_GATE,
                     or advisory). Advisory prints a warning and exits 0
                     on a plan miss, so an older installed merge helper
                     does not refuse in-flight PRs before factory-job.sh
                     is refreshed. The repo merge helper passes enforce.
  --base REF / --head REF  git range used when the files/messages files are
                     not given (default origin/main / HEAD)

Exit codes: 0 = OK (design touch or valid exemption, and plan section or
plan exemption, or an advisory plan warning), 1 = usage error or a git
command failed, 2 = gate failed.
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path

from factory.docs.plan_update import (
    PLAN_DOC,
    current_plan_span,
)

DESIGN_PREFIX = "docs/design/"

# One line: optional markdown list/quote/emphasis prefix, "Design impact:",
# "none", a dash, then the reason.
EXEMPTION_RE = re.compile(
    r"^[ \t>*_-]*Design[ \t]+impact[*_]*[ \t]*:[*_ \t]*none[*_]*[ \t]*(?:—|–|--|-)[ \t]*(?P<reason>.*?)[ \t*_]*$",
    re.IGNORECASE | re.MULTILINE,
)
PLAN_EXEMPTION_RE = re.compile(
    r"^[ \t>*_-]*Plan[ \t]+update[*_]*[ \t]*:[*_ \t]*none[*_]*[ \t]*(?:—|–|--|-)[ \t]*(?P<reason>.*?)[ \t*_]*$",
    re.IGNORECASE | re.MULTILINE,
)
_FILLER = {"<reason>", "reason", "n/a", "na", "none", "tbd", "todo", "-", "..."}


def _norm_path(p: str) -> str:
    p = p.strip().strip('"')
    if p.startswith("./"):
        p = p[2:]
    return p.replace("\\", "/")


def touches_design(paths: list[str]) -> list[str]:
    """Return the changed paths that live under docs/design/."""
    out = []
    for p in paths:
        p = _norm_path(p)
        if p.startswith(DESIGN_PREFIX):
            out.append(p)
    return out


def touches_plan_doc(paths: list[str]) -> bool:
    """True if the changed paths include the consolidated plan doc."""
    return any(_norm_path(p) == PLAN_DOC for p in paths)


def _valid_reason(reason: str) -> bool:
    r = reason.strip()
    if r.lower() in _FILLER:
        return False
    if re.fullmatch(r"<[^>]*>", r):  # any unfilled <placeholder>
        return False
    return len(re.findall(r"[A-Za-z0-9]", r)) >= 3


def find_exemption(*texts: str) -> str | None:
    """Return the first valid design-impact exemption line found in ``texts``, else None."""
    return _find_line(EXEMPTION_RE, *texts)


def find_plan_exemption(*texts: str) -> str | None:
    """Return the first valid plan-update exemption line found in ``texts``, else None."""
    return _find_line(PLAN_EXEMPTION_RE, *texts)


def _find_line(pattern: re.Pattern[str], *texts: str) -> str | None:
    for text in texts:
        for m in pattern.finditer(text or ""):
            if _valid_reason(m.group("reason")):
                return m.group(0).strip()
    return None


def _diff_path(line: str) -> str | None:
    """Return a normalized repo path from a diff *file header*, or None.

    Hunk content is ignored: a deleted markdown rule (``---``) shows up as
    ``----`` and must not be treated as a ``--- a/file`` header.
    """
    if line.startswith("diff --git "):
        m = re.search(r" b/(.+)$", line)
        return _norm_path(m.group(1)) if m else None
    # Only the standard git file-header forms, not hunk body lines.
    if line.startswith("--- a/") or line.startswith("--- /dev/null"):
        path = line[4:].strip()
        if path == "/dev/null":
            return None
        if path.startswith("a/"):
            path = path[2:]
        return _norm_path(path)
    if line.startswith("+++ b/") or line.startswith("+++ /dev/null"):
        path = line[4:].strip()
        if path == "/dev/null":
            return None
        if path.startswith("b/"):
            path = path[2:]
        return _norm_path(path)
    return None


def _hunk_new_lines(diff: str, only: str = PLAN_DOC) -> list[int]:
    """Return 1-based new-file line numbers that a unified diff changes in ``only``.

    A diff with no file headers is treated as already scoped to ``only``.
    Deletions are recorded at the new-file cursor so a removal still counts.
    """
    lines_out: list[int] = []
    new_ln = 0
    named = False
    current: str | None = None
    for line in (diff or "").splitlines():
        path = _diff_path(line)
        if path is not None:
            named = True
            current = path
            continue
        if line.startswith("index "):
            continue
        if line.startswith("@@"):
            m = re.search(r"\+(\d+)", line)
            if m:
                new_ln = int(m.group(1))
            continue
        active = (current == only) if named else True
        if not active:
            continue
        if line.startswith("+"):
            # File headers are already handled by _diff_path; remaining +
            # lines are hunk body (including a line that starts with +++).
            lines_out.append(new_ln)
            new_ln += 1
        elif line.startswith("-"):
            lines_out.append(new_ln)
        elif line.startswith("\\"):
            continue
        else:
            new_ln += 1
    return lines_out


def plan_section_changed(diff: str, plan_text: str | None = None) -> bool:
    """True if ``diff`` changes a line inside the Current plan section.

    ``plan_text`` should be the plan doc at HEAD (the new file). When it is
    missing, any change to the plan doc counts (files-file mode with no
    diff also uses this weaker check via :func:`evaluate`).
    """
    if not (diff or "").strip():
        return False
    changed = _hunk_new_lines(diff)
    if not plan_text:
        # A scoped hunk with no HEAD text usually means we cannot place it;
        # count it only when the new file still exists (paths listed by the
        # caller). A delete of the plan doc is handled in evaluate().
        return bool(changed)
    span = current_plan_span(plan_text)
    if span is None:
        return False
    start, end = span  # 0-based [start, end)
    return any(start + 1 <= ln <= end for ln in changed)



def _plan_mode(value: str | None) -> str:
    v = (value or "").strip().lower()
    if v in {"enforce", "advisory"}:
        return v
    return "enforce"


def evaluate(paths: list[str], body: str = "", messages: str = "",
             diff: str = "", plan_text: str | None = None,
             plan_mode: str | None = "enforce") -> tuple[int, str]:
    """Return (exit code, one-line explanation).

    ``plan_mode`` is ``enforce`` (default for the library and tests) or
    ``advisory``. Advisory turns a plan miss into exit 0 with a WARN prefix
    so an older installed ``factory-merge-pr.sh`` will not refuse in-flight
    PRs before the builder prompt is refreshed.
    """
    design = touches_design(paths)
    mode = _plan_mode(plan_mode)
    if design:
        design_msg = (
            f"OK: PR touches {DESIGN_PREFIX} "
            f"({', '.join(design[:3])}{', ...' if len(design) > 3 else ''})"
        )
        pex = find_plan_exemption(body, messages)
        # A deleted plan doc cannot receive a Current plan update.
        if touches_plan_doc(paths) and plan_text is None and diff:
            miss = (
                f"FAIL: PR touches {DESIGN_PREFIX} but {PLAN_DOC} is missing at "
                "HEAD, so the Current plan section cannot be updated; add the "
                "file back or put 'Plan update: none — <reason>' in the PR body "
                "or a commit message (factory-97 plan-update check)"
            )
            if pex:
                return 0, design_msg + f"; plan exemption: {pex}"
            if mode == "advisory":
                return 0, "WARN: " + miss
            return 2, miss
        if diff:
            plan_ok = plan_section_changed(diff, plan_text)
        else:
            plan_ok = touches_plan_doc(paths)
        if plan_ok:
            return 0, design_msg + f"; Current plan section in {PLAN_DOC} updated"
        if pex:
            return 0, design_msg + f"; plan exemption: {pex}"
        miss = (
            f"FAIL: PR touches {DESIGN_PREFIX} but does not change the Current "
            f"plan section in {PLAN_DOC} and has no 'Plan update: none — <reason>' "
            "line in the PR body or a commit message (factory-97 plan-update check)"
        )
        if mode == "advisory":
            return 0, "WARN: " + miss
        return 2, miss
    ex = find_exemption(body, messages)
    if ex:
        return 0, f"OK: no {DESIGN_PREFIX} change; exemption: {ex}"
    return 2, (f"FAIL: PR touches no {DESIGN_PREFIX} file and has no 'Design impact: none — <reason>' "
               "line in the PR body or a commit message (factory-97 design-impact gate)")


def _git(args: list[str]) -> str:
    r = subprocess.run(["git", *args], capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed rc={r.returncode}: {r.stderr.strip()[:300]}")
    return r.stdout


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m factory.docs.cli design-impact",
                                 description="factory-97 per-PR design-impact gate")
    ap.add_argument("--base", default="origin/main")
    ap.add_argument("--head", default="HEAD")
    ap.add_argument("--files-file")
    ap.add_argument("--messages-file")
    ap.add_argument("--body-file")
    ap.add_argument("--diff-file")
    ap.add_argument("--plan-file")
    ap.add_argument(
        "--plan-mode",
        choices=["enforce", "advisory"],
        default=None,
        help="enforce (refuse on a plan miss) or advisory (warn, exit 0). "
             "Default: FACTORY_PLAN_UPDATE_GATE, or advisory.",
    )
    try:
        a = ap.parse_args(argv)
    except SystemExit as e:
        return 0 if e.code == 0 else 1
    try:
        if a.files_file:
            paths = Path(a.files_file).read_text(errors="replace").splitlines()
        else:
            paths = _git(["diff", "--name-only", "--no-renames", f"{a.base}...{a.head}"]).splitlines()
        if a.messages_file:
            messages = Path(a.messages_file).read_text(errors="replace")
        else:
            messages = _git(["log", "--format=%B", f"{a.base}..{a.head}"])
        body = Path(a.body_file).read_text(errors="replace") if a.body_file else ""
        if a.diff_file:
            diff = Path(a.diff_file).read_text(errors="replace")
        elif not a.files_file:
            # Git range mode: inspect the plan-doc hunks (empty if the file is untouched).
            diff = _git(["diff", "--no-renames", f"{a.base}...{a.head}", "--", PLAN_DOC])
        else:
            diff = ""
        if a.plan_file:
            plan_text = Path(a.plan_file).read_text(errors="replace")
        elif not a.files_file:
            try:
                plan_text = _git(["show", f"{a.head}:{PLAN_DOC}"])
            except RuntimeError:
                plan_text = None
        else:
            plan_text = None
    except (OSError, RuntimeError) as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    mode = a.plan_mode or os.environ.get("FACTORY_PLAN_UPDATE_GATE", "advisory")
    rc, msg = evaluate(paths, body, messages, diff=diff, plan_text=plan_text,
                       plan_mode=mode)
    # Advisory warnings go to stderr but still exit 0.
    print(msg, file=sys.stderr if (rc or msg.startswith("WARN:")) else sys.stdout)
    return rc


if __name__ == "__main__":
    sys.exit(main())
