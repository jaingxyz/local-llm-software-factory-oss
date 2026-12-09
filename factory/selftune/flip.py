"""Factory-68: flip ``self_tuning`` shadow -> on, with backup, rollback and auto-rollback.

factory-49 built the apply path (``factory/selftune/apply.py``) with the flag
left at ``shadow``.  This module is the operational switch around it.

One-command operations (``python -m factory.selftune.flip <cmd>``):

  check     --flags-path F [--tests-rc N]
            Evaluate the exit criteria and write a report; changes nothing.
            rc 0 = criteria pass, 1 = they do not.
  flip      --flags-path F [--tests-rc N] [--clear-marker]
            Exit criteria -> backup -> ``self_tuning: on`` -> report.  Refuses
            (rc 1, report written, file untouched, no backup) when any
            criterion fails.  Re-running it once the flag is ``on`` is refused
            by criterion 1, so it never overwrites anything.
  rollback  --flags-path F [--to shadow|off] [--reason R]
            ``self_tuning: shadow`` (or ``off``) + durable marker + drop the
            applied caps + report.  Always rc 0 unless the flags write fails.
  health    --flags-path F --card C --engine E [--round N] [--engine-rc N] [--status S]
            Per-round hook (``fin()`` in ops/hermes/factory-job.sh, every exit
            path).  No-op unless self_tuning is live.  Auto-rolls back (rc 11)
            on a failed round of an engine running under a tuned cap, or on a
            failed health check of the applied state.  Never edits the flags
            file (that is the job worktree's; an edit there would leak into the
            card's branch): the durable marker alone stops the tuned caps in
            every worktree at once, and the report says to commit the flag.

Exit criteria (``exit_criteria``), all required:
  1. self_tuning is ``shadow`` in the flags file.
  2. no rollback marker (``$HERMES_HOME/state/self-tuning.disabled``) unless
     the flip is run with ``--clear-marker`` (a deliberate re-enable).
  3. >= MIN_SHADOW_ROWS shadow rows in ``self-tuning-shadow.jsonl``.
  4. >= MIN_TELEMETRY_ROWS rows in ``round-telemetry.jsonl``.
  5. ``tuner.learn`` yields at least one *learned* cap for an engine with an
     enforced cap, and ``apply.validate_recommendations`` accepts the batch
     (refuses e.g. the degenerate ``cap=0`` recommendation).
  6. the self-tuning test suite passed (``--tests-rc 0``, or the CLI runs
     ``SELFTUNE_TESTS`` itself when ``--tests-rc`` is not given).

Backups go to ``$HERMES_HOME/backups/`` with a microsecond timestamp and are
never overwritten (not next to the flags file: tracked/untracked ``.bak``
files in the repo trip the factory-78 pre-commit hook).  Reports go to
``$HERMES_HOME/handoffs/reports/`` and are never overwritten either.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from factory.flags import self_tuning_mode
from factory.selftune import apply as _apply
from factory.selftune.digest import engine_static_caps
from factory.selftune.paths import hermes_home, shadow_path, telemetry_path
from factory.selftune.tuner import learn

CARD = "factory-68"
MODES = ("off", "shadow", "on")
# The tuner needs 5 approved peaks per engine (tuner.learn min_samples).  Ask for
# twice that many shadow rounds so the shadow path has demonstrably run on more
# than the minimum sample before it is trusted live.
TUNER_MIN_SAMPLES = 5
MIN_SHADOW_ROWS = 2 * TUNER_MIN_SAMPLES
MIN_TELEMETRY_ROWS = 2 * TUNER_MIN_SAMPLES
RC_OK, RC_REFUSED, RC_ROLLED_BACK = 0, 1, 11
REPO = Path(__file__).resolve().parents[2]
SELFTUNE_TESTS = ("tests/test_tuner.py", "tests/test_selftune_shadow.py",
                  "tests/test_selftune_apply.py", "tests/test_selftune_flip.py")
_FLAG_RX = re.compile(r"^([ \t]*self_tuning:[ \t]*)([^\s#]+)", re.M)


# ---------------------------------------------------------------------------
# Files
# ---------------------------------------------------------------------------

def _stamp() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S-%f")


def _exclusive_write(directory: Path, stem: str, suffix: str, text: str) -> Path:
    """Write *text* to a new file ``directory/stem[-N]suffix``; never overwrites."""
    directory.mkdir(parents=True, exist_ok=True)
    n = 0
    while True:
        p = directory / f"{stem}{'-' + str(n) if n else ''}{suffix}"
        try:
            with open(p, "x", encoding="utf-8") as f:
                f.write(text)
            return p
        except FileExistsError:
            n += 1


def _read_jsonl(path: Path) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict):
                    rows.append(row)
    except OSError:
        pass
    return rows


def backups_dir() -> Path:
    return hermes_home() / "backups"


def reports_dir() -> Path:
    return hermes_home() / "handoffs" / "reports"


def backup_flags(flags_path: str) -> Optional[Path]:
    """Copy the flags file to a new ``$HERMES_HOME/backups/`` file; None on error."""
    try:
        text = Path(flags_path).read_text(encoding="utf-8")
        return _exclusive_write(backups_dir(), f"factory-flags.yaml.bak-{_stamp()}-selftune", "", text)
    except (OSError, TypeError, ValueError):
        return None


def set_mode(flags_path: str, mode: str) -> bool:
    """Set ``self_tuning: <mode>`` keeping indentation and the trailing comment. Atomic.

    Appends the key when absent.  Returns False on error (never raises).
    """
    if mode not in MODES:
        return False
    try:
        p = Path(flags_path)
        text = p.read_text(encoding="utf-8")
        if _FLAG_RX.search(text):
            new = _FLAG_RX.sub(lambda m: m.group(1) + mode, text, count=1)
        else:
            new = text.rstrip("\n") + ("\n" if text.strip() else "") + f"self_tuning: {mode}\n"
        if new != text:
            tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
            tmp.write_text(new, encoding="utf-8")
            os.replace(tmp, p)
        return True
    except (OSError, TypeError, ValueError):
        return False


def write_marker(reason: str, state_dir: Optional[str] = None) -> Optional[Path]:
    p = _apply.disabled_marker_path(state_dir)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps({"ts": time.time(), "reason": reason}) + "\n", encoding="utf-8")
        os.replace(tmp, p)
        return p
    except OSError:
        return None


def clear_marker(state_dir: Optional[str] = None) -> None:
    try:
        _apply.disabled_marker_path(state_dir).unlink()
    except FileNotFoundError:
        pass


# ---------------------------------------------------------------------------
# Exit criteria
# ---------------------------------------------------------------------------

@dataclass
class Criteria:
    ok: bool
    checks: List[tuple] = field(default_factory=list)  # (name, passed, detail)
    caps: Dict[str, int] = field(default_factory=dict)  # caps that would go live

    @property
    def failed(self) -> List[str]:
        return [f"{n}: {d}" for n, ok, d in self.checks if not ok]


def exit_criteria(flags_path: str, tests_rc: Optional[int], *, allow_marker: bool = False,
                  state_dir: Optional[str] = None) -> Criteria:
    """Evaluate every exit criterion (see the module docstring); never raises."""
    checks: List[tuple] = []
    caps: Dict[str, int] = {}

    mode = self_tuning_mode(path=flags_path) if Path(flags_path).is_file() else "missing"
    checks.append(("flag is shadow", mode == "shadow", f"self_tuning={mode}"))

    marker = _apply.is_disabled(state_dir)
    checks.append(("no rollback marker", allow_marker or not marker,
                   f"{_apply.disabled_marker_path(state_dir)} "
                   + ("present (re-enable with --clear-marker)" if marker else "absent")
                   + (" [--clear-marker]" if marker and allow_marker else "")))

    shadow_rows = _read_jsonl(shadow_path())
    checks.append(("shadow rows", len(shadow_rows) >= MIN_SHADOW_ROWS,
                   f"{len(shadow_rows)} >= {MIN_SHADOW_ROWS}"))

    tel = _read_jsonl(telemetry_path())
    checks.append(("telemetry rows", len(tel) >= MIN_TELEMETRY_ROWS,
                   f"{len(tel)} >= {MIN_TELEMETRY_ROWS}"))

    try:
        base = engine_static_caps()
        recs = learn(tel, base)
        learned = [r for r in recs if r.cap_source == "learned" and r.engine in _apply.CAP_ENV]
        caps = _apply.validate_recommendations(recs, base)
        if caps:
            detail = ", ".join(f"{e}={c} (static {base.get(e)})" for e, c in sorted(caps.items()))
        elif learned:
            detail = "learned caps not applicable: " + ", ".join(f"{r.engine}={r.cap}" for r in learned)
        else:
            why = "; ".join(f"{r.engine}: {r.why}" for r in recs if r.engine in _apply.CAP_ENV)
            detail = "no learned cap yet: " + (why or "no engine with an enforced cap")
        checks.append(("safe learned cap", bool(caps), detail))
    except _apply.UnsafeRecommendation as exc:
        caps = {}
        checks.append(("safe learned cap", False, f"refused by validate_recommendations: {exc}"))
    except Exception as exc:  # pragma: no cover - defensive
        caps = {}
        checks.append(("safe learned cap", False, f"error: {type(exc).__name__}: {exc}"))

    checks.append(("self-tuning tests pass", tests_rc == 0,
                   "not run" if tests_rc is None else f"rc={tests_rc}"))
    return Criteria(ok=all(ok for _, ok, _ in checks), checks=checks, caps=caps)


def exit_criteria_pass(flags_path: str, tests_rc: Optional[int], **kw: Any) -> bool:
    return exit_criteria(flags_path, tests_rc, **kw).ok


def run_selftune_tests() -> int:
    """Run the self-tuning test files; return pytest's rc (2 when it cannot start)."""
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    try:
        return subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                               *SELFTUNE_TESTS], cwd=str(REPO), env=env, timeout=1800).returncode
    except (OSError, subprocess.SubprocessError):
        return 2


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------

def _telemetry_summary() -> List[str]:
    shadow_rows = _read_jsonl(shadow_path())
    tel = _read_jsonl(telemetry_path())
    by_engine: Dict[str, int] = {}
    for r in tel:
        by_engine[str(r.get("engine") or "?")] = by_engine.get(str(r.get("engine") or "?"), 0) + 1
    out = ["", "## Telemetry", "",
           f"- shadow rows: {len(shadow_rows)} ({shadow_path()})",
           f"- round-telemetry rows: {len(tel)} ({telemetry_path()})"]
    out += [f"  - {e}: {n}" for e, n in sorted(by_engine.items())]
    return out


def write_report(action: str, ok: bool, lines: Sequence[str], *,
                 flags_path: Optional[str] = None, criteria: Optional[Criteria] = None) -> Optional[Path]:
    """Report in ``$HERMES_HOME/handoffs/reports/`` (never overwritten); None on error.

    The title comes from *action* (check / flip / rollback / auto-rollback),
    the outcome word from *ok*.
    """
    outcome = {"check": ("criteria pass", "criteria not met"),
               "flip": ("flipped shadow -> on", "refused")}.get(action, ("done", "failed"))
    body = [f"# {CARD}: self_tuning {action} - {outcome[0] if ok else outcome[1]}", "",
            f"- time: {datetime.now().astimezone().isoformat(timespec='seconds')}"]
    if flags_path:
        body.append(f"- flags file: {flags_path}")
    body += [f"- {ln}" for ln in lines]
    if criteria is not None:
        body += ["", "## Exit criteria", ""]
        body += [f"- [{'x' if ok_ else ' '}] {n}: {d}" for n, ok_, d in criteria.checks]
    body += _telemetry_summary()
    body += ["", "## Rollback (one command)", "",
             "    python -m factory.selftune.flip rollback --flags-path <repo>/config/factory-flags.yaml",
             "", "then commit `self_tuning: shadow` on main so new worktrees pick it up. "
             + "The marker keeps tuned caps off in every worktree until that lands."]
    try:
        return _exclusive_write(reports_dir(), f"{_stamp()}-{CARD}-selftune-{action}", ".md",
                                "\n".join(body) + "\n")
    except OSError:
        return None


# ---------------------------------------------------------------------------
# Operations
# ---------------------------------------------------------------------------

def do_flip(flags_path: str, tests_rc: Optional[int], *, clear: bool = False,
            state_dir: Optional[str] = None) -> tuple:
    """Return ``(rc, report_path, message)``."""
    crit = exit_criteria(flags_path, tests_rc, allow_marker=clear, state_dir=state_dir)
    if not crit.ok:
        rp = write_report("flip", False, ["no change made, no backup taken"] + crit.failed,
                          flags_path=flags_path, criteria=crit)
        return RC_REFUSED, rp, "exit criteria not met: " + "; ".join(crit.failed)
    bp = backup_flags(flags_path)
    if bp is None:
        rp = write_report("flip", False, ["backup failed; no change made"], flags_path=flags_path,
                          criteria=crit)
        return RC_REFUSED, rp, "backup failed"
    if not set_mode(flags_path, "on"):
        rp = write_report("flip", False, [f"flags write failed; backup {bp}"], flags_path=flags_path,
                          criteria=crit)
        return RC_REFUSED, rp, "flags write failed"
    if clear:
        clear_marker(state_dir)
    caps = ", ".join(f"{e}={c}" for e, c in sorted(crit.caps.items()))
    rp = write_report("flip", True, [f"backup: {bp}", f"caps going live: {caps}",
                                     "auto-rollback: `health` hook in factory-job.sh fin()"],
                      flags_path=flags_path, criteria=crit)
    return RC_OK, rp, f"self_tuning flipped to on (backup {bp})"


def rollback(reason: str, *, flags_path: Optional[str] = None, to: str = "shadow",
             card: str = "-", engine: str = "-", action: str = "rollback",
             state_dir: Optional[str] = None) -> tuple:
    """Marker + drop applied caps (+ set the flag when *flags_path* is given).

    Returns ``(ok, report_path)``.  The marker is written first so the tuned
    caps stop even if the flags write fails.
    """
    marker = write_marker(reason, state_dir)
    removed = _apply.rollback_to_shadow(card, engine, reason=f"{CARD} {action}: {reason}",
                                        state_dir=state_dir)
    flag_ok = True
    lines = [f"reason: {reason}", f"card/engine: {card}/{engine}",
             f"marker: {marker or 'NOT written (state dir unwritable)'}",
             f"applied caps removed: {removed}"]
    if flags_path:
        bp = backup_flags(flags_path)
        flag_ok = set_mode(flags_path, to)
        lines += [f"backup: {bp}", f"self_tuning -> {to}: {'ok' if flag_ok else 'WRITE FAILED'}"]
    else:
        lines.append("flags file not edited (job worktree); commit `self_tuning: shadow` on main")
    ok = flag_ok and marker is not None
    return ok, write_report(action, ok, lines, flags_path=flags_path)


def health_problem(engine: str, *, status: str = "", engine_rc: Optional[int] = None,
                   flags_path: Optional[str] = None, state_dir: Optional[str] = None) -> Optional[str]:
    """Why self_tuning must roll back after this round, or None (healthy / not live)."""
    if _apply.effective_mode(flags_path, state_dir) != "on":
        return None
    path = _apply.applied_path(state_dir)
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return f"health check: applied state unreadable ({exc})"
        stored = data.get("caps") if isinstance(data, dict) else None
        if not isinstance(stored, dict):
            return "health check: applied state has no caps map"
        base = engine_static_caps()
        bad = [why for e, c in stored.items() if (why := _apply.check_cap(e, c, base))]
        if bad:
            return "health check: unsafe stored cap: " + "; ".join(bad)
    tuned = _apply.effective_caps(flags_path=flags_path, state_dir=state_dir)
    if engine not in tuned:
        return None  # this round ran on the static cap: its outcome says nothing about tuning
    st = (status or "").strip()
    if (engine_rc not in (None, 0)) or st.startswith(("failed", "aborted")):
        return (f"failed round under tuned cap {engine}={tuned[engine]} "
                f"(status={st or '-'} engine_rc={engine_rc})")
    return None


def health(card: str, engine: str, *, round_: Optional[int] = None, status: str = "",
           engine_rc: Optional[int] = None, flags_path: Optional[str] = None,
           state_dir: Optional[str] = None) -> tuple:
    """Per-round hook: ``(rc, message)``; rc 11 when it auto-rolled back."""
    try:
        why = health_problem(engine, status=status, engine_rc=engine_rc,
                             flags_path=flags_path, state_dir=state_dir)
    except Exception as exc:  # a broken check is itself a failed health check
        why = f"health check error: {type(exc).__name__}: {exc}"
    if not why:
        return RC_OK, "healthy"
    reason = f"{card} r{round_ if round_ is not None else '?'}: {why}"
    _, rp = rollback(reason, card=card, engine=engine, action="auto-rollback", state_dir=state_dir)
    return RC_ROLLED_BACK, f"auto-rollback: {why} (report {rp})"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="python -m factory.selftune.flip",
                                 description="factory-68: self_tuning shadow -> on, rollback, auto-rollback")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("check", "flip"):
        p = sub.add_parser(name)
        p.add_argument("--flags-path", required=True)
        p.add_argument("--tests-rc", type=int, default=None,
                       help="rc of an already-run self-tuning test suite (default: run it now)")
        p.add_argument("--state-dir", default=None)
        if name == "flip":
            p.add_argument("--clear-marker", action="store_true",
                           help="deliberately re-enable after a rollback (removes the marker)")
    p = sub.add_parser("rollback")
    p.add_argument("--flags-path", required=True)
    p.add_argument("--to", choices=("shadow", "off"), default="shadow")
    p.add_argument("--reason", default="manual")
    p.add_argument("--state-dir", default=None)
    p = sub.add_parser("health")
    p.add_argument("--flags-path", default=None)
    p.add_argument("--card", required=True)
    p.add_argument("--engine", required=True)
    p.add_argument("--round", type=int, default=None)
    p.add_argument("--engine-rc", type=int, default=None)
    p.add_argument("--status", default="")
    p.add_argument("--state-dir", default=None)
    p = sub.add_parser("backup")
    p.add_argument("--flags-path", required=True)
    return ap


def main(argv: Optional[List[str]] = None) -> int:
    a = _parser().parse_args(argv)  # unknown arguments are an error (rc 2)

    if a.cmd == "backup":
        bp = backup_flags(a.flags_path)
        print(f"backup: {bp}" if bp else "error: backup failed", file=sys.stdout if bp else sys.stderr)
        return RC_OK if bp else RC_REFUSED

    if a.cmd in ("check", "flip"):
        tests_rc = a.tests_rc if a.tests_rc is not None else run_selftune_tests()
        if a.cmd == "check":
            crit = exit_criteria(a.flags_path, tests_rc, state_dir=a.state_dir)
            rp = write_report("check", crit.ok, ["no change made"], flags_path=a.flags_path, criteria=crit)
            for n, ok, d in crit.checks:
                print(f"[{'PASS' if ok else 'FAIL'}] {n}: {d}")
            print(f"report: {rp}")
            return RC_OK if crit.ok else RC_REFUSED
        rc, rp, msg = do_flip(a.flags_path, tests_rc, clear=a.clear_marker, state_dir=a.state_dir)
        print(msg, file=sys.stdout if rc == RC_OK else sys.stderr)
        print(f"report: {rp}")
        return rc

    if a.cmd == "rollback":
        ok, rp = rollback(a.reason, flags_path=a.flags_path, to=a.to, state_dir=a.state_dir)
        print(f"self_tuning rolled back to {a.to}{'' if ok else ' (with errors)'}; report: {rp}")
        return RC_OK if ok else RC_REFUSED

    rc, msg = health(a.card, a.engine, round_=a.round, status=a.status, engine_rc=a.engine_rc,
                     flags_path=a.flags_path, state_dir=a.state_dir)
    if rc != RC_OK:
        print(f"SELFTUNE {msg}", file=sys.stderr)
    return rc


if __name__ == "__main__":
    sys.exit(main())
