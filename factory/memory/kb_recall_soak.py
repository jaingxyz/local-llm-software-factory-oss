"""Shadow soak for the ``factory_kb_recall`` flag: flip ``shadow`` -> ``on`` after three clean cards.

``ops/hermes/factory-merge-pr.sh`` runs ``python -m factory.memory.kb_recall_soak`` once per merged
card, after the post-merge tests pass. No cron is involved.

* Flag ``off`` or ``on``: nothing is recorded and nothing changes (``off`` never flips).
* Flag ``shadow``: the merged card joins the soak window if it has at least one recall artifact
  written in shadow mode (``<jobs_dir>/<card>.r<N>.kb-recall.json``). Cards built only by cloud
  engines have no artifact and do not count.
* When the window holds three cards it is judged once. The flag flips to ``on`` only if, across
  those three cards, there are zero leak-check failures (``LEAK:`` at the start of a line in
  ``<card>.r<N>.log``, or leak ``INVALID:`` lines from the PR description gate in merge logs), zero personal-class recalls and zero denied-type recalls. An
  unreadable artifact counts as a problem (fail closed). Otherwise the flag stays ``shadow`` and the
  problems are reported.
* The flip writes a backup copy of the flags file first and changes only the ``factory_kb_recall:``
  value on its line. Rollback = set ``factory_kb_recall: off``.

State lives in ``<jobs_dir>/kb-recall-soak.json`` (cards, result, problems) so the window is the
*next* three cards and a decided soak is never re-judged.
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from factory.flags import factory_kb_recall_mode
from factory.memory.dreaming.job import privacy_reason
from factory.memory.kb_recall import ALLOWED_TYPES, DENY_AUTHOR_SOURCE

SOAK_CARDS = 3
STATE_FILE = "kb-recall-soak.json"
PERSONAL_TYPES = ("preference",)
# Only real failure records count, never transcript prose that mentions leak checks:
# round logs: the ``LEAK: ...`` stderr line ``pr_description prepare`` prints, at line start;
# merge logs: the PR description gate's ``INVALID: ...`` lines that carry a leak problem.
_ROUND_LEAK_RE = re.compile(r"^LEAK: ")
_MERGE_LEAK_RE = re.compile(
    r"^(?:PR description gate rc=\d+: )?INVALID: "
    r"(?:.*(?:recalled KB text|personal-class KB content|class-P content) appears in text"
    r"|(?:\S+: )?leak check: )")
_FLAG_LINE_RE = re.compile(r"^(factory_kb_recall:[ \t]*)(off|shadow|on)\b", re.M)

# Exit codes for the CLI (the merge script reports any non-zero code).
RC_QUIET, RC_ERROR, RC_FAILED, RC_FLIPPED = 0, 1, 2, 3


def _load_state(jobs_dir: Path) -> Dict[str, Any]:
    p = jobs_dir / STATE_FILE
    if not p.exists():
        return {"cards": [], "result": "pending", "problems": []}
    return json.loads(p.read_text(encoding="utf-8"))


def _save_state(jobs_dir: Path, state: Dict[str, Any]) -> None:
    p = jobs_dir / STATE_FILE
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
    tmp.replace(p)


def _artifacts(jobs_dir: Path, card: str) -> List[Path]:
    return sorted(jobs_dir.glob(f"{_glob_escape(card)}.r*.kb-recall.json"))


def _glob_escape(text: str) -> str:
    return re.sub(r"([*?\[])", r"[\1]", text)


def _shadow_artifacts(jobs_dir: Path, card: str) -> List[Path]:
    """Artifacts written in shadow mode; unreadable ones are kept so the judge fails closed."""
    out = []
    for p in _artifacts(jobs_dir, card):
        try:
            mode = json.loads(p.read_text(encoding="utf-8")).get("mode")
        except (OSError, ValueError, AttributeError):
            mode = "shadow"
        if mode == "shadow":
            out.append(p)
    return out


def recall_problems(artifact: Path) -> List[str]:
    """Denied-type and personal-class recalls in one artifact (unreadable = problem)."""
    try:
        data = json.loads(artifact.read_text(encoding="utf-8"))
        recalled = list(data.get("recalled") or [])
    except (OSError, ValueError, AttributeError, TypeError):
        return [f"{artifact.name}: unreadable recall artifact"]
    problems = []
    for e in recalled:
        e = e if isinstance(e, dict) else {"id": str(e)}
        rid, mtype = str(e.get("id", "?")), str(e.get("type") or "").lower()
        name = str(e.get("name") or "")
        if mtype in PERSONAL_TYPES or str(e.get("data_class") or "").upper() == "P" \
                or privacy_reason(f"{rid} {name}"):
            problems.append(f"{artifact.name}: personal-class recall {rid}")
        if mtype not in ALLOWED_TYPES or name.startswith("hermes-") \
                or str(e.get("author") or e.get("source") or "") in DENY_AUTHOR_SOURCE:
            problems.append(f"{artifact.name}: denied-type recall {rid} (type {mtype or 'missing'})")
    return problems


def leak_failures(jobs_dir: Path, card: str) -> List[str]:
    """Leak-check failures recorded in the card's round logs and merge logs."""
    c = _glob_escape(card)
    round_name = re.compile(re.escape(card) + r"\.r\d+\.log")
    logs = [(p, _ROUND_LEAK_RE) for p in sorted(jobs_dir.glob(f"{c}.r*.log"))
            if round_name.fullmatch(p.name)]
    logs += [(p, _MERGE_LEAK_RE) for p in sorted(jobs_dir.glob(f"{c}.merge-*.log"))]
    out = []
    for p, rx in logs:
        text = p.read_text(encoding="utf-8", errors="replace")
        if any(rx.match(line) for line in text.splitlines()):
            out.append(f"{p.name}: leak-check failure")
    return out


def judge(jobs_dir: Path, cards: List[str]) -> List[str]:
    problems: List[str] = []
    for card in cards:
        problems += leak_failures(jobs_dir, card)
        for a in _shadow_artifacts(jobs_dir, card):
            problems += recall_problems(a)
    return problems


def flip_to_on(flags_path: Path, backup_dir: Path, stamp: str) -> Path:
    """Back up ``flags_path``, then change only the ``factory_kb_recall:`` value to ``on``."""
    text = flags_path.read_text(encoding="utf-8")
    m = _FLAG_LINE_RE.search(text)
    if not m or m.group(2) != "shadow":
        raise ValueError("factory_kb_recall line not found at shadow; flags file left unchanged")
    backup_dir.mkdir(parents=True, exist_ok=True)
    backup = backup_dir / f"{flags_path.name}.bak-before-kb-recall-on-{stamp}"
    shutil.copy2(flags_path, backup)
    new = text[:m.start(2)] + "on" + text[m.end(2):]
    # keep the comment column aligned: "shadow" -> "on" frees four characters
    eol = new.find("\n", m.start(2))
    line_end = len(new) if eol < 0 else eol
    if "#" in new[m.start(2):line_end]:
        hash_at = new.index("#", m.start(2))
        new = new[:hash_at] + "    " + new[hash_at:]
    tmp = flags_path.with_suffix(flags_path.suffix + ".tmp")
    tmp.write_text(new, encoding="utf-8")
    tmp.replace(flags_path)
    return backup


def run_soak(card: str, jobs_dir: Path, flags_path: Path, backup_dir: Path,
             now: Callable[[], float] = time.time) -> Dict[str, Any]:
    """One post-merge step. Returns ``{"rc", "message", ...}`` (see the RC_* codes)."""
    mode = factory_kb_recall_mode(str(flags_path))
    if mode != "shadow":
        return {"rc": RC_QUIET, "message": f"KB recall soak: flag is {mode}; nothing to do"}
    state = _load_state(jobs_dir)
    if state.get("result") != "pending":
        return {"rc": RC_QUIET, "message": f"KB recall soak already decided ({state.get('result')})"}
    cards = list(state.get("cards") or [])
    if card not in cards and _shadow_artifacts(jobs_dir, card):
        cards.append(card)
    state["cards"] = cards
    if len(cards) < SOAK_CARDS:
        _save_state(jobs_dir, state)
        return {"rc": RC_QUIET,
                "message": f"KB recall soak: {len(cards)}/{SOAK_CARDS} shadow cards; flag stays shadow"}
    window = cards[:SOAK_CARDS]
    problems = judge(jobs_dir, window)
    state["problems"] = problems
    if problems:
        state["result"] = "failed"
        _save_state(jobs_dir, state)
        return {"rc": RC_FAILED, "problems": problems,
                "message": f"KB recall soak failed; flag stays shadow: {'; '.join(problems)}"}
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(now()))
    backup = flip_to_on(flags_path, backup_dir, stamp)
    state["result"] = "flipped"
    state["backup"] = str(backup)
    _save_state(jobs_dir, state)
    return {"rc": RC_FLIPPED, "backup": str(backup),
            "message": (f"KB recall soak passed on {len(window)} cards; factory_kb_recall flipped "
                        f"shadow -> on (backup {backup.name}); land the flag change in a PR. "
                        "Rollback: factory_kb_recall: off")}


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="KB recall shadow soak (post-merge step)")
    ap.add_argument("--card", required=True)
    ap.add_argument("--jobs-dir", required=True)
    ap.add_argument("--flags-path", required=True)
    ap.add_argument("--backup-dir", required=True)
    a = ap.parse_args(argv)
    try:
        res = run_soak(a.card, Path(a.jobs_dir), Path(a.flags_path), Path(a.backup_dir))
    except Exception as exc:  # report, never fail the merge
        print(f"KB recall soak error ({type(exc).__name__}: {exc}); flag unchanged")
        return RC_ERROR
    print(res["message"])
    return int(res["rc"])


if __name__ == "__main__":
    sys.exit(main())
