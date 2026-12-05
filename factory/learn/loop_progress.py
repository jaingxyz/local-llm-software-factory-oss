"""Closed learning loop progress: pair milestones + loop health digest (factory-53b).

Data class O: counts, labels and timestamps only.  Never reads or emits pair
text (only ``datasets/manifest.json`` counters are read, never the JSONL).

What it does (``check_progress``):

1. Reads ``<KB>/datasets/manifest.json`` (``new_since_last_training``,
   ``total_pairs``, ``last_training_at``).
2. Fires idempotent milestones at 50/80/100 (when those sit below the pair
   gate) and at ``min_pairs`` (the train-ready threshold from config/lora.yaml).
   The ledger is
   ``state/learn/pair-milestones.json`` (``$FACTORY_LEARN_STATE_DIR`` or
   ``<repo>/state/learn``): ``{"cycle": <last_training_at>, "fired": [...]}``.
   A milestone fires once per training cycle; a new ``last_training_at`` (or
   the counter going backwards) starts a new cycle.  When several milestones
   are crossed at once only one event is sent (the highest).  The train-ready
   threshold (``TRAIN_READY_PAIRS`` == ``factory.tuning.job.MIN_PAIRS``) sends
   ``lora-train-ready``; the others send ``pairs-milestone``.  Events go
   through ``factory-report.sh closed-learning-loop <event> <summary>``.
3. Replaces in place a short ``## Closed learning loop`` section in the
   factory digest (same target as the self-tuning section:
   ``$FACTORY_DIGEST``, else ``$HERMES_HOME/state/factory-digest.md``, else
   ``$HERMES_HOME/state/self-tuning-digest.md``).

Never trains, never flips ``qwen_lora`` / ``self_tuning``, no network beyond
the local ``factory-report.sh`` hook.  Every error is swallowed: the caller
(the dreaming job) must never fail because of progress reporting.

Hook: ``factory.memory.dreaming.job.main`` after a run whose dataset export
ran.  CLI: ``python -m factory.learn.loop_progress [--kb-root R] [--no-report]``.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from factory import external_names
from factory.flags import REPO_ROOT, get_flag, self_tuning_mode

_PRESET_MILESTONES = (50, 80, 100)


def train_ready_pairs() -> int:
    """The LoRA pair gate (``min_pairs`` in config/lora.yaml)."""
    from factory.tuning.lora_config import DEFAULT_MIN_PAIRS, min_pairs

    try:
        return min_pairs()
    except Exception:
        return DEFAULT_MIN_PAIRS


def milestones() -> tuple:
    """Preset checkpoints that sit strictly below the pair gate, plus the gate itself."""
    ready = train_ready_pairs()
    return tuple(m for m in _PRESET_MILESTONES if m < ready) + (ready,)


def __getattr__(name: str):
    # Tests still import TRAIN_READY_PAIRS / MILESTONES; they follow min_pairs at access time.
    if name == "TRAIN_READY_PAIRS":
        return train_ready_pairs()
    if name == "MILESTONES":
        return milestones()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
LEDGER_FILE = "pair-milestones.json"
REPORT_CARD = "closed-learning-loop"
EVENT_MILESTONE = "pairs-milestone"
EVENT_TRAIN_READY = "lora-train-ready"
SECTION_HEADING = "## Closed learning loop"
DEFAULT_KB_ROOT = external_names.DEFAULT_KB_ROOT  # external KB directory

Reporter = Callable[[str, str, str], None]

# LoRA job skip reasons (factory/tuning/job.py) -> fixed labels.  Free text
# (e.g. exception messages) never reaches the digest.
_LORA_SKIP_LABELS = (
    ("qwen_lora flag is off", "skipped: qwen_lora off"),
    ("not idle", "skipped: factory busy"),
    ("new pairs since last training", "skipped: under MIN_PAIRS"),
    ("no dataset files", "skipped: no dataset"),
    ("no records", "skipped: no records"),
    ("training failed", "failed"),
)
_LORA_REPORT_RE = re.compile(r"^lora-(\d{4}-\d{2}-\d{2})\.md$")
_PAIRS_RE = re.compile(r"only (\d+) new pairs")


# ---------------------------------------------------------------------------
# Inputs
# ---------------------------------------------------------------------------

def kb_root_default() -> Path:
    return Path(external_names.kb_root_from_env(DEFAULT_KB_ROOT))


def learn_state_dir(state_dir: Optional[str] = None) -> Path:
    d = state_dir or os.environ.get("FACTORY_LEARN_STATE_DIR")
    return Path(d) if d else Path(REPO_ROOT) / "state" / "learn"


def _int(v: Any) -> int:
    try:
        return max(0, int(v))
    except (TypeError, ValueError):
        return 0


def read_manifest_counts(kb_root: Path) -> Optional[Dict[str, Any]]:
    """Counters from ``datasets/manifest.json``; None when missing/unreadable."""
    try:
        data = json.loads((Path(kb_root) / "datasets" / "manifest.json").read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    lta = data.get("last_training_at")
    return {
        "new_since_last_training": _int(data.get("new_since_last_training")),
        "total_pairs": _int(data.get("total_pairs")),
        "last_training_at": lta if isinstance(lta, str) and lta else None,
    }


def last_dreaming(kb_root: Path) -> Optional[str]:
    """``last_success`` from ``reports/dreaming-state.json`` (ISO timestamp)."""
    try:
        state = json.loads((Path(kb_root) / "reports" / "dreaming-state.json").read_text())
        ts = state.get("last_success")
        datetime.fromisoformat(ts)
        return ts
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def lora_status(kb_root: Path) -> Dict[str, Any]:
    """Label for the newest ``reports/lora-<date>.md`` attempt.

    ``{"date": str|None, "label": str, "pairs": int|None}``; labels only.
    """
    reports = Path(kb_root) / "reports"
    try:
        dated = sorted(
            (m.group(1), p) for p in reports.iterdir()
            if (m := _LORA_REPORT_RE.match(p.name)) and p.is_file()
        )
    except OSError:
        dated = []
    if not dated:
        return {"date": None, "label": "no run yet", "pairs": None}
    date, path = dated[-1]
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {"date": date, "label": "unreadable", "pairs": None}
    # Each attempt appends a section; the last summary line is the newest.
    summary = ""
    for ln in text.splitlines():
        if ln.startswith("LoRA training "):
            summary = ln
    if "SKIPPED" in summary:
        reason = summary.split("SKIPPED", 1)[1]
        for needle, label in _LORA_SKIP_LABELS:
            if needle in reason:
                m = _PAIRS_RE.search(reason)
                return {"date": date, "label": label, "pairs": int(m.group(1)) if m else None}
        return {"date": date, "label": "skipped: other", "pairs": None}
    if summary:
        promoted = any(ln.startswith("- Promoted:") for ln in text.splitlines())
        return {"date": date, "label": "trained (promoted)" if promoted else "trained",
                "pairs": None}
    return {"date": date, "label": "unknown", "pairs": None}


# ---------------------------------------------------------------------------
# Ledger
# ---------------------------------------------------------------------------

def _load_ledger(path: Path) -> Dict[str, Any]:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {"cycle": None, "fired": []}
    if not isinstance(data, dict):
        return {"cycle": None, "fired": []}
    fired = [m for m in data.get("fired") or [] if isinstance(m, int) and m in milestones()]
    return {**data, "cycle": data.get("cycle"), "fired": sorted(set(fired))}


def _save_ledger(path: Path, ledger: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(ledger, indent=2, sort_keys=True))
    os.replace(tmp, path)


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------

def default_reporter(card: str, event: str, summary: str) -> None:
    """``factory-report.sh`` (``$FACTORY_REPORT`` > ``$HERMES_HOME/bin`` > PATH); errors swallowed."""
    rep = os.environ.get("FACTORY_REPORT")
    if not rep:
        home = os.environ.get("HERMES_HOME") or os.path.expanduser("~/.hermes")
        rep = os.path.join(home, "bin", "factory-report.sh")
        if not os.path.exists(rep):
            rep = "factory-report.sh"
    try:
        # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-tainted-env-args.dangerous-subprocess-use-tainted-env-args -- argv list without a shell; the operator controls the env
        subprocess.run([rep, card, event, summary], capture_output=True, text=True,
                       check=False, timeout=120)
    except Exception:  # noqa: BLE001 - reporting must never break the caller
        pass


def _flag_modes(flags_path: Optional[str]) -> Dict[str, str]:
    return {
        "qwen_lora": get_flag("qwen_lora", "off", flags_path, ("off", "on")),
        "self_tuning": self_tuning_mode(flags_path),
    }


def event_summary(event: str, milestone: int, counts: Dict[str, Any],
                  modes: Dict[str, str]) -> str:
    """Counts-only one-liner for factory-report.sh."""
    new, total = counts["new_since_last_training"], counts["total_pairs"]
    head = (f"LoRA train-ready: {new}/{train_ready_pairs()} new review->fix pairs"
            if event == EVENT_TRAIN_READY else
            f"pairs milestone {milestone}: {new}/{train_ready_pairs()} new review->fix pairs")
    tail = f"; total {total}; qwen_lora={modes['qwen_lora']}; self_tuning={modes['self_tuning']}"
    if event == EVENT_TRAIN_READY and modes["qwen_lora"] != "on":
        tail += "; weekly LoRA cron skips until qwen_lora is on (needs approval)"
    return head + tail


# ---------------------------------------------------------------------------
# Digest section
# ---------------------------------------------------------------------------

def digest_target(state_dir: Optional[str] = None) -> Path:
    """Same target as the self-tuning section (factory/selftune/digest.py)."""
    sd = Path(state_dir) if state_dir else (
        Path(os.environ.get("HERMES_HOME") or os.path.expanduser("~/.hermes")) / "state")
    env = os.environ.get("FACTORY_DIGEST")
    for cand in ([Path(env)] if env else []) + [sd / "factory-digest.md"]:
        if cand.is_file():
            return cand
    return sd / "self-tuning-digest.md"


def build_section(counts: Optional[Dict[str, Any]], dreaming_at: Optional[str],
                  lora: Dict[str, Any], modes: Dict[str, str], fired: List[int]) -> str:
    lines = [SECTION_HEADING, ""]
    if counts is None:
        lines.append("- Pairs: manifest missing")
    else:
        new = counts["new_since_last_training"]
        nxt = next((m for m in milestones() if m > new), None)
        lines.append(f"- Pairs: {new}/{train_ready_pairs()} new since last training "
                     f"(total {counts['total_pairs']}); "
                     f"next milestone: {nxt if nxt is not None else 'train-ready'}")
        lines.append(f"- Milestones fired this cycle: {', '.join(map(str, fired)) or 'none'}")
        lines.append(f"- Last training: {counts['last_training_at'] or 'never'}")
    lines.append(f"- Last dreaming: {dreaming_at or 'never'}")
    lora_line = f"- LoRA cron: {lora['label']}"
    if lora.get("date"):
        lora_line += f" ({lora['date']})"
    if lora.get("pairs") is not None:
        lora_line += f"; had {lora['pairs']}/{train_ready_pairs()}"
    lines.append(lora_line)
    lines.append(f"- Flags: qwen_lora={modes['qwen_lora']}, self_tuning={modes['self_tuning']}")
    lines.append("")
    return "\n".join(lines)


def replace_section(existing: str, section: str) -> str:
    """Replace our section in *existing* (keeping every other section), or append it."""
    idx = existing.find(SECTION_HEADING + "\n")
    if idx == -1 and existing.endswith(SECTION_HEADING):
        idx = len(existing) - len(SECTION_HEADING)
    if idx == -1:
        if not existing.strip():
            return section
        return existing.rstrip("\n") + "\n\n" + section
    rest = existing[idx:]
    nxt = rest.find("\n## ", 1)
    tail = "" if nxt == -1 else rest[nxt + 1:]
    body = section if section.endswith("\n") else section + "\n"
    return existing[:idx] + body + ("\n" + tail if tail else "")


def write_section(section: str, digest_state_dir: Optional[str] = None) -> Optional[Path]:
    try:
        path = digest_target(digest_state_dir)
        existing = path.read_text(encoding="utf-8") if path.exists() else ""
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(replace_section(existing, section), encoding="utf-8")
        os.replace(tmp, path)
        return path
    except (OSError, TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# Main entry
# ---------------------------------------------------------------------------

@dataclass
class ProgressResult:
    new_pairs: Optional[int] = None
    total_pairs: Optional[int] = None
    events: List[str] = field(default_factory=list)   # event names sent
    fired: List[int] = field(default_factory=list)    # all fired this cycle
    digest_path: Optional[str] = None

    def summary(self) -> str:
        if self.new_pairs is None:
            return "learning loop: manifest missing"
        return (f"learning loop: {self.new_pairs}/{train_ready_pairs()} new pairs, "
                f"total {self.total_pairs}, events={','.join(self.events) or 'none'}")


def check_progress(
    kb_root: Optional[str | Path] = None,
    *,
    state_dir: Optional[str] = None,
    digest_state_dir: Optional[str] = None,
    flags_path: Optional[str] = None,
    reporter: Optional[Reporter] = None,
    report: bool = True,
) -> ProgressResult:
    """Fire due milestones (idempotent) and refresh the digest section.  Never raises."""
    res = ProgressResult()
    try:
        kb = Path(kb_root) if kb_root else kb_root_default()
        counts = read_manifest_counts(kb)
        modes = _flag_modes(flags_path)
        ledger_path = learn_state_dir(state_dir) / LEDGER_FILE
        ledger = _load_ledger(ledger_path)
        if counts is not None:
            res.new_pairs, res.total_pairs = counts["new_since_last_training"], counts["total_pairs"]
            new = counts["new_since_last_training"]
            fired = list(ledger["fired"])
            if ledger.get("cycle") != counts["last_training_at"] or (fired and new < max(fired)):
                fired = []   # new training cycle
            due = [m for m in milestones() if new >= m and m not in fired]
            if report:   # --no-report leaves the ledger alone so due milestones still fire later
                if due:
                    top = max(due)
                    event = EVENT_TRAIN_READY if top >= train_ready_pairs() else EVENT_MILESTONE
                    (reporter or default_reporter)(
                        REPORT_CARD, event, event_summary(event, top, counts, modes))
                    res.events.append(event)
                    fired = sorted(set(fired) | set(due))
                if (fired != ledger["fired"] or ledger.get("cycle") != counts["last_training_at"]
                        or not ledger_path.exists()):
                    _save_ledger(ledger_path, {
                        "cycle": counts["last_training_at"], "fired": fired,
                        "new_since_last_training": new,
                        "updated_at": datetime.now(timezone.utc).isoformat(),
                    })
            res.fired = fired
        section = build_section(counts, last_dreaming(kb), lora_status(kb), modes, res.fired)
        path = write_section(section, digest_state_dir)
        res.digest_path = str(path) if path else None
    except Exception:  # noqa: BLE001 - never break the dreaming job
        pass
    return res


def main(argv: Optional[List[str]] = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(prog="python -m factory.learn.loop_progress")
    ap.add_argument("--kb-root", default=None, help="KB root (default $KB_MEMORY_ROOT)")
    ap.add_argument("--state-dir", default=None, help="learn dir for the milestone ledger")
    ap.add_argument("--no-report", action="store_true",
                    help="refresh the digest only; send nothing, leave due milestones unfired")
    args = ap.parse_args(argv)
    res = check_progress(args.kb_root, state_dir=args.state_dir, report=not args.no_report)
    print(res.summary())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
