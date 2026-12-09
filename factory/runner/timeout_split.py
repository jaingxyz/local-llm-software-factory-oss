"""Hermes watchdog-timeout or stall: Claude reviews partial work and splits into Hermes sub-cards.

t-ref (2026-12-01). When a hermes build round hits ``aborted watchdog-timeout``
or ``aborted stalled``, do **not** hand coding to Claude (the previous
Engine-line fallback). Claude reviews whatever landed in the worktree and
proposes smaller sub-cards; those sub-cards are written under ``tasks/`` and
released on the inbox queue with ``Engine: hermes``. The parent card is held.

Reuses ``factory.s0.card_sizing_review`` (prompt shape, ``VERDICT:`` parse,
proposal file layout) and ``factory.s0.cardsize.estimate`` (advisory size
check on each sub-card). Applying the split is new: pre-start sizing review
still only writes a proposal. The Claude review call uses native ``claude -p``
first, then the same secret-file fallback as intake planning and the code-review
route (``~/.hermes/secrets/claude-token``, override ``FACTORY_CLAUDE_TOKEN_FILE``)
when that call fails with an auth error. Timeouts and quota errors do not retry.

Flag: ``hermes_timeout_split`` in ``config/factory-flags.yaml`` (default
**on**; rollback = ``off``, which restores hermes-timeout -> Claude coding).
The default is on even when the key is missing, so an in-flight worktree
whose flags file predates this flag still takes the new path.

A card that is already a timeout-split child (its task text was written by
``render_subcard``, with the ``Split from`` / ``flag `hermes_timeout_split```
marker) does not split again on a later timeout or stall. ``coder_fallback``
falls through to the declared Engine-line fallback (Claude) instead, so a
stuck child is not carved into grandchildren.
"""
from __future__ import annotations

import glob
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from factory.flags import get_flag
from factory.s0 import cardsize
from factory.s0.card_sizing_review import CLAUDE_TIMEOUT_S, parse_review

FLAG_NAME = "hermes_timeout_split"
SUBCARD_ENGINE = "hermes (fallback: claude)"
WIP_PREFIX = "wip/timeout-split/"

_SUB_RE = re.compile(
    r"^###\s+(?P<id>[A-Za-z0-9_./-]+)\s*$"
    r"(?P<body>.*?)(?=^###\s+|\Z)",
    re.M | re.S,
)
_FIELD_RE = re.compile(
    r"^(Title|Order|Depends on|Depends|Scope|Tests)\s*:\s*(.*)$",
    re.M | re.I,
)

_PROMPT = """\
You are reviewing a local software-factory card whose Hermes coding round hit the \
job watchdog timeout or was aborted as stalled. Coding must NOT move to Claude. \
Review the partial work, then break the remaining (and any unfinished committed) \
work into smaller sub-cards that a local Hermes round can finish inside one \
watchdog or stall window.

Rules:
- Your response MUST start with exactly one line: VERDICT: SPLIT or VERDICT: DONE
- VERDICT: DONE only if there is nothing useful left to implement (say why in one sentence).
- If VERDICT: SPLIT, follow the verdict line with the proposed split as markdown. \
For each sub-card give:
    ### <parent card id from its header>-a   (then -b, -c, ... in order)
    Title: <one line>
    Order: <1, 2, 3, ...>
    Depends on: <sub-card ids, or none>
    Scope: <bullet list of what this sub-card changes>
    Tests: <bullet list>
  Keep the parent card's constraints (data class, cost cap, no force-push, no \
edits to :8000 or ~/.hermes/config.yaml, etc.). Each sub-card should be one \
focused change (about 1-3 rounds, well under the local cap). Prefer finishing \
already-started work in the first sub-card.
- The parent's coding does not move to a cloud engine. Sub-cards run first on Hermes, with Claude as the fallback (Engine: hermes (fallback: claude).). Do not propose agy or Claude as the first coder.
- In Scope and Tests, name repo-relative paths (for example factory/foo.py). Mark paths that this sub-card should create as new (Add/Create/New). Existing paths are checked in the parent's worktree before the split is accepted.

Card text:
---
{card_text}
---

Partial work from Hermes r{round} (status={status}):
---
{partial}
---
"""


_REVISION_PROMPT = """\
Your timeout split below was refused because child tasks name repo paths that do not \
exist in the parent's worktree:
{errors}

For each missing path, either mark it as new on the same Scope/Tests line (Add/Create/New) \
if that sub-card should create it, or correct it to the existing path it meant. Keep \
everything else the same. Answer in the same format, starting with exactly one line \
VERDICT: SPLIT.

Original request:
---
{prompt}
---

Your previous answer:
---
{previous}
---
"""


@dataclass
class SubCard:
    card_id: str
    title: str
    order: int
    depends: List[str] = field(default_factory=list)
    scope: List[str] = field(default_factory=list)
    tests: List[str] = field(default_factory=list)
    advisory: List[str] = field(default_factory=list)


@dataclass
class SplitResult:
    ok: bool
    reason: str
    verdict: Optional[str] = None
    subcards: List[SubCard] = field(default_factory=list)
    proposal_path: Optional[str] = None
    written: List[str] = field(default_factory=list)
    queued: List[str] = field(default_factory=list)
    held: List[str] = field(default_factory=list)
    wip_branch: Optional[str] = None
    # Refused split (missing paths after the one revision pass, or no revision): the
    # caller queues one continuation round of the parent on hermes when this is True.
    continuation: bool = False
    # The same round's split was already refused with the same inputs; nothing was re-run.
    already_refused: bool = False
    notes: List[str] = field(default_factory=list)


def enabled(flags_path: Optional[str] = None) -> bool:
    """True unless the flag is explicitly off. Missing key => on."""
    return get_flag(FLAG_NAME, default="on", path=flags_path, allowed=("on", "off")) == "on"


def failure_kind(failure: str) -> str:
    """Classify_failure may append `` (quota)`` or `` (oom)``; return the base reason."""
    f = (failure or "").strip().lower()
    if " (" in f:
        f = f.split(" (", 1)[0]
    return f


def should_split(engine: str, failure: str, flags_path: Optional[str] = None) -> bool:
    """True for a hermes watchdog/timeout or stall failure when the flag is on.

    Matches ``timeout`` and ``stalled``, including suffixed forms
    ``timeout (quota)`` / ``timeout (oom)`` / ``stalled (oom)``, so a log-tail
    false positive cannot fall through to a Claude coder.

    This does not inspect the card. Callers must also skip the split when
    ``is_split_child`` is true, so an already-split child escalates instead
    of splitting again.
    """
    return (
        (engine or "").strip().lower() == "hermes"
        and failure_kind(failure) in ("timeout", "stalled")
        and enabled(flags_path)
    )


def is_split_child(card: Optional[str], tasks_dir: Optional[str]) -> bool:
    """True when *card*'s task was written by ``render_subcard``.

    Detects the Context marker ``Split from `<parent>` ... flag `hermes_timeout_split```
    in the first 6000 characters. Intake slices and ordinary parents do not
    carry that phrase, so they can still split once.
    """
    if not card or not tasks_dir:
        return False
    path = os.path.join(tasks_dir, f"{card}.md")
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            text = fh.read(6000)
    except OSError:
        return False
    return "Split from `" in text and f"flag `{FLAG_NAME}`" in text


def valid_subcard_id(parent: str, cid: str) -> bool:
    """Accept only ``{parent}-<slug>`` as a plain file name, never the parent itself."""
    if not parent or not cid or cid == parent:
        return False
    if os.path.basename(cid) != cid or "/" in cid or "\\" in cid or ".." in cid:
        return False
    return re.fullmatch(re.escape(parent) + r"-[a-z0-9]+", cid) is not None


def parse_subcards(plan: str, parent: str) -> List[SubCard]:
    """Parse the card_sizing_review sub-card markdown into SubCard rows."""
    found: List[SubCard] = []
    for m in _SUB_RE.finditer(plan or ""):
        cid = m.group("id").strip()
        body = m.group("body") or ""
        fields: Dict[str, str] = {}
        bullets: Dict[str, List[str]] = {"scope": [], "tests": []}
        current = None
        for line in body.splitlines():
            fm = _FIELD_RE.match(line.strip())
            if fm:
                key = fm.group(1).lower()
                if key.startswith("depend"):
                    key = "depends on"
                fields[key] = fm.group(2).strip()
                current = "scope" if key == "scope" else ("tests" if key == "tests" else None)
                # allow inline bullets after the label
                rest = fm.group(2).strip()
                if current and rest.startswith(("-", "*")):
                    bullets[current].append(rest.lstrip("-* ").strip())
                continue
            stripped = line.strip()
            if current and stripped.startswith(("-", "*")):
                bullets[current].append(stripped.lstrip("-* ").strip())
        depends_raw = fields.get("depends on") or ""
        depends: List[str] = []
        if depends_raw and depends_raw.lower() not in ("none", "n/a", "-"):
            depends = [p.strip() for p in re.split(r"[,;]|\band\b", depends_raw) if p.strip()]
        try:
            order = int(fields.get("order") or "0")
        except ValueError:
            order = 0
        found.append(SubCard(
            card_id=cid or f"{parent}-split{len(found)+1}",
            title=fields.get("title") or cid,
            order=order or (len(found) + 1),
            depends=depends,
            scope=bullets["scope"],
            tests=bullets["tests"],
        ))
    found.sort(key=lambda s: (s.order, s.card_id))
    return found


_MORE_DENIALS_RE = re.compile(r"^SCOPEDENIED: \S+ engine=\S+ \(\+\d+ more in the card report\)")
_DENIAL_TOTAL_RE = re.compile(r"\s+denials=\d+")


def collect_partial_work(
    worktree: Optional[str],
    jobs_dir: Optional[str],
    card: str,
    rnd: int,
    base: str = "origin/main",
    runner: Optional[Callable[[List[str], Optional[str]], Tuple[int, str]]] = None,
    max_chars: int = 24000,
) -> str:
    """Collect a bounded snapshot of commits, diff stat, and the round log tail."""
    chunks: List[str] = []
    def _run(cmd: List[str], cwd: Optional[str] = None) -> str:
        if runner is not None:
            rc, out = runner(cmd, cwd)
            return out if rc == 0 else f"(command failed rc={rc}: {out})"
        try:
            proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=30, check=False)
        except (OSError, subprocess.TimeoutExpired) as e:
            return f"(command error: {e})"
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").strip()[:400]
            return f"(command failed rc={proc.returncode}: {err})"
        return (proc.stdout or "").strip()

    if worktree and os.path.isdir(worktree):
        chunks.append("git log:\n" + (_run(["git", "log", "--oneline", f"{base}..HEAD"], worktree) or "(no commits)"))
        chunks.append("git diff --stat:\n" + (_run(["git", "diff", "--stat", f"{base}...HEAD"], worktree) or "(no diff)"))
        names = _run(["git", "diff", "--name-only", f"{base}...HEAD"], worktree)
        if names and not names.startswith("(command"):
            chunks.append("changed files:\n" + names)
        status = _run(["git", "status", "--porcelain"], worktree)
        if status and not status.startswith("(command"):
            chunks.append("uncommitted:\n" + status)
    if jobs_dir:
        log_path = os.path.join(jobs_dir, f"{card}.r{rnd}.log")
        try:
            with open(log_path, encoding="utf-8", errors="replace") as fh:
                text = fh.read()
            lines = text.splitlines()
            # Only read probes are dropped (the sandbox refuses them and the engine carries on);
            # write, exec and network denials stay in the log tail because they could be the cause.
            denied = [ln for ln in lines if ln.startswith("SCOPEDENIED:")
                      and ("op=file-read" in ln or _MORE_DENIALS_RE.match(ln))]
            # The SCOPE DONE total counts those same reads: left in, a bare "denials=126" invites the
            # reviewer to invent a story about the model walking the host. Alerts (write/exec/network) stay.
            kept = "\n".join(_DENIAL_TOTAL_RE.sub("", ln) if ln.startswith("SCOPE DONE") else ln
                             for ln in lines if ln not in denied)
            tail = kept[-8000:] if len(kept) > 8000 else kept
            chunks.append(f"round log tail ({log_path}):\n{tail}")
            if denied:
                chunks.append(
                    f"sandbox read denials: {len(denied)} line(s) omitted. Refused read probes of paths outside "
                    "the worktree do not stop the engine and are not why a round ran out of time: most are "
                    "Hermes' own start-up scans, not the model. Do not cite them as a cause; the HERMES TOOLCALLS "
                    "line in the log tail says what the model itself touched."
                )
        except OSError:
            pass
    if jobs_dir:
        try:
            with open(os.path.join(jobs_dir, f"{card}.r{rnd}.hermes.out"), encoding="utf-8", errors="replace") as fh:
                out_text = fh.read()
        except OSError:
            out_text = ""
        m = re.findall(r"Session compressed (\d+) times", out_text)
        if m:
            chunks.append(
                f"context pressure: the Hermes session was compressed {m[-1]} times. The round spent "
                "its window re-reading large files and summarizing instead of editing, which suggests sizing the "
                "sub-cards to touch one or two small files each and name the exact lines to change."
            )
    blob = "\n\n".join(chunks) or "(no partial work collected)"
    if len(blob) > max_chars:
        blob = blob[:max_chars] + "\n… [truncated]"
    return blob


def _read_card(tasks_dir: str, card: str) -> Optional[str]:
    path = os.path.join(tasks_dir, f"{card}.md")
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return None


def _header_bits(parent_text: str) -> str:
    """Keep the parent card's constraint lines (repo, data class, never-force-push, etc.)."""
    lines = []
    for line in (parent_text or "").splitlines():
        if line.startswith("# "):
            continue
        if line.startswith("## "):
            break
        if line.startswith("Engine:"):
            continue  # sub-cards get a standard hermes + claude-fallback Engine line
        if line.startswith("Depends:"):
            continue
        if line.startswith("Base:"):
            continue
        # Drop a mid-line Engine / fallback clause; the sub-card gets a standard Engine line.
        line = re.sub(
            r"\s*(?:Also\s+)?Engine:\s*[^.\n]*",
            "",
            line,
            flags=re.I,
        )
        line = re.sub(r"\s*\(fallback:\s*[^)]+\)", "", line, flags=re.I)
        lines.append(line)
    return "\n".join(lines).strip()


def render_subcard(sub: SubCard, parent: str, parent_text: str, rnd: int, review: str,
                   base: str = "main") -> str:
    depends = ", ".join(sub.depends) if sub.depends else "none"
    scope = "\n".join(f"- {s}" for s in sub.scope) or "- (see the split proposal)"
    tests = "\n".join(f"- {t}" for t in sub.tests) or "- Add tests for this sub-card's scope."
    bits = _header_bits(parent_text)
    advisory = ""
    if sub.advisory:
        advisory = "\n\n## Size advisory\n" + "\n".join(f"- {a}" for a in sub.advisory)
    review_clip = (review or "").strip()
    if len(review_clip) > 4000:
        review_clip = review_clip[:4000] + "\n… [truncated]"
    base_ref = base or "main"
    return (
        f"# {sub.card_id} — {sub.title}\n"
        f"{bits}\n"
        f"Engine: {SUBCARD_ENGINE}.\n"
        f"Base: {base_ref}.\n"
        f"Depends: {depends}.\n"
        f"\n"
        f"## Context\n"
        f"Split from `{parent}` after Hermes r{rnd} hit a job watchdog timeout or stall "
        f"(t-ref; flag `{FLAG_NAME}`). The parent is held and is not auto-released. "
        f"The first coding round is Hermes; if that round is empty or fails, fall back to "
        f"Claude (Engine: hermes (fallback: claude).).\n"
        f"\n"
        f"Claude review of the parent's partial work:\n\n{review_clip}\n"
        f"\n"
        f"## Scope\n{scope}\n"
        f"\n"
        f"## Tests\n{tests}\n"
        f"{advisory}\n"
        f"## Out of scope\n"
        f"Anything not listed in Scope, including work reserved for sibling sub-cards.\n"
    )


def annotate_size(sub: SubCard, text: str) -> None:
    est = cardsize.estimate(text)
    if est.split:
        sub.advisory.append(
            f"cardsize still flags this sub-card as large (~{est.minutes} min"
            f"{'; ' + '; '.join(est.reasons) if est.reasons else ''}); "
            "implement only the listed scope."
        )



# --- WIP branch, path validation, child worktrees -------------------------------

_BACKTICK_PATH_RE = re.compile(r"`([^`]+)`")
_BARE_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_./-])"
    r"((?:factory|ops|tests|docs|config|scripts|bin)/[A-Za-z0-9_./-]+"
    r"|[A-Za-z0-9_./-]+\.(?:py|sh|md|ya?ml|toml|json|txt|env))"
)
_NEW_MARK_RE = re.compile(
    r"\b(add|added|adding|create|created|creating|new|introduce|introduced|write|wrote)\b",
    re.I,
)
_WIP_BRANCH_RE = re.compile(r"^wip/timeout-split/[A-Za-z0-9._-]+-r\d+$")


def wip_branch_name(card: str, rnd: int) -> str:
    return f"{WIP_PREFIX}{card}-r{rnd}"


def _is_repo_path(path: str) -> bool:
    path = (path or "").strip().strip(".,;:)")
    if not path or " " in path or path.startswith(("~", "/", "http://", "https://")):
        return False
    if path.startswith("..") or os.path.isabs(path) or ".." in path.split("/"):
        return False
    # Only repo-relative paths (dir/file). Bare names like timeout_split.py are too
    # ambiguous and would fail a root-level existence check on ordinary splits.
    return "/" in path


_SYMBOL_SUFFIX_RE = re.compile(r"(?:::|:|#).*$")


def normalize_ref(ref: str) -> str:
    """The file path of a reference such as ``factory/x.py:func`` or ``factory/x.py::Cls.m``.

    A split must be refused only for a missing *file*, never for a symbol, a line number or a
    pytest node id after the path. Symbols are not checked at all.
    """
    return _SYMBOL_SUFFIX_RE.sub("", (ref or "").strip().strip(".,;:)")).strip()


_IMPLIED_EXTENSIONS = (".py", ".sh", ".md", ".yaml", ".yml", ".json", ".toml")


def path_exists(root: str, rel: str) -> bool:
    """True when ``rel`` exists under ``root``, tolerating a missing extension or a glob.

    ``tests/test_pr_description`` matches ``tests/test_pr_description.py`` (one of the implied
    extensions, exactly; a sibling such as ``test_pr_description_x.py`` does not count), and
    ``tests/test_x*.py`` matches by glob.  Nothing outside ``root`` ever matches.
    """
    if not rel or ".." in rel.replace("\\", "/").split("/") or os.path.isabs(rel):
        return False
    real_root = os.path.realpath(root)

    def inside(path: str) -> bool:
        real = os.path.realpath(path)
        return real == real_root or real.startswith(real_root + os.sep)

    full = os.path.join(root, rel)
    if os.path.lexists(full):
        return inside(full)
    if any(ch in os.path.basename(rel) for ch in "*?["):
        return any(inside(m) for m in glob.glob(full))
    if not os.path.splitext(os.path.basename(rel))[1]:
        return any(os.path.isfile(full + ext) and inside(full + ext) for ext in _IMPLIED_EXTENSIONS)
    return False


def classify_referenced_paths(lines: Sequence[str]) -> Tuple[set, set]:
    """Split mentioned repo paths into (must_exist, marked_new)."""
    existing: set = set()
    new: set = set()
    for raw in lines or []:
        line = raw or ""
        found: List[str] = []
        spans = []
        for m in _BACKTICK_PATH_RE.finditer(line):
            cand = normalize_ref(m.group(1))
            if _is_repo_path(cand):
                spans.append(m.span())
                if cand not in found:
                    found.append(cand)
        for m in _BARE_PATH_RE.finditer(line):
            # Already read whole from its backticks (a glob such as `tests/test_x_*.py` would
            # otherwise be cut at the star), or a glob written without backticks. A trailing
            # '?' is ordinary punctuation, so the path is still checked; '?' inside a name
            # (tests/test_q?.py) is a glob.
            nxt = line[m.end():m.end() + 2]
            is_glob = nxt[:1] in ("*", "[") or (nxt[:1] == "?" and re.match(r"[A-Za-z0-9_./-]", nxt[1:]))
            if any(a <= m.start() < b for a, b in spans) or is_glob:
                continue
            cand = normalize_ref(m.group(1))
            if _is_repo_path(cand) and cand not in found:
                found.append(cand)
        marks_new = bool(_NEW_MARK_RE.search(line)) or "new file" in line.lower() or "marked as new" in line.lower()
        for cand in found:
            (new if marks_new else existing).add(cand)
    new -= existing
    return existing, new


def validate_subcard_paths(subcards: Sequence[SubCard], worktree: Optional[str]) -> List[str]:
    """Return error strings for existing-path references missing from the worktree."""
    errors: List[str] = []
    root = worktree or ""
    if not root or not os.path.isdir(root):
        # An unknown worktree is never a reason to refuse a split; apply() logs the skip.
        return errors
    for sub in subcards:
        existing, _new = classify_referenced_paths(list(sub.scope) + list(sub.tests))
        for rel in sorted(existing):
            if path_exists(root, rel):
                continue
            errors.append(
                f"{sub.card_id} references {rel} which does not exist in the worktree "
                "(mark the path as new if this card should create it)"
            )
    return errors


def _skip_wip_path(rel: str) -> bool:
    name = os.path.basename(rel)
    if name.endswith(".bak") or ".bak." in name or ".bak-before-" in name:
        return True
    if name.endswith("~") or name == ".env" or name.startswith(".env."):
        return True
    return False


def _git(worktree: str, args: Sequence[str],
         runner: Optional[Callable[[List[str], Optional[str]], Tuple[int, str]]] = None,
         timeout: int = 30) -> Tuple[int, str]:
    cmd = ["git", *args]
    if runner is not None:
        return runner(cmd, worktree)
    try:
        proc = subprocess.run(cmd, cwd=worktree, capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, str(e)
    return proc.returncode, ((proc.stdout or "") + (proc.stderr or "")).strip()


def save_partial_wip(
    worktree: Optional[str],
    card: str,
    rnd: int,
    runner: Optional[Callable[[List[str], Optional[str]], Tuple[int, str]]] = None,
    pusher: Optional[Callable[[str, str], bool]] = None,
) -> Optional[str]:
    """Commit uncommitted parent work onto ``wip/timeout-split/<card>-rN``.

    Never uses ``reset --hard`` or ``push --force``. ``.bak`` and ``.env`` files
    are not staged. Returns the branch name, or None when there is nothing to
    save (clean tree on main).
    """
    if not worktree or not os.path.exists(os.path.join(worktree, ".git")):
        return None
    branch = wip_branch_name(card, rnd)
    if not _WIP_BRANCH_RE.fullmatch(branch):
        return None
    rc, head = _git(worktree, ["rev-parse", "--abbrev-ref", "HEAD"], runner)
    if rc != 0:
        return None
    current = (head or "").strip()
    rc, status = _git(worktree, ["status", "--porcelain"], runner)
    if rc != 0:
        return None
    dirty_lines = [ln for ln in (status or "").splitlines() if ln.strip() and not _skip_wip_path(ln[3:].strip())]
    dirty = bool(dirty_lines)

    def _main_tip() -> str:
        for cand in ("main", "origin/main"):
            rc_m, out = _git(worktree, ["rev-parse", "--verify", "-q", cand], runner)
            if rc_m == 0 and out.strip():
                return out.strip()
        return ""

    def _point_branch(commit: str) -> None:
        # Local pointer only (not a force-push). Leaves the current branch in place.
        rc_b, _ = _git(worktree, ["show-ref", "--verify", "--quiet", f"refs/heads/{branch}"], runner)
        if rc_b == 0:
            _git(worktree, ["update-ref", f"refs/heads/{branch}", commit], runner)
        else:
            _git(worktree, ["branch", branch, commit], runner)

    # Snapshot dirty work onto the WIP branch without moving the current branch
    # (the parent stays on card/<parent> or main; main is never advanced).
    tip = None
    if dirty:
        _git(worktree, ["add", "-u"], runner)
        rc, staged = _git(worktree, ["diff", "--cached", "--name-only"], runner)
        for rel in (staged or "").splitlines():
            rel = rel.strip()
            if rel and _skip_wip_path(rel):
                _git(worktree, ["reset", "-q", "HEAD", "--", rel], runner)
        rc, untracked = _git(worktree, ["ls-files", "--others", "--exclude-standard"], runner)
        for rel in (untracked or "").splitlines():
            rel = rel.strip()
            if rel and not _skip_wip_path(rel):
                _git(worktree, ["add", "--", rel], runner)
        rc, tree = _git(worktree, ["write-tree"], runner)
        # Restore the parent index; the working tree is left as it was (dirty).
        _git(worktree, ["reset", "-q"], runner)
        if rc != 0 or not (tree or "").strip():
            return None
        tree = tree.strip()
        rc_w, existing_tree = _git(worktree, ["rev-parse", "-q", f"{branch}^{{tree}}"], runner)
        if rc_w == 0 and existing_tree.strip() == tree:
            tip = None  # already saved; still return the branch below
        else:
            rc_ht, head_tree = _git(worktree, ["rev-parse", "HEAD^{tree}"], runner)
            if rc_ht == 0 and head_tree.strip() == tree:
                pass  # staged tree equals HEAD; fall through to point at HEAD if not on main
            else:
                msg = f"WIP: uncommitted work from {card} r{rnd} (timeout-split)"
                crc, commit = _git(worktree, ["commit-tree", tree, "-p", "HEAD", "-m", msg], runner)
                if crc != 0 or not (commit or "").strip():
                    return None
                tip = commit.strip()
                _point_branch(tip)

    if tip is None:
        rc_head, head = _git(worktree, ["rev-parse", "HEAD"], runner)
        if rc_head != 0:
            return None
        main_tip = _main_tip()
        if main_tip and head.strip() == main_tip and not dirty:
            return None
        # Already-saved WIP, or a clean card branch ahead of main.
        rc_w, _ = _git(worktree, ["show-ref", "--verify", "--quiet", f"refs/heads/{branch}"], runner)
        if rc_w != 0:
            _point_branch(head.strip())

    if pusher is not None:
        pusher(worktree, branch)
    else:
        # Best-effort, never force-push. A missing origin is not a failure; local
        # child worktrees can still be created from this branch.
        _git(worktree, ["push", "-u", "origin", branch], runner)

    return branch


DEFAULT_WORKTREE_ROOT = "~/code/factory-wt"

# config/targets.yaml used to resolve a card's worktree when the caller passes none.
# None => FACTORY_TARGETS_CONFIG (the override factory-job.sh honours), else the repo file.
TARGETS_CONFIG: Optional[str] = None
_CARD_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_REPO_LINE_RE = re.compile(r"^Repo:\s+([A-Za-z0-9_./-]+)", re.M)


def resolve_worktree(card: str, card_text: str, config_path: Optional[str] = None) -> Optional[str]:
    """The card's worktree as factory-job.sh resolves it, or None when it is not on disk.

    The first ``Repo:`` line goes through ``factory.targets.resolve`` (no Repo: line means
    the default target), giving ``<root>/<card>`` for the default target and
    ``<root>/<target>/<card>`` for any other listed target. Unlisted repos give None.
    """
    if not card or not _CARD_ID_RE.fullmatch(card) or ".." in card:
        return None
    from pathlib import Path

    from factory import targets

    cfg = config_path or TARGETS_CONFIG or os.environ.get("FACTORY_TARGETS_CONFIG") or str(targets.CONFIG_PATH)
    m = _REPO_LINE_RE.search(card_text or "")
    try:
        repo = m.group(1).rstrip(".") if m else str(targets._load(Path(cfg)).get("default") or "")
        if not repo:
            return None
        wt = str(targets.resolve(repo, card=card, config_path=Path(cfg)).worktree_dir)
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return wt if os.path.isdir(wt) else None


def _splits_dir(tasks_dir: str) -> str:
    return os.path.join(tasks_dir, "..", "splits")


def _refusal_record_path(tasks_dir: str, card: str, rnd: int) -> str:
    return os.path.join(_splits_dir(tasks_dir), f"{card}.r{rnd}.refused")


def _inputs_key(card: str, rnd: int, parent_text: str, worktree: Optional[str]) -> str:
    """Hash of the split's inputs: the card text and the worktree it was checked against.

    The WIP Base: line a continuation adds is ignored. The partial-work snapshot is not part
    of the key: it is fixed for a finished round, and its ``origin/main..HEAD`` view moves with
    every fetch, which must not count as a change.
    """
    import hashlib

    base_line = f"Base: {wip_branch_name(card, rnd)}."
    text = "\n".join(ln for ln in (parent_text or "").splitlines() if ln.strip() != base_line)
    blob = "\0".join([text, worktree or ""])
    return hashlib.sha256(blob.encode("utf-8", "replace")).hexdigest()


def _already_refused(tasks_dir: str, card: str, rnd: int, key: str) -> bool:
    try:
        with open(_refusal_record_path(tasks_dir, card, rnd), encoding="utf-8") as f:
            return f.readline().strip() == key
    except OSError:
        return False


def _record_refusal(tasks_dir: str, card: str, rnd: int, key: str, reason: str) -> None:
    path = _refusal_record_path(tasks_dir, card, rnd)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(f"{key}\n{time.strftime('%F %T')} {reason}\n")
    except OSError:
        pass


def clear_refusal(tasks_dir: str, card: str, rnd: int) -> None:
    """Forget a recorded refusal so the next tick retries (the continuation was not queued)."""
    try:
        os.remove(_refusal_record_path(tasks_dir, card, rnd))
    except OSError:
        pass


def set_parent_base(tasks_dir: str, card: str, wip_branch: str) -> bool:
    """Add ``Base: <wip_branch>.`` to the parent's header so its next worktree starts there.

    The line goes right after the ``# `` title; ``card_base.parse_base`` lets a WIP base in the
    header win over a ``Base: main.`` clause. The old text is kept in ``<card>.md.bak-before-
    timeout-split-continue-<ts>``. Idempotent.
    """
    if not _WIP_BRANCH_RE.fullmatch(wip_branch or ""):
        return False
    path = os.path.join(tasks_dir, f"{card}.md")
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return False
    line = f"Base: {wip_branch}."
    if line in text.splitlines():
        return True
    lines = text.splitlines(keepends=True)
    at = 1 if lines and lines[0].startswith("# ") else 0
    lines.insert(at, line + "\n")
    try:
        with open(f"{path}.bak-before-timeout-split-continue-{time.strftime('%Y%m%d-%H%M%S')}", "w",
                  encoding="utf-8") as f:
            f.write(text)
        with open(path, "w", encoding="utf-8") as f:
            f.write("".join(lines))
    except OSError:
        return False
    return True


def child_worktree_root(parent_worktree: Optional[str]) -> str:
    """Directory that holds the parent's worktree, which is where children belong.

    factory-job.sh resolves a card's worktree as ``<root>/<card>`` for this repo and
    ``<root>/<target>/<card>`` for a target repo, so siblings of the parent worktree
    are exactly where each child job will look. Falls back to the default root.
    """
    if parent_worktree:
        parent = os.path.dirname(os.path.abspath(os.path.expanduser(parent_worktree)).rstrip(os.sep))
        if parent and parent != os.sep:
            return parent
    return os.path.expanduser(DEFAULT_WORKTREE_ROOT)


def prepare_child_worktrees(
    repo: str,
    children: Sequence[str],
    start_ref: str,
    worktree_root: str,
    runner: Optional[Callable[[List[str], Optional[str]], Tuple[int, str]]] = None,
) -> List[str]:
    """Create ``worktree_root/<child>`` on ``card/<child>`` from *start_ref* if missing."""
    created: List[str] = []
    if not repo or not worktree_root or not start_ref:
        return created
    os.makedirs(worktree_root, exist_ok=True)
    for cid in children:
        dest = os.path.join(worktree_root, cid)
        if os.path.isdir(dest):
            continue
        cmd = ["git", "worktree", "add", "-q", "-b", f"card/{cid}", dest, start_ref]
        if runner is not None:
            rc, _ = runner(cmd, repo)
        else:
            try:
                proc = subprocess.run(cmd, cwd=repo, capture_output=True, text=True, timeout=30, check=False)
                rc = proc.returncode
            except (OSError, subprocess.TimeoutExpired):
                rc = 1
        if rc == 0:
            created.append(dest)
    return created


# Auth failures only (same signatures as factory/s0/card_intake_plan.py). Quota and
# timeouts must not take the token-file path: it is the same account.
_AUTH_FAIL_RE = re.compile(
    r"oauth token (has )?expired|not logged in|invalid api key|"
    r"please run /login|failed to authenticate|authentication_error",
    re.I,
)


def claude_token_file() -> str:
    """``~/.hermes/secrets/claude-token``, or ``FACTORY_CLAUDE_TOKEN_FILE`` if set."""
    override = os.environ.get("FACTORY_CLAUDE_TOKEN_FILE")
    if override:
        return override
    return os.path.join(os.path.expanduser("~"), ".hermes", "secrets", "claude-token")


def read_claude_token(path: Optional[str] = None) -> Optional[str]:
    """Read the secret file the same way as factory-job.sh (``tr -d '[:space:]'``).

    The file may wrap mid-token; ``.strip()`` alone leaves a line break and Claude
    rejects the Authorization header. Never log or return whitespace-preserving
    copies of the value to callers that might print it; this returns the compact
    token or None.
    """
    path = path if path is not None else claude_token_file()
    try:
        with open(path, encoding="utf-8") as f:
            token = "".join(f.read().split())
    except OSError:
        return None
    return token or None


def _run_claude_prompt(prompt: str, env: Optional[Dict[str, str]] = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["claude", "-p", "--tools", ""],
        input=prompt,
        capture_output=True,
        text=True,
        timeout=CLAUDE_TIMEOUT_S,
        check=False,
        env=env,
    )


def claude_auth_tokenfile_first(token_file: Optional[str] = None) -> bool:
    """True when ``FACTORY_CLAUDE_AUTH=tokenfile`` and the token file is non-empty."""
    if os.environ.get("FACTORY_CLAUDE_AUTH", "").strip() != "tokenfile":
        return False
    path = token_file if token_file is not None else claude_token_file()
    return read_claude_token(path) is not None


def _claude_cli_ok(proc: subprocess.CompletedProcess) -> bool:
    err = f"{proc.stderr or ''} {proc.stdout or ''}"
    return bool(proc.returncode == 0 and (proc.stdout or "").strip() and not _AUTH_FAIL_RE.search(err))


def _claude_cli_auth_fail(proc: subprocess.CompletedProcess) -> bool:
    err = f"{proc.stderr or ''} {proc.stdout or ''}"
    return bool(_AUTH_FAIL_RE.search(err))


def call_claude_cli(
    prompt: str,
    *,
    run_fn: Optional[Callable[..., subprocess.CompletedProcess]] = None,
    token_file: Optional[str] = None,
) -> Optional[str]:
    """Native ``claude -p`` first; secret-file fallback on auth failure only.

    When ``FACTORY_CLAUDE_AUTH=tokenfile`` and the token file is non-empty, the
    secret-file call goes first and native login is the auth-error fallback.
    Matches intake planning and ``hermes-cron-claude-tokenfile-fallback``.
    Never echoes, logs, or stores the token. No retry on timeout or quota.
    """
    run = run_fn or _run_claude_prompt
    path = token_file if token_file is not None else claude_token_file()
    tokenfile_first = claude_auth_tokenfile_first(path)

    def _token_env() -> Optional[Dict[str, str]]:
        token = read_claude_token(path)
        if not token:
            return None
        return dict(os.environ, CLAUDE_CODE_OAUTH_TOKEN=token)

    def _run(env: Optional[Dict[str, str]]) -> Optional[subprocess.CompletedProcess]:
        try:
            return run(prompt, env)
        except (OSError, subprocess.TimeoutExpired):
            return None

    if tokenfile_first:
        env = _token_env()
        if env is not None:
            proc = _run(env)
            if proc is None:
                return None
            if _claude_cli_ok(proc):
                return proc.stdout
            if not _claude_cli_auth_fail(proc):
                return proc.stdout if proc.returncode == 0 else None
            proc = _run(None)
            if proc is None:
                return None
            if _claude_cli_ok(proc):
                return proc.stdout
            return proc.stdout if proc.returncode == 0 else None

    proc = _run(None)
    if proc is None:
        return None
    if _claude_cli_ok(proc):
        return proc.stdout
    if not _claude_cli_auth_fail(proc):
        return proc.stdout if proc.returncode == 0 else None
    env = _token_env()
    if env is None:
        return None
    proc = _run(env)
    if proc is None:
        return None
    if proc.returncode == 0 and (proc.stdout or "").strip():
        return proc.stdout
    return None


def _call_claude(prompt: str, claude_fn: Optional[Callable[[str], Optional[str]]]) -> Optional[str]:
    if claude_fn is not None:
        return claude_fn(prompt)
    return call_claude_cli(prompt)


def _write_proposal(tasks_dir: str, card: str, plan: str, review: str, subcards: Sequence[SubCard],
                    refused: Optional[Sequence[str]] = None, notes: Sequence[str] = ()) -> Optional[str]:
    proposal_dir = _splits_dir(tasks_dir)
    fpath = os.path.join(proposal_dir, f"{card}.timeout-split.md")
    if refused is not None:
        status = [
            "Status: REFUSED. No sub-cards were written. The proposal is kept so the plan is recoverable.",
            "",
            "## Refusal reason",
            *[f"- {e}" for e in refused],
        ]
    else:
        status = [
            "The parent card is held. Sub-cards were written and queued on engine hermes.",
            "They are not auto-started on Claude.",
        ]
    lines = [
        f"# Timeout split for {card}",
        f"Generated: {time.strftime('%F %T')} by timeout_split (t-ref)",
        "",
        *status,
        "",
        *([*(f"- {n}" for n in notes), ""] if notes else []),
        "## Claude review",
        review or "_no review text_",
        "",
        "## Proposed sub-cards",
        plan or "_no plan_",
        "",
        "## Written",
        "(none)" if refused is not None else (", ".join(s.card_id for s in subcards) or "(none)"),
        "",
    ]
    try:
        os.makedirs(proposal_dir, exist_ok=True)
        with open(fpath, "w", encoding="utf-8") as f:
            f.write("\n".join(lines))
        return os.path.abspath(fpath)
    except OSError:
        return None


def _bad_ids(card: str, subcards: Sequence[SubCard], tasks_dir: str) -> List[str]:
    bad: List[str] = []
    for sub in subcards:
        if not valid_subcard_id(card, sub.card_id):
            bad.append(f"{sub.card_id!r} is not a safe id (must be {card}-<slug>)")
        elif os.path.exists(os.path.join(tasks_dir, f"{sub.card_id}.md")):
            bad.append(f"{sub.card_id} already exists")
    return bad


def _refuse(card: str, rnd: int, tasks_dir: str, parent_text: str, worktree: Optional[str],
            raw: Optional[str], plan: str, subcards: List[SubCard], errors: List[str],
            wip_branch: Optional[str], notes: List[str], inputs_key: str) -> SplitResult:
    """A split still refused after the revision pass: keep the proposal, never dead-end.

    Within the parent's round cap the parent is not held; ``continuation`` asks the caller to
    queue one more parent round on hermes, starting from the saved WIP branch (the parent's
    ``Base:`` line). At the cap the parent is held as before; no cap is raised.
    """
    from factory.runner.coder_fallback import _round_cap

    proposal = _write_proposal(tasks_dir, card, plan, raw or "", subcards, refused=errors, notes=notes)
    reason = "refused split: " + "; ".join(errors)
    cap = _round_cap(card, tasks_dir)
    held: List[str] = []
    continuation = rnd + 1 <= cap
    if continuation:
        if wip_branch:
            set_parent_base(tasks_dir, card, wip_branch)
        reason += f"; parent continues on hermes r{rnd + 1}" + (f" from {wip_branch}" if wip_branch else "")
    else:
        from factory.inbox.processor import place_hold
        place_hold(card, tasks_dir, "timeout_split")
        held = [card]
        reason += f"; round cap {cap} reached, parent held"
    _record_refusal(tasks_dir, card, rnd, inputs_key, reason)
    return SplitResult(
        ok=False, reason=reason, verdict="SPLIT", subcards=subcards, proposal_path=proposal,
        held=held, wip_branch=wip_branch, continuation=continuation, notes=notes,
    )


def apply(
    card: str,
    rnd: int,
    status: str,
    tasks_dir: str,
    jobs_dir: Optional[str] = None,
    worktree: Optional[str] = None,
    inbox_dir: Optional[str] = None,
    flags_path: Optional[str] = None,
    claude_fn: Optional[Callable[[str], Optional[str]]] = None,
    runner: Optional[Callable[[List[str], Optional[str]], Tuple[int, str]]] = None,
    worktree_root: Optional[str] = None,
    pusher: Optional[Callable[[str, str], bool]] = None,
) -> SplitResult:
    """Review partial work, write sub-cards, hold the parent, queue children on hermes.

    Returns a SplitResult. ``ok`` is True only when at least one sub-card was
    written and released to the inbox queue. Failures never queue a Claude coder.
    Parent uncommitted work is saved to a WIP branch first; children get
    ``Engine: hermes (fallback: claude).`` and ``Base:`` that branch.
    """
    if not should_split("hermes", "timeout", flags_path):
        return SplitResult(ok=False, reason="hermes_timeout_split is off")
    parent_text = _read_card(tasks_dir, card)
    if not parent_text:
        return SplitResult(ok=False, reason=f"parent card file missing: {card}.md")
    notes: List[str] = []
    if not worktree:
        # The orchestrator tick passes no worktree; resolve it the way factory-job.sh does.
        worktree = resolve_worktree(card, parent_text)
    inputs_key = _inputs_key(card, rnd, parent_text, worktree)
    if _already_refused(tasks_dir, card, rnd, inputs_key):
        return SplitResult(
            ok=False, already_refused=True,
            reason=(f"timeout split for r{rnd} was already refused with the same card text and worktree; "
                    "not re-run, no new hold"),
        )
    partial = collect_partial_work(worktree, jobs_dir, card, rnd, runner=runner)
    prompt = _PROMPT.format(card_text=parent_text, round=rnd, status=status, partial=partial)
    raw = _call_claude(prompt, claude_fn)
    verdict, plan = parse_review(raw)
    # Accept DONE as a distinct bare/VERDICT token.
    if verdict is None and raw:
        m = re.search(r"^\s*VERDICT:\s*(DONE)\s*$", raw, re.M)
        if m:
            verdict, plan = "DONE", raw[m.end():].strip()
        elif raw.strip().upper().startswith("DONE"):
            verdict, plan = "DONE", raw.strip()[4:].strip()
    if verdict is None:
        from factory.inbox.processor import place_hold
        place_hold(card, tasks_dir, "timeout_split")
        return SplitResult(ok=False, reason="Claude timeout-split review unavailable or had no verdict; parent held, no Claude coder queued", verdict=verdict, held=[card])
    if verdict == "DONE":
        from factory.inbox.processor import place_hold
        place_hold(card, tasks_dir, "timeout_split")
        return SplitResult(
            ok=False,
            reason="Claude review of partial work reported DONE (nothing left to split); parent held, no Claude coder queued",
            verdict=verdict,
            held=[card],
        )
    if verdict != "SPLIT":
        from factory.inbox.processor import place_hold
        place_hold(card, tasks_dir, "timeout_split")
        return SplitResult(ok=False, reason=f"unexpected verdict {verdict!r}; parent held, no Claude coder queued", verdict=verdict, held=[card])
    subcards = parse_subcards(plan, card)
    if not subcards:
        from factory.inbox.processor import place_hold
        place_hold(card, tasks_dir, "timeout_split")
        return SplitResult(ok=False, reason="VERDICT: SPLIT but no sub-cards could be parsed", verdict=verdict, held=[card])
    bad = _bad_ids(card, subcards, tasks_dir)
    if bad:
        from factory.inbox.processor import place_hold
        place_hold(card, tasks_dir, "timeout_split")
        return SplitResult(ok=False, reason="refused unsafe or existing sub-card ids: " + "; ".join(bad), verdict=verdict, held=[card], subcards=subcards)
    wip_branch = save_partial_wip(worktree, card, rnd, runner=runner, pusher=pusher)
    if not worktree or not os.path.isdir(worktree):
        notes.append("path check skipped: worktree not found")
        print(f"timeout-split {card} r{rnd}: path check skipped: worktree not found", file=sys.stderr)
    path_errors = validate_subcard_paths(subcards, worktree)
    if path_errors:
        # One revision pass: Claude marks each missing path as new or corrects it. The revised
        # split goes through the same id and path checks, so a typo is still refused.
        revised = _call_claude(
            _REVISION_PROMPT.format(errors="\n".join(f"- {e}" for e in path_errors),
                                    prompt=prompt, previous=raw or ""),
            claude_fn,
        )
        r_verdict, r_plan = parse_review(revised)
        r_subs = parse_subcards(r_plan, card) if r_verdict == "SPLIT" else []
        if not r_subs:
            r_errors = path_errors + ["the one revision pass was unavailable or proposed no split"]
        else:
            r_errors = _bad_ids(card, r_subs, tasks_dir) or validate_subcard_paths(r_subs, worktree)
        if r_errors:
            if r_subs:
                raw, plan, subcards = revised, r_plan, r_subs
            return _refuse(card, rnd, tasks_dir, parent_text, worktree, raw, plan, subcards,
                           r_errors, wip_branch, notes, inputs_key)
        notes.append("accepted after one revision pass; first attempt referenced missing paths: "
                     + "; ".join(path_errors))
        raw, plan, subcards = revised, r_plan, r_subs
    base = wip_branch or "main"
    written: List[str] = []
    for sub in subcards:
        text = render_subcard(sub, card, parent_text, rnd, raw or plan, base=base)
        annotate_size(sub, text)
        if sub.advisory:
            text = render_subcard(sub, card, parent_text, rnd, raw or plan, base=base)
        path = os.path.join(tasks_dir, f"{sub.card_id}.md")
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write(text)
            written.append(sub.card_id)
        except OSError as e:
            return SplitResult(ok=False, reason=f"failed writing {path}: {e}", verdict=verdict, written=written, subcards=subcards, wip_branch=wip_branch)
    if written and wip_branch and worktree:
        root = worktree_root if worktree_root is not None else child_worktree_root(worktree)
        prepare_child_worktrees(worktree, written, wip_branch, root, runner=runner)
    proposal = _write_proposal(tasks_dir, card, plan, raw or "", subcards, notes=notes)
    queued: List[str] = []
    held: List[str] = [card]
    if inbox_dir:
        try:
            from factory.inbox.processor import apply_decision
            from factory.inbox.schema import Decision
            order = "sequential" if any(s.depends for s in subcards) or len(subcards) > 1 else "listed"
            decision = Decision(release=written, hold=[card], order=order, rebase_to="main")
            out = apply_decision(decision, source=f"timeout-split:{card}:r{rnd}", tasks_dir=tasks_dir, inbox_dir=inbox_dir, replaces=card)
            queued = list(written)
            held = list(out.get("new_holds") or [card])
        except Exception as e:
            # Sub-cards are on disk; hold the parent even if the queue write fails.
            from factory.inbox.processor import place_hold
            place_hold(card, tasks_dir, "timeout_split")
            return SplitResult(
                ok=False,
                reason=f"sub-cards written but inbox queue failed: {e}",
                verdict=verdict,
                subcards=subcards,
                proposal_path=proposal,
                written=written,
                held=[card],
                wip_branch=wip_branch,
            )
    else:
        from factory.inbox.processor import place_hold
        place_hold(card, tasks_dir, "timeout_split")
        return SplitResult(
            ok=False,
            reason="sub-cards written but no inbox_dir provided; parent held, not queued",
            verdict=verdict,
            subcards=subcards,
            proposal_path=proposal,
            written=written,
            held=[card],
            wip_branch=wip_branch,
        )
    reason = f"split {card} into {', '.join(written)} queued on hermes with Claude fallback; parent held"
    if wip_branch:
        reason += f"; children based on {wip_branch}"
    return SplitResult(
        ok=True,
        reason=reason,
        verdict=verdict,
        subcards=subcards,
        proposal_path=proposal,
        written=written,
        queued=written,
        held=held,
        wip_branch=wip_branch,
    )
