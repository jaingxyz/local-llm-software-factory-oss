"""factory.tuning.promotion_gate — eval-gated promotion and auto-rollback (factory-66).

Rules (the maintainer, 16 Nov 2026 10:16-10:17 PM PST: L4 promotion approved as
standing, only if the eval beats the baseline, with auto-rollback):

  * Every candidate eval is recorded to
    ``$KB/reports/lora-evals/<adapter-id>.json`` (scores, decision,
    ``beats_baseline``).  ``ops/tuning/promote-adapter.sh`` refuses any
    adapter without a recorded eval that beats the baseline, even with
    ``--force``; an adapter that was rolled back is never re-promoted.
  * The standing approval (``FACTORY_LORA_STANDING_APPROVAL=1``) replaces the
    manual first-promotion approve step; nothing else changes.
  * ``guard_serving`` runs after a promotion and before each weekly run: if
    :8000 serves a fused adapter and the health check fails, there is no
    passing eval record, or the live benchmark regresses below the recorded
    baseline, it runs ``ops/tuning/rollback-adapter.sh`` (stops any
    lora-candidate server, puts :8000 back on the base model) and records the
    rollback.
  * ``l4_gate_status`` tells factory-54 (first promote) whether it may
    promote: not if this card's eval failed or this card already promoted.

Reports go to ``$HERMES_HOME/handoffs/reports/``.  No secrets are written:
only scores, adapter ids, model paths and reasons.
"""
from __future__ import annotations

import json
import os
import subprocess
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from factory import external_names
from factory.flags import REPO_ROOT

CARD = "factory-66-l4-import-fix-and-eval-promote"
EVALS_DIR = "lora-evals"
SERVING_STATE_FILE = "lora-serving-state.json"
STANDING_APPROVAL_ENV = "FACTORY_LORA_STANDING_APPROVAL"
ROLLBACK_SCRIPT = Path(REPO_ROOT) / "ops" / "tuning" / "rollback-adapter.sh"
HEALTH_TIMEOUT_S = 300.0  # a 35B reload takes minutes; don't roll back a slow start
_TRUE = ("1", "true", "yes", "on")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _reports(kb_root: Path) -> Path:
    from factory.tuning.job import REPORTS_DIR

    return Path(kb_root) / REPORTS_DIR


def standing_approval() -> bool:
    """True when the standing L4 promotion approval is enabled for this run."""
    return os.environ.get(STANDING_APPROVAL_ENV, "").strip().lower() in _TRUE


def report_only() -> bool:
    """True when the standing approval is explicitly off (e.g. ``=0``): evaluate and report,
    never promote (not even a later promotion). Unset keeps the manual first-promote step."""
    raw = (os.environ.get(STANDING_APPROVAL_ENV) or "").strip().lower()
    return raw != "" and raw not in _TRUE


# ---------------------------------------------------------------------------
# Recorded evals
# ---------------------------------------------------------------------------

def eval_record_path(kb_root: Path, adapter_id: str) -> Path:
    return _reports(kb_root) / EVALS_DIR / f"{adapter_id}.json"


def load_eval_record(kb_root: Path, adapter_id: str) -> Optional[Dict[str, Any]]:
    path = eval_record_path(kb_root, adapter_id)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write_json(path: Path, data: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _update_gate(kb_root: Path, **fields: Any) -> Dict[str, Any]:
    from factory.tuning.job import load_promotion_state, save_promotion_state

    state = load_promotion_state(kb_root)
    gate = dict(state.get("l4_gate") or {})
    gate.update(fields, card=CARD, updated_at=_now_iso())
    state["l4_gate"] = gate
    save_promotion_state(state, kb_root)
    return gate


def record_eval(
    kb_root: Path,
    adapter_id: str,
    decision: Any,
    bench_base: Optional[float],
    bench_adapter: Optional[float],
    heldout_base: Optional[float],
    heldout_adapter: Optional[float],
    margin_required: float,
    eval_error: str = "",
    counts: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """Persist the candidate-vs-baseline eval and update the L4 gate.

    *eval_error* (an arm had no valid score) records eval "error", distinct
    from "failed" (a real score that did not beat the baseline); it never
    beats the baseline.
    """
    beats = not eval_error and bool(getattr(decision, "promoted", False) or getattr(decision, "notify", False))
    outcome = "error" if eval_error else ("passed" if beats else "failed")
    record = {
        "card": CARD,
        "adapter_id": adapter_id,
        "recorded_at": _now_iso(),
        "benchmark_base": bench_base,
        "benchmark_adapter": bench_adapter,
        "heldout_base": heldout_base,
        "heldout_adapter": heldout_adapter,
        "margin": getattr(decision, "margin", 0.0),
        "margin_required": margin_required,
        "benchmark_regression": bool(getattr(decision, "benchmark_regression", False)),
        "beats_baseline": beats,
        "eval": outcome,
        "eval_error": eval_error,
        "counts": dict(counts or {}),
        "reason": getattr(decision, "reason", ""),
        "rolled_back": False,
    }
    _write_json(eval_record_path(kb_root, adapter_id), record)
    # "promoted" / "rolled_back" are sticky: a later eval never clears them.
    _update_gate(
        kb_root, eval_adapter_id=adapter_id, eval=outcome,
        evaluated_at=record["recorded_at"],
    )
    return record


def eval_beats_baseline(kb_root: Path, adapter_id: str) -> Tuple[bool, str]:
    """(ok, reason): may *adapter_id* be served as the default on :8000?"""
    rec = load_eval_record(kb_root, adapter_id)
    if rec is None:
        return False, f"no recorded eval for {adapter_id}"
    if rec.get("rolled_back"):
        return False, f"{adapter_id} was rolled back: {rec.get('rollback_reason', 'regression')}"
    if rec.get("beats_baseline") is not True:
        return False, f"recorded eval for {adapter_id} did not beat the baseline: {rec.get('reason', '')}"
    base, cand = rec.get("benchmark_base"), rec.get("benchmark_adapter")
    if not isinstance(base, (int, float)) or not isinstance(cand, (int, float)) or cand < base:
        return False, f"recorded eval for {adapter_id} has no benchmark win over the baseline"
    return True, (
        f"recorded eval beats baseline (benchmark {cand:.4f} >= {base:.4f}, "
        f"held-out {rec.get('heldout_adapter', 0.0):.4f} vs {rec.get('heldout_base', 0.0):.4f})"
    )


def mark_promoted(kb_root: Path, adapter_id: str) -> None:
    rec = load_eval_record(kb_root, adapter_id)
    if rec is not None:
        rec["promoted_at"] = _now_iso()
        _write_json(eval_record_path(kb_root, adapter_id), rec)
    _update_gate(kb_root, promoted_adapter_id=adapter_id, promoted=True, promoted_at=_now_iso())


def l4_gate_status(kb_root: Path) -> Dict[str, Any]:
    """Whether factory-54 (first promote) may promote, and why.

    Not if this card's eval failed or this card already promoted (even if it
    was rolled back since).  Any promotion still needs a passing eval record.
    """
    from factory.tuning.job import load_promotion_state

    gate = load_promotion_state(kb_root).get("l4_gate") or {}
    if gate.get("promoted"):
        why = f"{CARD} already promoted {gate.get('promoted_adapter_id')}"
        if gate.get("rolled_back"):
            why += " (rolled back since)"
        return {"may_promote": False, "reason": why, "l4_gate": gate}
    if gate.get("eval") == "error":
        return {"may_promote": False,
                "reason": f"{CARD} eval error for {gate.get('eval_adapter_id')} (no valid score; "
                          "re-run with --eval-only)", "l4_gate": gate}
    if gate.get("eval") == "failed":
        return {"may_promote": False,
                "reason": f"{CARD} eval failed for {gate.get('eval_adapter_id')}", "l4_gate": gate}
    if gate.get("eval") == "passed":
        return {"may_promote": True,
                "reason": f"{CARD} eval passed for {gate.get('eval_adapter_id')}, not promoted",
                "l4_gate": gate}
    return {"may_promote": True,
            "reason": f"{CARD} has recorded no eval yet (promotion still needs a passing eval)",
            "l4_gate": gate}


# ---------------------------------------------------------------------------
# Serving state + guard
# ---------------------------------------------------------------------------

def serving_state(kb_root: Path) -> Dict[str, Any]:
    try:
        data = json.loads((_reports(kb_root) / SERVING_STATE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def record_serving_base(kb_root: Path, base_model: str, source: str = "") -> Dict[str, Any]:
    """Record the real base model id in lora-serving-state.json (key ``base_model_id``).

    Informational (dashboards, humans): the id of the base the job was configured for when the
    live server was last confirmed to serve it. The gate that keeps a wrong-base adapter from
    being served compares the adapter's own recorded base with the configured one (``base-ok``,
    ``fuse``, ``--eval-only``). ``base_model`` (the model argument rollback serves) is left
    alone. Also records ``active_adapter`` (the served adapter id, or None for the plain base).
    Rewrites only when one of them changed."""
    data = serving_state(kb_root)
    active = serving_adapter_id(kb_root)
    if data.get("base_model_id") == base_model and "active_adapter" in data and data["active_adapter"] == active:
        return data
    data.update(base_model_id=base_model, base_model_source=source or None, base_recorded_at=_now_iso(),
                active_adapter=active)
    _write_json(_reports(kb_root) / SERVING_STATE_FILE, data)
    return data


LAST_RUN_RESULTS = ("skipped", "trained", "promoted", "eval_error")


def record_last_run(kb_root: Path, result: str, reason: str, adapter_id: Optional[str] = None) -> Dict[str, Any]:
    """Record the weekly run's outcome as ``last_run`` in lora-serving-state.json (dashboard)."""
    if result not in LAST_RUN_RESULTS:
        raise ValueError(f"unknown LoRA run result {result!r}")
    data = serving_state(kb_root)
    data["last_run"] = {"at": _now_iso(), "result": result, "reason": str(reason)[:500],
                        "adapter_id": adapter_id}
    _write_json(_reports(kb_root) / SERVING_STATE_FILE, data)
    return data


def serving_adapter_id(kb_root: Path, fused_root: Optional[Path] = None) -> Optional[str]:
    """The adapter :8000 serves per lora-serving-state.json, else None (base)."""
    from factory.tuning.job import FUSED_MODELS_DIR, validate_adapter_id

    current = str(serving_state(kb_root).get("current_model") or "")
    if not current:
        return None
    root = Path(fused_root or FUSED_MODELS_DIR)
    p = Path(current)
    if p.parent != root:
        return None
    return p.name if validate_adapter_id(p.name) else None


def run_rollback(kb_root: Path) -> Tuple[bool, str]:
    """ops/tuning/rollback-adapter.sh (no arg): stop the candidate, :8000 -> base."""
    env = os.environ.copy()
    env[external_names.KB_ROOT_ENV] = str(kb_root)
    env[external_names.LEGACY_KB_ROOT_ENV] = str(kb_root)
    try:
        proc = subprocess.run(
            ["bash", str(ROLLBACK_SCRIPT)], capture_output=True, text=True,
            check=False, env=env, timeout=1800,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, f"rollback-adapter.sh did not run: {e}"
    out = "\n".join((proc.stdout or "").strip().splitlines()[-3:] + (proc.stderr or "").strip().splitlines()[-3:])
    return proc.returncode == 0, out


def record_rollback(kb_root: Path, adapter_id: str, reason: str, ok: bool) -> None:
    from factory.tuning.job import load_promotion_state, save_promotion_state

    state = load_promotion_state(kb_root)
    state.setdefault("rollbacks", []).append(
        {"adapter_id": adapter_id, "at": _now_iso(), "reason": reason, "ok": ok}
    )
    save_promotion_state(state, kb_root)
    rec = load_eval_record(kb_root, adapter_id)
    if rec is not None:
        rec.update(rolled_back=True, rollback_reason=reason, rolled_back_at=_now_iso())
        _write_json(eval_record_path(kb_root, adapter_id), rec)
    gate = load_promotion_state(kb_root).get("l4_gate") or {}
    if gate.get("promoted_adapter_id") == adapter_id:
        _update_gate(kb_root, rolled_back=True, rollback_reason=reason)


@dataclass
class GuardResult:
    adapter_id: Optional[str] = None
    action: str = "none"  # none | ok | rolled_back | rollback_failed
    reason: str = ""
    healthy: Optional[bool] = None
    benchmark_live: Optional[float] = None
    benchmark_baseline: Optional[float] = None
    rollback_output: str = ""

    def summary(self) -> str:
        if self.action == "none":
            return f"L4 guard: {self.reason}"
        return f"L4 guard: {self.action} adapter={self.adapter_id} — {self.reason}"


def guard_serving(
    kb_root: Path,
    *,
    health_only: bool = False,
    benchmark_path: Optional[Path] = None,
    client_factory: Optional[Callable[[Any], Any]] = None,
    rollback_fn: Optional[Callable[[Path], Tuple[bool, str]]] = None,
    health_timeout_s: float = HEALTH_TIMEOUT_S,
    sleep: Callable[[float], None] = time.sleep,
    fused_root: Optional[Path] = None,
    chat_check: Optional[Callable[[Any, str], str]] = None,
) -> GuardResult:
    """Auto-rollback if :8000 serves an adapter that is unhealthy or regressed.

    *chat_check* (endpoint, model) -> "" or why, runs after the benchmark check when not
    *health_only*: a failed chat smoke check rolls back like a regression."""
    from factory.tuning.job import (
        CandidateServeError, base_endpoint, run_benchmark, wait_for_models,
    )

    kb_root = Path(kb_root)
    adapter_id = serving_adapter_id(kb_root, fused_root)
    if adapter_id is None:
        return GuardResult(reason=":8000 serves the base model; nothing to guard")
    res = GuardResult(adapter_id=adapter_id)
    reason = ""

    ok, why = eval_beats_baseline(kb_root, adapter_id)
    if not ok:
        reason = f"no passing eval: {why}"
    else:
        res.benchmark_baseline = (load_eval_record(kb_root, adapter_id) or {}).get("benchmark_base")
        why = ":8000 /v1/models not answering"
        try:
            ep = base_endpoint()
            model = wait_for_models(ep, client_factory, timeout_s=health_timeout_s, sleep=sleep)
        except CandidateServeError as e:
            model, ep, why = None, None, str(e)
        res.healthy = model is not None
        if model is None:
            reason = f"health check failed: {why}"
        elif not health_only:
            res.benchmark_live = run_benchmark(benchmark_path, ep, model, client_factory)
            if res.benchmark_live is None:
                reason = "eval regression check could not run (no benchmark score); failing closed"
            elif res.benchmark_live < float(res.benchmark_baseline):
                reason = (
                    f"eval regression: live benchmark {res.benchmark_live:.4f} "
                    f"< baseline {float(res.benchmark_baseline):.4f}"
                )
            elif chat_check is not None:
                why = chat_check(ep, model)
                if why:
                    reason = f"chat check failed: {why}"

    if not reason:
        res.action = "ok"
        res.reason = "healthy" if health_only else (
            f"healthy; live benchmark {res.benchmark_live:.4f} >= baseline "
            f"{float(res.benchmark_baseline):.4f}" + ("; chat check passed" if chat_check else "")
        )
        return res

    rb_ok, out = (rollback_fn or run_rollback)(kb_root)
    res.rollback_output = out
    res.action = "rolled_back" if rb_ok else "rollback_failed"
    res.reason = reason
    record_rollback(kb_root, adapter_id, reason, rb_ok)
    write_handoff_report("l4-auto-rollback", guard_report_lines(res))
    return res


def guard_report_lines(res: GuardResult) -> List[str]:
    lines = [
        f"# L4 auto-rollback guard — {res.action}",
        "",
        f"- Card: {CARD}",
        f"- Adapter: {res.adapter_id}",
        f"- Reason: {res.reason}",
        f"- Health check: {'n/a' if res.healthy is None else ('ok' if res.healthy else 'FAILED')}",
        f"- Live benchmark: {_fmt(res.benchmark_live)}; recorded baseline: {_fmt(res.benchmark_baseline)}",
    ]
    if res.action in ("rolled_back", "rollback_failed"):
        lines += [
            f"- Rollback (ops/tuning/rollback-adapter.sh): {'ok — :8000 on the base model, lora-candidate stopped' if res.action == 'rolled_back' else 'FAILED'}",
            "- The adapter's eval record is marked rolled_back; it is never re-promoted.",
            "- factory-54 gate: `python -m factory.tuning.job gate-status`.",
        ]
        if res.rollback_output:
            lines += ["", "```", res.rollback_output, "```"]
    return lines


def _fmt(v: Optional[float]) -> str:
    return "n/a" if v is None else f"{float(v):.4f}"


# ---------------------------------------------------------------------------
# Handoff reports
# ---------------------------------------------------------------------------

def handoff_reports_dir(hermes_home: Optional[str] = None) -> Path:
    home = hermes_home or os.environ.get("HERMES_HOME") or os.path.expanduser("~/.hermes")
    return Path(home) / "handoffs" / "reports"


def write_handoff_report(
    slug: str, lines: List[str], hermes_home: Optional[str] = None,
    now: Optional[datetime] = None,
) -> Optional[Path]:
    """Write ``<YYYYmmdd-HHMMSS>-<slug>.md``; None if the dir is unwritable."""
    from factory.tuning.job import LA_TZ

    stamp = (now or datetime.now(timezone.utc)).astimezone(LA_TZ).strftime("%Y%m%d-%H%M%S")
    d = handoff_reports_dir(hermes_home)
    path = d / f"{stamp}-{slug}.md"
    try:
        d.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    except OSError:
        return None
    return path


def as_dict(res: GuardResult) -> Dict[str, Any]:
    return asdict(res)
