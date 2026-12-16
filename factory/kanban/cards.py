"""Card metadata, state derivation, and board column mapping.

Parses tasks/<card>.md, tracks dependencies and execution state from
jobs/<card>.rN.status and git log, and maps states to Hermes kanban columns.
"""
from __future__ import annotations

import glob
import os
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple


@dataclass
class CardMetadata:
    """Parsed metadata for a factory task card."""
    card: str
    order: int = 999999
    depends: List[str] = field(default_factory=list)
    data_class: str = "O"
    engine_allowlist: List[str] = field(default_factory=list)


COLUMN_MAPPING: Dict[str, str] = {
    "merged": "done",
    "superseded": "done",
    "held": "scheduled",
    "board-held": "blocked",
    "queued": "ready",
    "ready": "ready",
    "building": "running",
    "running": "running",
    "in-review": "review",
    "approved": "review",
    "changes-requested": "review",
    "review": "review",
    "blocked": "blocked",
    "stuck": "blocked",
    "failed": "blocked",
    "failed_empty_round": "blocked",
}


def map_card_state_to_column(state_key: str) -> str:
    """Map derived card state to Hermes kanban board column."""
    return COLUMN_MAPPING.get(state_key.lower(), "blocked")


# Tokens that look like card ids but are not cards (prose / tool names).
_IGNORED_DEP_TOKENS = frozenset({
    "card-id", "card-ids", "card-order",
    "factory-card", "factory-cards", "factory-orchestrator",
    "factory-inbox",
})
# DEPENDENCY: requires a colon so mid-sentence "dependency order through factory-inbox"
# is not treated as a Depends line. Other triggers keep the existing forms.
_DEP_TRIGGER_RE = re.compile(
    r"(?:DEPENDENCY\s*:\s*|(?:Depends(?:\s+on)?|Dependencies|Chain\s+after|"
    r"HELD\s+until|Runs?\s+(?:only\s+)?after)\b[:\s]*)([^.\n]+)",
    re.IGNORECASE,
)
# Colon branch has no trailing \b: after "DEPENDENCY:" a space is also a
# non-word character, so \b would miss a normal "DEPENDENCY: see notes. factory-3"
# header and skip the line-start fallback.
_DEP_LINE_START_RE = re.compile(
    r"^(?:DEPENDENCY\s*:|(?:Depends(?:\s+on)?|Dependencies|Chain after|HELD until|run only after)\b)",
    re.IGNORECASE,
)


def parse_card_metadata(card: str, content: str) -> CardMetadata:
    """Parse task header for order, dependencies, data class, and engine allowlist."""
    order = 999999
    m_card_order = re.search(r"(\d+)", card)
    if m_card_order:
        order = int(m_card_order.group(1))

    depends: List[str] = []
    data_class = "O"
    allowlist: List[str] = []

    lines = content.splitlines()[:30]
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue

        # Stop parsing header if we reach a body section or numbered list item
        if re.match(r"^(?:Build|Acceptance|Files|Source to read|\d+\.)\b", stripped, re.IGNORECASE):
            break

        # Explicit Order: N
        m_order = re.search(r"^[#\s]*Order:\s*(\d+)", stripped, re.IGNORECASE)
        if m_order:
            order = int(m_order.group(1))

        # Data class: O/P
        m_class = re.search(r"Data class:\s*([OPop])", stripped, re.IGNORECASE)
        if m_class:
            data_class = m_class.group(1).upper()

        # Dependencies: explicit Depends: / DEPENDENCY: / Chain after / etc.
        # "dependency" as a common noun (no colon) is not a trigger.
        dep_matches = _DEP_TRIGGER_RE.finditer(stripped)
        for dm in dep_matches:
            found = re.findall(r"\b(?:factory-[a-zA-Z0-9_-]+|card-\d+[a-zA-Z0-9_-]*)\b", dm.group(1))
            for dep in found:
                if dep.lower() in _IGNORED_DEP_TOKENS:
                    continue
                if dep != card and dep not in depends:
                    depends.append(dep)

        if not depends and bool(_DEP_LINE_START_RE.search(stripped)):
            found = re.findall(r"\b(?:factory-[a-zA-Z0-9_-]+|card-\d+[a-zA-Z0-9_-]*)\b", stripped)
            for dep in found:
                if dep.lower() in _IGNORED_DEP_TOKENS:
                    continue
                if dep != card and dep not in depends:
                    depends.append(dep)

        # Engine allowlist / constraints
        m_allow = re.search(r"allowlist[:\s]+([a-zA-Z0-9, ]+)", stripped, re.IGNORECASE)
        if m_allow:
            for token in re.split(r"[, ]+", m_allow.group(1)):
                tok = token.strip().lower()
                if tok in ("hermes", "strands", "agy", "antigravity", "claude"):
                    if tok == "antigravity":
                        tok = "agy"
                    if tok not in allowlist:
                        allowlist.append(tok)

        # Direct Engine: header (e.g. Engine: hermes (local) or Engine: agy)
        # The value ends at ";" or a sentence-ending "." so trailing prose
        # (e.g. "Base: main. do not use agy") cannot widen the allowlist.
        m_engine = re.search(r"\bEngine:\s*(.+?)(?:;|\.(?:\s|$)|$)", stripped, re.IGNORECASE)
        if m_engine:
            eng_val = m_engine.group(1).strip().lower()
            if "allowlist" not in stripped.lower():
                if re.search(r"^hermes(?:\s*\(local\))?$", eng_val):
                    allowlist = ["hermes"]
                elif re.search(r"^agy(?:\s*\(.*\))?$", eng_val):
                    allowlist = ["agy"]
                elif re.search(r"^claude(?:\s*\(.*\))?$", eng_val):
                    allowlist = ["claude"]
                elif re.search(r"^strands(?:\s*\(.*\))?$", eng_val) and "preferred" not in eng_val:
                    allowlist = ["strands"]
                else:
                    for eng_cand in ("strands", "hermes", "agy", "claude"):
                        if re.search(rf"\b{eng_cand}\b", eng_val) and eng_cand not in allowlist:
                            allowlist.append(eng_cand)
            # Explicit "<engine> allowed" clauses later on the Engine: line
            for m_ok in re.finditer(r"(?<!never )(?<!not )\b(strands|hermes|agy|claude)\s+allowed\b", stripped, re.IGNORECASE):
                eng_ok = m_ok.group(1).lower()
                if eng_ok not in allowlist:
                    allowlist.append(eng_ok)

        is_header = stripped.startswith("#") or bool(
            re.match(r"^(?:engine|data\s+class|allowlist|repo|base|order|depends|dependencies)\b", stripped, re.IGNORECASE)
        )
        if is_header:
            if re.search(r"hermes\s*\(local\)\s*only", stripped, re.IGNORECASE):
                allowlist = ["hermes"]
            elif re.search(r"never\s+agy", stripped, re.IGNORECASE):
                allowlist = [e for e in (allowlist or ["strands", "hermes"]) if e not in ("agy", "antigravity")]

    if data_class == "P":
        allowlist = [e for e in (allowlist or ["strands", "hermes"]) if e not in ("agy", "antigravity")]

    return CardMetadata(
        card=card,
        order=order,
        depends=depends,
        data_class=data_class,
        engine_allowlist=allowlist,
    )


def load_card_metadata(card: str, tasks_dir: str) -> Optional[CardMetadata]:
    """Read tasks/<card>.md and parse metadata."""
    md_path = os.path.join(tasks_dir, f"{card}.md")
    if not os.path.exists(md_path):
        return None
    try:
        with open(md_path, encoding="utf-8", errors="ignore") as f:
            content = f.read()
        return parse_card_metadata(card, content)
    except Exception:
        return None


_CARD_PR_RE = re.compile(r"Merge pull request #\d+ from \S+/card/([a-zA-Z0-9_-]+)")
_CARD_BRANCH_RE = re.compile(r"Merge branch 'card/([a-zA-Z0-9_-]+)'")
_PR_SOURCE_RE = re.compile(r"Merge pull request #\d+ from (\S+)")
_BRANCH_CARD_RE = re.compile(r"factory-[A-Za-z0-9_-]+")
_TITLE_CARD_RE = re.compile(r"^(?i:direct:)\s*(factory-[A-Za-z0-9_-]*[A-Za-z0-9_])")
_TRAILER_CARD_RE = re.compile(r"^(?i:card:)\s*(factory-[A-Za-z0-9_-]*[A-Za-z0-9_])")
# git log record separator (``%x1e``): one record per merge commit, subject then body.
_RECORD_SEP = "\x1e"


def _card_branch_merges(subject: str) -> List[str]:
    """Cards named by a ``card/<card>`` merge subject (the pre-factory-96 rules)."""
    out = []
    m = _CARD_PR_RE.search(subject)
    if m:
        out.append(m.group(1))
    m_branch = _CARD_BRANCH_RE.search(subject)
    if m_branch:
        out.append(m_branch.group(1))
    return out


def merge_commit_cards(subject: str, body: str) -> List[str]:
    """Cards one merge commit merged (factory-96).

    * ``card/<card>`` merges: the subject names the card (body ignored).
    * Other PR merges (``direct/...``): the branch's last path segment when it
      is a ``factory-...`` card id; the PR title (first non-empty body line) when
      it starts with ``direct: factory-<id>`` (the prefix is required, so a
      ``factory-56a follow-up: ...`` title does not mark 56a merged); a
      ``Card: factory-<id>`` body line.  Prose mentions (``replaces
      factory-88``) never count.

    ``controller/src/eligibility.rs::merge_commit_cards`` is the Rust twin.
    """
    out = _card_branch_merges(subject)
    if out:
        return out
    m = _PR_SOURCE_RE.search(subject)
    if not m:
        return out
    seg = m.group(1).rsplit("/", 1)[-1]
    if _BRANCH_CARD_RE.fullmatch(seg):
        out.append(seg)
    lines = [ln.strip() for ln in body.splitlines()]
    title = next((ln for ln in lines if ln), "")
    m_title = _TITLE_CARD_RE.match(title)
    if m_title:
        out.append(m_title.group(1))
    for ln in lines:
        m_trailer = _TRAILER_CARD_RE.match(ln)
        if m_trailer:
            out.append(m_trailer.group(1))
    return out


def parse_merge_log(stdout: str) -> Set[str]:
    """Parse ``git log --merges`` output into card names.

    With ``%x1e`` record separators each record is ``subject\\nbody``; without
    them (the old ``%s`` format, test runners) every line is a subject.
    """
    merged: Set[str] = set()
    if _RECORD_SEP in stdout:
        for rec in stdout.split(_RECORD_SEP):
            subject, _, body = rec.partition("\n")
            merged.update(merge_commit_cards(subject, body))
    else:
        for line in stdout.splitlines():
            merged.update(_card_branch_merges(line))
    return merged


def merged_marker_cards(jobs_dir: Optional[str] = None, tasks_dir: Optional[str] = None) -> Set[str]:
    """Cards with a ``jobs/<card>.merged`` or ``tasks/<card>.done`` marker (dotfiles skipped)."""
    out: Set[str] = set()
    for d, suffix in ((jobs_dir, ".merged"), (tasks_dir, ".done")):
        if not d:
            continue
        try:
            names = os.listdir(d)
        except OSError:
            continue
        out.update(n[: -len(suffix)] for n in names
                   if n.endswith(suffix) and not n.startswith(".") and len(n) > len(suffix))
    return out


def get_merged_cards_from_git(
    repo_dir: str,
    runner: Optional[Callable[[List[str]], Any]] = None,
    ref: str = "main",
    jobs_dir: Optional[str] = None,
    tasks_dir: Optional[str] = None,
) -> Set[str]:
    """The merged set: merge commits on ``ref`` that name a card, plus markers.

    A card is merged when a ``card/<card>`` merge is on ``ref``, a ``direct/``
    (or other non-``card/``) PR merge names it (see :func:`merge_commit_cards`),
    or, when the dirs are given, ``jobs/<card>.merged`` / ``tasks/<card>.done``
    exists.  Match tokens against it with :func:`is_dep_merged`.
    """
    cmd = ["git", "-C", repo_dir, "log", "--merges", "--format=%x1e%s%n%b", ref]
    merged: Set[str] = set()
    try:
        if runner is not None:
            res = runner(cmd)
            stdout = getattr(res, "stdout", "") or ""
        else:
            import subprocess
            proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
            stdout = proc.stdout if proc.returncode == 0 else ""
        merged = parse_merge_log(stdout)
    except Exception:
        pass
    return merged | merged_marker_cards(jobs_dir, tasks_dir)


def is_dep_merged(dep: str, merged_cards: Set[str]) -> bool:
    """Check if dependency is satisfied by the set of merged cards.

    Matches exact card names or prefix/full-name relationships (e.g. factory-21
    matching factory-21-auto-stall-recovery), but avoids false matches between
    different cards that merely share a prefix.
    """
    d = dep.removeprefix("card/")
    if d in merged_cards or dep in merged_cards:
        return True
    for m in merged_cards:
        c = m.removeprefix("card/")
        if c == d:
            return True
        if c.startswith(f"{d}-") or d.startswith(f"{c}-"):
            return True
    return False


def is_card_eligible(
    card: str,
    metadata: Optional[CardMetadata],
    tasks_dir: str,
    board_status: Optional[str],
    merged_cards: Set[str],
    jobs_dir: Optional[str] = None,
    scripts_dir: Optional[str] = None,
) -> bool:
    """Return True if card is Ready and eligible to be started."""
    if os.path.exists(os.path.join(tasks_dir, f"{card}.hold")):
        return False
    if os.path.exists(os.path.join(tasks_dir, f"{card}.failed")):
        return False
    if board_status and board_status.lower() in ("todo", "blocked"):
        return False
    if is_dep_merged(card, merged_cards) or (jobs_dir and os.path.exists(os.path.join(jobs_dir, f"{card}.merged"))):
        return False

    # Never start twice: state file or existing wrapper check
    if jobs_dir and (
        os.path.exists(os.path.join(jobs_dir, f"{card}.started"))
        or os.path.exists(os.path.join(jobs_dir, f"{card}.state"))
    ):
        return False
    if scripts_dir and glob.glob(os.path.join(scripts_dir, f"fj-{card}-*-r1.sh")):
        return False

    md_path = os.path.join(tasks_dir, f"{card}.md")
    if os.path.exists(md_path):
        try:
            with open(md_path, encoding="utf-8", errors="ignore") as f:
                first_line = f.readline()
                if first_line.upper().startswith("# SUPERSEDED"):
                    return False
        except Exception:
            pass

    if metadata and metadata.depends:
        for dep in metadata.depends:
            if not is_dep_merged(dep, merged_cards):
                return False

    return True


def _newest_status_mtime(card: str, jobs_dir: str) -> Optional[float]:
    """Return the newest mtime among jobs/<card>.rN.status files (None if none)."""
    mtimes = []
    for f in glob.glob(os.path.join(jobs_dir, f"{card}.r*.status")):
        try:
            mtimes.append(os.path.getmtime(f))
        except OSError:
            pass
    return max(mtimes) if mtimes else None


def is_failed_marker_stale(
    card: str,
    tasks_dir: str,
    jobs_dir: str,
    merged_cards: Set[str],
) -> bool:
    """Return True when tasks/<card>.failed exists but newer evidence supersedes it.

    Newer evidence is a visible merge (git log / .merged marker) or any round
    status file written after the marker (a later round started or finished).
    """
    failed_path = os.path.join(tasks_dir, f"{card}.failed")
    if not os.path.exists(failed_path):
        return False
    if is_dep_merged(card, merged_cards) or (
        jobs_dir and os.path.exists(os.path.join(jobs_dir, f"{card}.merged"))
    ):
        return True
    newest = _newest_status_mtime(card, jobs_dir) if jobs_dir else None
    try:
        return newest is not None and newest > os.path.getmtime(failed_path)
    except OSError:
        return False


def is_failed_marker_active(
    card: str,
    tasks_dir: str,
    jobs_dir: str,
    merged_cards: Set[str],
) -> bool:
    """Return True when tasks/<card>.failed exists and is not superseded."""
    if not os.path.exists(os.path.join(tasks_dir, f"{card}.failed")):
        return False
    return not is_failed_marker_stale(card, tasks_dir, jobs_dir, merged_cards)


def clear_stale_failed_marker(
    card: str,
    tasks_dir: str,
    jobs_dir: str,
    merged_cards: Set[str],
) -> bool:
    """Delete a superseded tasks/<card>.failed marker; return True if removed."""
    if not is_failed_marker_stale(card, tasks_dir, jobs_dir, merged_cards):
        return False
    try:
        os.remove(os.path.join(tasks_dir, f"{card}.failed"))
        return True
    except OSError:
        return False


DEFAULT_ROUND_CAP = 4  # matches factory-job.sh / coder_fallback when a card has no "Round cap: N"


def _round_cap_for(card: str, tasks_dir: str) -> int:
    """The card's "Round cap: N" (first 30 lines of the task file), else DEFAULT_ROUND_CAP."""
    try:
        with open(os.path.join(tasks_dir, f"{card}.md"), encoding="utf-8", errors="ignore") as f:
            m = re.search(r"(?<!plan )Round cap:\s*(\d+)", "".join(f.readlines()[:30]), re.IGNORECASE)
        return int(m.group(1)) if m else DEFAULT_ROUND_CAP
    except OSError:
        return DEFAULT_ROUND_CAP


def _failed_ids(jobs_dir: str, card: str, rnd: int, limit: int = 5) -> Tuple[List[str], int]:
    """(first `limit` distinct FAILED test ids in <card>.r<rnd>.tests.log, total distinct count)."""
    try:
        with open(os.path.join(jobs_dir, f"{card}.r{rnd}.tests.log"), encoding="utf-8", errors="ignore") as f:
            text = f.read()
    except OSError:
        return [], 0
    ids: List[str] = []
    for m in re.finditer(r"^FAILED\s+(\S+)", text, re.MULTILINE):
        if m.group(1) not in ids:
            ids.append(m.group(1))
    return ids[:limit], len(ids)


def _fix_round_queued(card: str, next_round: int, tasks_dir: str, jobs_dir: str,
                      scripts_dir: Optional[str] = None,
                      active_crons: Optional[Iterable[str]] = None) -> bool:
    """True when round next_round is really queued: its status file, an fj- cron or wrapper
    script, or a pending fix_round request in handoffs/requests/ (factory-126)."""
    if os.path.exists(os.path.join(jobs_dir, f"{card}.r{next_round}.status")):
        return True
    if scripts_dir and glob.glob(os.path.join(glob.escape(scripts_dir),
                                              f"fj-{glob.escape(card)}-*-r{next_round}.sh")):
        return True
    cron = f"fj-{card}-r{next_round}"
    if active_crons and any(c == cron or c.startswith(cron) for c in active_crons):
        return True
    requests_dir = os.path.join(os.path.dirname(os.path.abspath(tasks_dir)), "requests")
    try:
        names = os.listdir(requests_dir)
    except OSError:
        return False
    action_re = re.compile(r"^action:\s*fix_round\s*$", re.MULTILINE)
    card_re = re.compile(rf"^card:\s*{re.escape(card)}\s*$", re.MULTILINE)
    round_re = re.compile(rf"^round:\s*{next_round}\s*$", re.MULTILINE)
    for name in names:
        if not name.endswith((".yaml", ".yml")):
            continue
        try:
            with open(os.path.join(requests_dir, name), encoding="utf-8", errors="ignore") as f:
                body = f.read()
        except OSError:
            continue
        if action_re.search(body) and card_re.search(body) and round_re.search(body):
            return True
    return False


def approved_red_text(card: str, n: int, tests_rc: int, tasks_dir: str, jobs_dir: str,
                      queued: bool, failed_ids: bool = False) -> str:
    """Status text for an APPROVE round whose tests failed (factory-126).

    Claims a fix round is queued only when `queued`.  factory-job.sh pushes the card branch
    only when tests rc=0, so an unqueued approved-red round says "branch not pushed"
    (comparing against the PR head would need the network, so that check is skipped)."""
    text = f"approved r{n} but tests failed (rc={tests_rc}); "
    if queued:
        return text + f"fix round r{n + 1} queued"
    cap = _round_cap_for(card, tasks_dir)
    text += f"r{n + 1} not queued" + (f" (Round cap {cap} reached)" if n >= cap else "")
    text += "; branch not pushed"
    if failed_ids:
        ids, count = _failed_ids(jobs_dir, card, n)
        if ids:
            more = ", ..." if count > len(ids) else ""
            text += f"; {count} failed test(s): {', '.join(ids)}{more}"
    return text


def approved_red_tests_rc(card: str, jobs_dir: str, n: int) -> Optional[int]:
    """Tests rc of round n when it is `done` with verdict APPROVE and tests rc != 0, else None."""
    try:
        with open(os.path.join(jobs_dir, f"{card}.r{n}.status"), encoding="utf-8", errors="ignore") as f:
            st = f.read().strip()
    except OSError:
        return None
    if not st.startswith("done"):
        return None
    m_v = re.search(r"(?<!\w)verdict=([A-Z _-]+)", st)
    m_t = re.search(r"(?<!\w)tests=(\d+)", st)
    if not m_t:
        # Same fallback as derive_card_state: old-format status without tests= -> round log.
        try:
            with open(os.path.join(jobs_dir, f"{card}.r{n}.log"), encoding="utf-8", errors="ignore") as f:
                m_t = re.search(r"TESTS rc=(\d+)", f.read())
        except OSError:
            m_t = None
    if not (m_v and m_t) or m_v.group(1).strip() != "APPROVE":
        return None
    return int(m_t.group(1)) or None


def derive_card_state(
    card: str,
    tasks_dir: str,
    jobs_dir: str,
    merged_cards: Set[str],
    scripts_dir: Optional[str] = None,
    active_crons: Optional[Iterable[str]] = None,
) -> Tuple[str, str, int, str]:
    """Derive real card state (state_key, description, round_num, engine)."""
    md_path = os.path.join(tasks_dir, f"{card}.md")
    if os.path.exists(md_path):
        try:
            with open(md_path, encoding="utf-8", errors="ignore") as f:
                if f.readline().upper().startswith("# SUPERSEDED"):
                    return "superseded", "superseded (see card spec)", 0, ""
        except Exception:
            pass

    merged_marker = os.path.join(jobs_dir, f"{card}.merged") if jobs_dir else None
    if is_dep_merged(card, merged_cards) or (merged_marker and os.path.exists(merged_marker)):
        return "merged", "merged into main", 0, ""

    status_files = sorted(
        (int(m.group(1)), f)
        for f in glob.glob(os.path.join(jobs_dir, f"{card}.r*.status"))
        if (m := re.search(r"\.r(\d+)\.status$", f))
    )

    if os.path.exists(os.path.join(tasks_dir, f"{card}.hold")):
        rn = status_files[-1][0] if status_files else 0
        desc = "held (.hold marker)" + (f"; last round r{rn}" if status_files else "")
        return "held", desc, rn, ""

    failed_active = is_failed_marker_active(card, tasks_dir, jobs_dir, merged_cards)

    if not status_files:
        if failed_active:
            return "blocked", "blocked/stuck (.failed marker)", 0, ""
        return "queued", "queued (no rounds yet)", 0, ""

    n, status_path = status_files[-1]
    try:
        with open(status_path, encoding="utf-8", errors="ignore") as f:
            st = f.read().strip()
    except Exception:
        st = ""

    log_path = os.path.join(jobs_dir, f"{card}.r{n}.log")
    lg = ""
    if os.path.exists(log_path):
        try:
            with open(log_path, encoding="utf-8", errors="ignore") as f:
                lg = f.read()
        except Exception:
            pass

    engines = re.findall(r"engine=(\w+)", st) or re.findall(r"card=\S+ engine=(\w+)", lg)
    eng = engines[-1] if engines else "?"

    # factory-43a: `failed engine=E rc=N` is set mid-round (tests/review still running), not terminal.
    if st.startswith(("running", "failed engine=")):
        if "TESTS rc=" in lg or "ENGINE EXIT" in lg:
            return "in-review", f"in review (r{n}, engine={eng})", n, eng
        return "building", f"building (engine={eng}, round r{n})", n, eng

    # Extract tests exit code (from status "tests=<rc>" or log "TESTS rc=<rc>")
    m_tests = re.search(r"tests=(\d+)", st)
    if m_tests:
        tests_rc = int(m_tests.group(1))
    else:
        m_tests_lg = re.search(r"TESTS rc=(\d+)", lg)
        tests_rc = int(m_tests_lg.group(1)) if m_tests_lg else 0

    # (?<!\w): a token like local_advisory=/agy_advisory= or any *_verdict= is not the round's verdict (factory-121)
    m_verdict = re.search(r"(?<!\w)verdict=([A-Z _-]+)", st)
    verdict = m_verdict.group(1).strip() if m_verdict else ""
    if not verdict:
        # Check log for verdict if not in status
        m_lg = re.search(r"(?<!\w)verdict=([A-Z _-]+)", lg)
        if m_lg:
            verdict = m_lg.group(1).strip()

    # factory-57: guest-suite gate result (skip|pass|fail|blocked); absent on pre-57 rounds.
    m_guest = re.search(r"\bguest=(\w+)", st)
    guest = m_guest.group(1) if m_guest else "skip"

    if st.startswith("done"):
        if "hold=merge-reviewer-required" in st or "review_route=local-advisory" in st:
            # factory-121: local-only install; the advisory verdict never authorizes a merge and no fix round is queued.
            m_adv = re.search(r"\blocal_advisory=(\w+)", st)
            adv = m_adv.group(1) if m_adv else "none"
            return ("blocked", f"r{n} local-advisory review (advisory {adv}, not merge-authorizing); "
                    "no merge-authorizing reviewer configured, no fix round queued", n, eng)
        if verdict == "APPROVE" and tests_rc == 0 and guest == "blocked":
            # Infra (VM down, guest agent, isolation mismatch): a code fix round can't help.
            return "blocked", f"approved r{n} but guest gate blocked; orchestrator action needed", n, eng
        if verdict == "APPROVE" and tests_rc == 0 and guest == "fail":
            if n < 4:
                return "changes-requested", f"approved r{n} but guest suite {guest}; fix round r{n+1} queued", n, eng
            return "stuck", f"approved r{n} but guest suite {guest}, no more auto rounds", n, eng
        if verdict == "APPROVE":
            if tests_rc == 0:
                failed_file = os.path.join(tasks_dir, f"{card}.failed")
                if failed_active:
                    try:
                        with open(failed_file, encoding="utf-8", errors="ignore") as f:
                            if "merge failed" in f.read():
                                return "blocked", f"merge failed for {card}", n, eng
                    except Exception:
                        pass
                if jobs_dir and os.path.exists(os.path.join(jobs_dir, f"{card}.pending-publish")):
                    # factory-94: committed locally; the publish retrier pushes/merges once GitHub is back
                    return "approved", f"approved r{n} (engine={eng}); pending-publish (github unavailable)", n, eng
                return "approved", f"approved r{n} (engine={eng}); awaiting merge", n, eng
            # Tests failed despite APPROVE verdict
            # factory-126: say a fix round is queued only when one is; state keys are unchanged.
            queued = _fix_round_queued(card, n + 1, tasks_dir, jobs_dir, scripts_dir, active_crons)
            desc = approved_red_text(card, n, tests_rc, tasks_dir, jobs_dir, queued, failed_ids=not queued)
            if n < 4:
                return "changes-requested", desc, n, eng
            return "stuck", desc, n, eng

        # Any other verdict or verdict=none on done
        if n < 4:
            v_desc = verdict if verdict else "none"
            return "changes-requested", f"review verdict={v_desc} r{n} (engine={eng}); fix round r{n+1} queued", n, eng
        v_desc = verdict if verdict else "none"
        return "stuck", f"review verdict={v_desc} r{n}, no more auto rounds", n, eng

    # factory-61: factory-job.sh deferred this round because a human holds the card on the
    # board (kanban_claim_lane on); it resumes when the card is moved back to Ready.
    if st.startswith("held board-hold"):
        return "board-held", f"r{n} waiting on a board hold (engine={eng})", n, eng

    if "failed empty round" in st:
        return "failed_empty_round", f"failed empty round r{n} (engine={eng})", n, eng

    if st.startswith("aborted"):
        return "stuck", f"blocked/stuck r{n} ({st})", n, eng

    if st.startswith("failed"):
        return "stuck", f"blocked/failed r{n} ({st})", n, eng

    if failed_active:
        return "blocked", "blocked/stuck (.failed marker)", n, eng

    return "stuck", f"r{n} {st}", n, eng
