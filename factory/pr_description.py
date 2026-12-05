"""Standalone PR titles and bodies (factory-141).

Builds and validates PR titles/bodies that stand on their own: no card numbers,
no local paths, no engine/round internals in visible text. The card id lives only
in a hidden HTML comment, ``<!-- factory-card: <card> -->`` (factory-skills v1.0.3
hub rule 8).

Body layout written by this module::

    <!-- factory-pr-generator: v1 -->
    ...generated prose (engine PR_BODY.md or the template)...
    <!-- /factory-pr-generator -->

    ...lines outside the block (exemption lines, human edits)...

    <!-- factory-card: <card> -->

Later rounds replace only the text between the generator markers, and only while
those markers are still present; everything outside the block is kept. Deleting the
markers freezes the body.

CLI (``factory-job.sh`` calls ``prepare``; ``check`` is the standalone checker):
  python -m factory.pr_description prepare --card C --spec-file P --worktree W --base B
         --tests-log L --out-prefix O [--pr-url URL]
  python -m factory.pr_description check --title-file P --body-file P [--card C]
         [--repo R --range BASE..HEAD]
  python -m factory.pr_description title --spec-file P
  python -m factory.pr_description template --spec-file P --card C [--diff-stat-file P]
         [--tests-log L] [--out P]
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Callable, List, Optional, Tuple

HIDDEN_COMMENT_RE = re.compile(r"<!--\s*factory-card:\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*-->")
GENERATOR_MARKER = "<!-- factory-pr-generator: v1 -->"
GENERATOR_END = "<!-- /factory-pr-generator -->"
GENERATOR_MARKER_RE = re.compile(r"<!--\s*factory-pr-generator:\s*v1\s*-->")
GENERATOR_END_RE = re.compile(r"<!--\s*/factory-pr-generator\s*-->")
CARD_ID_RE = re.compile(r"factory-\d+")
FORBIDDEN_VISIBLE_RE = re.compile(r"(~/\.hermes|/Users/)")
EXEMPTION_RE = re.compile(r"^\s*(Design impact|Plan update):\s*none\b", re.IGNORECASE)
# Pre-factory-141 stub written by older factory-job.sh copies. No generator
# markers, so regenerate_body would otherwise leave it frozen.
LEGACY_STUB_RE = re.compile(r"Factory card\s+\S+\s+\(auto-opened by factory-job\.sh")
TITLE_MIN = 10
DEFAULT_TITLE = "Update the software factory"
TESTS_NOT_RECORDED = "tests: not recorded"
_SUMMARY_ITEM = r"\d+ (?:failed|passed|skipped|errors?|xfailed|xpassed|warnings?|deselected|rerun)"
TESTS_SUMMARY_RE = re.compile(
    rf"^[=\s]*((?:{_SUMMARY_ITEM})(?:, {_SUMMARY_ITEM})*)(?: in [\d.]+s(?: \([^)]*\))?)?[=\s]*$")
TESTS_NONE_RE = re.compile(r"^[=\s]*no tests ran(?: in [\d.]+s)?[=\s]*$")

Run = Callable[[List[str]], Tuple[int, str]]


def hidden_comment(card: str) -> str:
    return f"<!-- factory-card: {card} -->"


def visible_text(body: str) -> str:
    text = HIDDEN_COMMENT_RE.sub("", body)
    return GENERATOR_END_RE.sub("", GENERATOR_MARKER_RE.sub("", text))


def is_legacy_stub(body: str) -> bool:
    """True when the body is the old auto-opened stub, not a frozen human edit."""
    return bool(LEGACY_STUB_RE.search(body or ""))


def extract_card_id(body: str) -> Optional[str]:
    """Card id for matching: the hidden comment wins; the legacy visible body is still read."""
    m = HIDDEN_COMMENT_RE.search(body)
    if m:
        return m.group(1)
    m = re.search(r"Factory card\s+(factory-[A-Za-z0-9._-]+)", body)
    return m.group(1) if m else None


def validate_title(title: str) -> List[str]:
    t = title.strip()
    if not t:
        return ["title is empty"]
    errors: List[str] = []
    if "\n" in t:
        errors.append("title has more than one line")
    if len(t) < TITLE_MIN:
        errors.append(f"title too short ({len(t)} chars)")
    if CARD_ID_RE.search(t):
        errors.append("title contains a card id")
    if FORBIDDEN_VISIBLE_RE.search(t):
        errors.append("title contains a local path")
    return errors


def validate_body(body: str) -> List[str]:
    if not visible_text(body).strip():
        return ["body is empty"]
    errors: List[str] = []
    visible = visible_text(body)
    if CARD_ID_RE.search(visible):
        errors.append("body contains a card id outside the hidden comment")
    if FORBIDDEN_VISIBLE_RE.search(visible):
        errors.append("body contains a local path in visible text")
    return errors


def check(title: str, body: str, card: str = "", recalled_texts: Optional[List[str]] = None,
          personal_terms: Optional[List[str]] = None, kb_root: Optional[str] = None) -> List[str]:
    """The checker: every reason the pair may not be applied (empty list = valid).

    Also runs the fail-closed leak check (factory/leak_check.py). With ``card`` and
    no ``recalled_texts``, it loads the round's recalled KB text itself (none while
    the ``factory_kb_recall`` flag is off or shadow)."""
    from factory.leak_check import check_pr_text, load_context
    errors = validate_title(title) + validate_body(body)
    if card:
        ids = HIDDEN_COMMENT_RE.findall(body)
        if not ids:
            errors.append("body is missing the hidden factory-card comment")
        elif any(i != card for i in ids):
            errors.append(f"hidden factory-card comment is {ids[0]!r}, expected {card!r}")
        if recalled_texts is None:
            ctx = load_context(card, kb_root=kb_root)
            errors.extend(ctx.problems)
            recalled_texts, kb_root = ctx.recalled_texts, ctx.kb_root
    errors.extend(check_pr_text(title, body, recalled_texts, personal_terms, kb_root))
    return errors


def spec_title_after_dash(spec_text: str) -> str:
    """Text after the em dash in the spec's card header line ("" when there is none)."""
    for line in spec_text.splitlines():
        line = line.strip().lstrip("#").strip()
        if not line:
            continue
        m = re.split(r"\s*[—–]\s*", line, maxsplit=1)
        if len(m) == 2 and CARD_ID_RE.search(m[0]):
            text = m[1].strip()
            if validate_title(text):  # the header text itself leaks or is unusable
                return ""
            return text
    return ""


def generate_title(spec_text: str) -> str:
    title = spec_title_after_dash(spec_text) or DEFAULT_TITLE
    return title[0].upper() + title[1:]


def tests_line_from_log(log_text: str) -> str:
    """The pytest summary from the job's test log, or "tests: not recorded". Never invents counts."""
    lines = [ln.strip() for ln in log_text.splitlines() if ln.strip()]
    for ln in reversed(lines[-10:]):
        m = TESTS_SUMMARY_RE.match(ln)
        if m:
            return f"tests: {m.group(1)}"
        if TESTS_NONE_RE.match(ln):
            return "tests: no tests ran"
    return TESTS_NOT_RECORDED


def _diff_stat_summary(diff_stat: str) -> str:
    for ln in reversed(diff_stat.splitlines()):
        m = re.match(r"^\s*(\d+ files? changed(?:, \d+ insertions?\(\+\))?(?:, \d+ deletions?\(-\))?)\s*$", ln)
        if m:
            return m.group(1)
    return "not recorded"


def _block(content: str) -> str:
    return f"{GENERATOR_MARKER}\n{content.strip()}\n{GENERATOR_END}"


def template_content(spec_text: str, diff_stat: str, tests_line: str) -> str:
    """Deterministic fallback prose. Clean by construction: only the spec header text
    (already checked), the diff-stat totals line and the parsed test summary."""
    summary = generate_title(spec_text)
    tests = tests_line if re.fullmatch(r"tests: [a-z0-9 ,]+", tests_line or "") else TESTS_NOT_RECORDED
    return "\n".join([
        f"{summary}.",
        "",
        "## What changed and why",
        f"{summary}. Files touched: {_diff_stat_summary(diff_stat)}.",
        "",
        "## How it works",
        "See the PR diff for the implementation.",
        "",
        "## Tests run",
        tests,
        "",
        "## Risks",
        "No additional risks are recorded; review the diff.",
    ])


def wrap_body(content: str, card: str) -> str:
    """Put prose inside the generator block and add the hidden card comment.
    Exemption lines in ``content`` move outside the block so regeneration keeps them."""
    content = visible_text(content)
    inner = [ln for ln in content.splitlines() if not EXEMPTION_RE.match(ln)]
    exempt = [ln.strip() for ln in content.splitlines() if EXEMPTION_RE.match(ln)]
    parts = [_block("\n".join(inner))]
    if exempt:
        parts.append("\n".join(exempt))
    parts.append(hidden_comment(card))
    return "\n\n".join(parts) + "\n"


def generate_body(spec_text: str, diff_stat: str, tests_line: str, card: str) -> str:
    return wrap_body(template_content(spec_text, diff_stat, tests_line), card)


def _split(body: str) -> Optional[Tuple[str, str, str]]:
    """(before, inside, after) the generator block, or None when the markers are gone."""
    s, e = GENERATOR_MARKER_RE.search(body), GENERATOR_END_RE.search(body)
    if not s or not e or e.start() < s.end():
        return None
    return body[:s.start()], body[s.end():e.start()], body[e.end():]



def carry_exemption_lines(old_body: str, new_body: str) -> str:
    """Keep Design impact / Plan update exemption lines from ``old_body``.

    Used when a legacy stub is replaced in full, because that path does not go
    through ``regenerate_body``. Lines already present in ``new_body`` are not
    duplicated. New exemptions are inserted just before the hidden card comment.
    """
    carried = []
    for ln in (old_body or "").splitlines():
        if EXEMPTION_RE.match(ln) and ln.strip() not in (new_body or "") and ln.strip() not in carried:
            carried.append(ln.strip())
    if not carried:
        return new_body
    block = "\n".join(carried)
    lines = (new_body or "").splitlines()
    idx = None
    for i, ln in enumerate(lines):
        if HIDDEN_COMMENT_RE.match(ln.strip()):
            idx = i
    if idx is None:
        text = (new_body or "").rstrip() + "\n\n" + block + "\n"
        return text
    lines[idx:idx] = [block, ""]
    return "\n".join(lines) + "\n"


def regenerate_body(old_body: str, new_body: str) -> str:
    """Replace only the generator block of ``old_body`` with the block of ``new_body``.
    Returns ``old_body`` unchanged when either body lacks the generator markers. Text
    outside the old block (human edits, exemption lines) is kept; an exemption line
    that was inside the old block and is not in the new body is kept too."""
    old, new = _split(old_body), _split(new_body)
    if old is None or new is None:
        return old_body
    card = extract_card_id(old_body) or extract_card_id(new_body) or ""
    outside: List[str] = []
    for chunk in (old[0], old[2]):
        text = HIDDEN_COMMENT_RE.sub("", chunk).strip()
        if text:
            outside.append(text)
    present = "\n".join(outside) + "\n" + new[1]
    carried = [ln.strip() for ln in old[1].splitlines()
               if EXEMPTION_RE.match(ln) and ln.strip() not in present]
    for ln in HIDDEN_COMMENT_RE.sub("", new[2]).splitlines():  # new outside lines (exemptions)
        if ln.strip() and ln.strip() not in present and ln.strip() not in carried:
            carried.append(ln.strip())
    parts = [_block(new[1])] + outside
    if carried:
        parts.append("\n".join(carried))
    if card:
        parts.append(hidden_comment(card))
    return "\n\n".join(parts) + "\n"


def read_text(path: str) -> str:
    try:
        return Path(path).read_text(errors="replace") if path else ""
    except OSError:
        return ""


def _default_run(cmd: List[str]) -> Tuple[int, str]:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=120, check=False,
                           env=dict(os.environ, GH_PROMPT_DISABLED="1", GIT_TERMINAL_PROMPT="0"))
        return p.returncode, p.stdout or ""
    except (OSError, subprocess.SubprocessError):
        return 127, ""


def build(card: str, spec_text: str, diff_stat: str, tests_line: str,
          engine_title: str = "", engine_body: str = "", recalled_texts: Optional[List[str]] = None,
          kb_root: Optional[str] = None) -> Tuple[str, str, str]:
    """(title, body, source). Engine files win when they pass the checker (including the
    leak check); otherwise fail closed to the template (source "template")."""
    if engine_title.strip() and engine_body.strip() and not check(
            engine_title, engine_body, card, recalled_texts, kb_root=kb_root):
        return engine_title.strip(), wrap_body(engine_body, card), "engine"
    return generate_title(spec_text), generate_body(spec_text, diff_stat, tests_line, card), "template"


def prepare(card: str, *, spec_file: str, worktree: str, base: str, tests_log: str,
            out_prefix: str, pr_url: str = "", run: Optional[Run] = None) -> str:
    """factory-job.sh entry point. Writes ``<out_prefix>.title`` and ``<out_prefix>.body``
    for ``gh pr create``. With ``pr_url`` (later rounds) it regenerates the open PR's body
    (and title, from valid engine files) via ``gh pr edit`` while the generator markers
    remain. A pre-factory-141 auto-opened stub is replaced in full (title and body),
    because it has no markers to refresh; Design impact / Plan update exemption
    lines on the stub are carried onto the new body. Never raises: any error writes the clean
    default title and template.

    Leak check (factory/leak_check.py): the branch's commit messages (``base..HEAD``) are
    checked for recalled KB text and class-P content. On a hit, or when the check cannot
    run, it writes no files, edits no PR and returns "leak" (fail closed)."""
    from factory.leak_check import check_branch_commits, load_context
    run = run or _default_run
    title, body, source = DEFAULT_TITLE, generate_body("", "", TESTS_NOT_RECORDED, card), "default"
    recalled, kb_root = None, None
    try:
        ctx = load_context(card)
        recalled, kb_root, leaks = ctx.recalled_texts, ctx.kb_root, list(ctx.problems)
        if worktree:
            leaks += check_branch_commits(worktree, f"{base}..HEAD", recalled, kb_root=kb_root, run=run)
    except Exception as e:  # fail closed: an unrun leak check is a refusal
        leaks = [f"leak check failed to run ({type(e).__name__})"]
    if leaks:
        for p in leaks:
            print(f"LEAK: {p}", file=sys.stderr)
        for suffix in (".title", ".body"):
            Path(f"{out_prefix}{suffix}").unlink(missing_ok=True)
        return "leak"
    try:
        rc, stat = run(["git", "-C", worktree, "diff", "--stat", f"{base}..HEAD"]) if worktree else (1, "")
        title, body, source = build(
            card, read_text(spec_file), stat if rc == 0 else "", tests_line_from_log(read_text(tests_log)),
            read_text(os.path.join(worktree, "PR_TITLE")) if worktree else "",
            read_text(os.path.join(worktree, "PR_BODY.md")) if worktree else "",
            recalled_texts=recalled, kb_root=kb_root)
    except Exception as e:  # fail closed to the clean default
        print(f"pr_description: {type(e).__name__}: {e}; using the default template", file=sys.stderr)
    Path(f"{out_prefix}.title").write_text(title + "\n", encoding="utf-8")
    Path(f"{out_prefix}.body").write_text(body, encoding="utf-8")
    if not pr_url:
        return source
    try:
        rc, old = run(["gh", "pr", "view", pr_url, "--json", "body", "--jq", ".body"])
        if rc != 0:
            return "unchanged"
        # A legacy stub has no generator markers, so regenerate_body would no-op and
        # leave the card-id title and stub body in place. Replace the whole PR
        # (title and body) once; later rounds then follow the marked-block path.
        if is_legacy_stub(old):
            body = carry_exemption_lines(old, body)
            Path(f"{out_prefix}.regen").write_text(body, encoding="utf-8")
            cmd = ["gh", "pr", "edit", pr_url, "--body-file", f"{out_prefix}.regen", "--title", title]
            return f"edited:stub-{source}" if run(cmd)[0] == 0 else "unchanged"
        new = regenerate_body(old, body)
        if new.strip() == old.strip():
            return "unchanged"
        Path(f"{out_prefix}.regen").write_text(new, encoding="utf-8")
        cmd = ["gh", "pr", "edit", pr_url, "--body-file", f"{out_prefix}.regen"]
        if source == "engine":
            cmd += ["--title", title]
        return f"edited:{source}" if run(cmd)[0] == 0 else "unchanged"
    except Exception as e:
        print(f"pr_description: {type(e).__name__}: {e}; PR left unchanged", file=sys.stderr)
        return "unchanged"


def _cmd_prepare(a: argparse.Namespace) -> int:
    source = prepare(a.card, spec_file=a.spec_file, worktree=a.worktree, base=a.base,
                     tests_log=a.tests_log, out_prefix=a.out_prefix, pr_url=a.pr_url)
    print(source)
    return 2 if source == "leak" else 0


def _cmd_check(a: argparse.Namespace) -> int:
    from factory.leak_check import check_branch_commits, load_context
    if bool(a.repo) != bool(a.range):
        print("INVALID: --repo and --range must be given together", file=sys.stderr)
        return 2
    ctx = load_context(a.card) if a.card else None
    recalled = ctx.recalled_texts if ctx else None
    kb_root = ctx.kb_root if ctx else None
    errors = list(ctx.problems) if ctx else []
    errors += check(read_text(a.title_file), read_text(a.body_file), a.card, recalled, kb_root=kb_root)
    if a.repo:
        errors += check_branch_commits(a.repo, a.range, recalled, kb_root=kb_root)
    for e in errors:
        print(f"INVALID: {e}", file=sys.stderr)
    return 2 if errors else 0


def _cmd_title(a: argparse.Namespace) -> int:
    print(generate_title(read_text(a.spec_file)))
    return 0


def _cmd_template(a: argparse.Namespace) -> int:
    body = generate_body(read_text(a.spec_file), read_text(a.diff_stat_file),
                         tests_line_from_log(read_text(a.tests_log)), a.card)
    if a.out:
        Path(a.out).write_text(body, encoding="utf-8")
    else:
        print(body, end="")
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m factory.pr_description")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("prepare", help="write <prefix>.title/.body; on later rounds regenerate the open PR")
    p.add_argument("--card", required=True)
    p.add_argument("--spec-file", default="")
    p.add_argument("--worktree", default="")
    p.add_argument("--base", default="main")
    p.add_argument("--tests-log", default="")
    p.add_argument("--out-prefix", required=True)
    p.add_argument("--pr-url", default="")
    p.set_defaults(func=_cmd_prepare)
    p = sub.add_parser("check", help="validate a title/body pair (exit 2 when invalid)")
    p.add_argument("--title-file", required=True)
    p.add_argument("--body-file", required=True)
    p.add_argument("--card", default="")
    p.add_argument("--repo", default="", help="repo dir whose commit messages are leak-checked")
    p.add_argument("--range", default="", help="git rev range for --repo, e.g. origin/main..HEAD")
    p.set_defaults(func=_cmd_check)
    p = sub.add_parser("title", help="print a descriptive title from the spec")
    p.add_argument("--spec-file", required=True)
    p.set_defaults(func=_cmd_title)
    p = sub.add_parser("template", help="print/write the template body")
    p.add_argument("--spec-file", required=True)
    p.add_argument("--card", required=True)
    p.add_argument("--diff-stat-file", default="")
    p.add_argument("--tests-log", default="")
    p.add_argument("--out", default="")
    p.set_defaults(func=_cmd_template)
    a = ap.parse_args(argv)
    return a.func(a)


if __name__ == "__main__":
    sys.exit(main())
