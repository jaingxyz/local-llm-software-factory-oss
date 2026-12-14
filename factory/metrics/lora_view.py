"""factory-98: LoRA section of the factory-metrics dashboard.

Read-only.  Builds the ``lora`` block of the collector snapshot from the
state and report files the weekly QLoRA job (``factory/tuning/job.py``,
``ops/tuning/``) already writes, plus one local probe of :8000.  Nothing here
trains, fuses, serves, promotes or rolls back; the rollback command is shown
as text only.

Sources (``$KB`` = ``$FACTORY_METRICS_LORA_KB_ROOT``, else ``$KB_MEMORY_ROOT``
/ the legacy env / ``external_names.DEFAULT_KB_ROOT``; ``$HH`` =
``$HERMES_HOME`` or ``~/.hermes``):

* ``$KB/reports/lora-serving-state.json``  ``current_model`` (+ base/previous)
* ``http://127.0.0.1:8000/v1/models`` (``$FACTORY_METRICS_LORA_PROBE_URL``;
  ``off`` disables) and ``ps -axo args`` for the live ``rapid-mlx serve`` on :8000
* ``$KB/datasets/manifest.json``  ``new_since_last_training`` / ``last_training_at``
  only, the same counter ``count_new_pairs`` reads.  No pair text is opened.
* ``$HH/cron/jobs.json``  job ``16583f8854d4``: id, name, enabled, state,
  schedule, last/next run, last status.  ``script`` / ``prompt`` are never read out.
* ``$HH/cron/output/16583f8854d4/*``  one file per run (status, duration)
* ``$KB/reports/lora-*.md`` and ``$HH/handoffs/reports/*qwen-lora*``  run reports
* ``$KB/reports/lora-evals/<adapter-id>.json``  candidate vs base eval records
* ``$KB/reports/lora-promotion-state.json``  promotions, ``rollbacks``, ``l4_gate``
* ``$HH/handoffs/reports/*l4-auto-rollback*``  guard rollback reports

Gap rule (factory-58): a missing or unparseable source goes under ``gaps``
and its figures stay ``None``; nothing is estimated or zero-filled.
"""

from __future__ import annotations

import glob
import json
import os
import re
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional
from zoneinfo import ZoneInfo

from factory import external_names

CRON_ID = "16583f8854d4"
CRON_NAME = "qwen-lora-weekly"
ROLLBACK_COMMAND = "bash ops/tuning/rollback-adapter.sh"
PROBE_URL = "http://127.0.0.1:8000/v1/models"
PROBE_TIMEOUT_S = 3.0
PORT = 8000
TZ = ZoneInfo("America/Los_Angeles")
MAX_RUNS = 40
MAX_DETAIL = 300
WRITE_STATE_HINT = ("Write it with: python -m factory.tuning.job --write-state-only "
                    "(the weekly loop also writes it when it starts)")

_ADAPTER_RE = re.compile(r"adapter-\d{8}-\d+")
# The wrapper can exit 0 while training itself failed: these lines decide it.
_TRAIN_FAILED_RE = re.compile(r"SKIPPED\s*[—-]+\s*training failed", re.I)
_OOM_RE = re.compile(r"Insufficient Memory|kIOGPUCommandBufferCallbackErrorOutOfMemory|out of memory|"
                     r"\bOOM\b|Killed: ?9", re.I)
_SKIPPED_RE = re.compile(r"SKIPPED\s*[—-]+\s*(.+)|^\s*Skipped:\s*(.+)", re.I | re.M)
_ERROR_RE = re.compile(r"ModuleNotFoundError|Traceback \(most recent call last\)|^Error:", re.M)
_SUMMARY_RE = re.compile(r"LoRA training \S+: .+")
_RC_RE = re.compile(r"\bexit(?:ed)?(?: with)?(?: code| status|_code)?\s*[:=]?\s*(-?\d+)\b", re.I)
_RUNTIME_RE = re.compile(r"\*\*Run Time:\*\*\s*(.+)|^Run Time:\s*(.+)", re.M)
_STAMP_RE = re.compile(r"(\d{4})-?(\d{2})-?(\d{2})[_T -]?(\d{2})[:-]?(\d{2})[:-]?(\d{2})")
# Any heading that introduces the job's prompt / script: never scanned or shown.
_PROMPT_HEAD_RE = re.compile(r"^#+\s*(prompt|script)\b", re.I)
_CRON_FIELDS = ("id", "name", "enabled", "state", "paused", "schedule_display", "last_run_at",
                "next_run_at", "last_status")
_GATE_FIELDS = ("card", "eval", "eval_adapter_id", "evaluated_at", "promoted", "promoted_adapter_id",
                "promoted_at", "rolled_back", "rollback_reason", "updated_at")
_EVAL_SCORES = ("benchmark_base", "benchmark_adapter", "heldout_base", "heldout_adapter")

Probe = Callable[[str], Optional[list[str]]]
Runner = Callable[[list[str]], Any]


# --------------------------------------------------------------------------- helpers

def _min_pairs(job: Any) -> int:
    """The configured pair gate; a broken config/lora.yaml must not take the whole view down."""
    try:
        return job.min_pairs()
    except Exception:  # noqa: BLE001 -- LoraConfigError or unreadable file
        return job.lora_config.DEFAULT_MIN_PAIRS


def kb_root() -> str:
    return (os.environ.get("FACTORY_METRICS_LORA_KB_ROOT")
            or external_names.kb_root_from_env(external_names.DEFAULT_KB_ROOT))


def hermes_home() -> str:
    return os.environ.get("HERMES_HOME") or os.path.expanduser("~/.hermes")


def _fmt_ts(ts: Optional[float]) -> Optional[str]:
    return None if ts is None else datetime.fromtimestamp(ts, TZ).isoformat(timespec="seconds")


def _parse_time(v: Any) -> Optional[float]:
    """ISO-8601 (offset-less = PT) or epoch seconds -> epoch; None if unparseable."""
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return float(v)
    if not isinstance(v, str) or not v.strip():
        return None
    s = v.strip().replace("Z", "+00:00")
    try:
        d = datetime.fromisoformat(s)
    except ValueError:
        m = _STAMP_RE.search(s)
        if not m:
            return None
        d = datetime(*(int(x) for x in m.groups()))
    if d.tzinfo is None:
        d = d.replace(tzinfo=TZ)
    return d.timestamp()


def _read_json(path: str) -> tuple[Any, Optional[str]]:
    """(data, error): error is None on success, 'missing' or a parse message."""
    if not os.path.exists(path):
        return None, "missing"
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f), None
    except (OSError, ValueError) as e:
        return None, f"unreadable: {type(e).__name__}"


def _read_text(path: str) -> Optional[str]:
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return None


def _num(v: Any) -> Optional[float]:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


class _Redact:
    """Keeps the external KB / home path out of displayed detail lines."""

    def __init__(self, kb: str):
        self.subs = [(kb, "$KB_MEMORY_ROOT")] if kb else []
        home = os.path.expanduser("~")
        if home and home != "/":
            self.subs.append((home, "~"))

    def __call__(self, s: Optional[str]) -> Optional[str]:
        if s is None:
            return None
        for a, b in self.subs:
            s = s.replace(a, b)
        s = " ".join(s.split())
        return s[:MAX_DETAIL] + ("…" if len(s) > MAX_DETAIL else "")


def _visible_text(text: str) -> str:
    """Drop any prompt/script section (Hermes cron output layout) before scanning."""
    out, skip = [], False
    for line in text.splitlines():
        if line.startswith("#"):
            skip = bool(_PROMPT_HEAD_RE.match(line))
        if not skip:
            out.append(line)
    return "\n".join(out)


def classify_output(text: str) -> dict[str, Any]:
    """Outcome of one weekly run from its stdout / report text.

    ``training_failed`` wins over a clean wrapper exit: "SKIPPED — training failed"
    or an OOM / Metal insufficient-memory line is a failed training run.
    """
    vis = _visible_text(text)
    summary = next((m.group(0) for m in _SUMMARY_RE.finditer(vis)), None)
    oom = _OOM_RE.search(vis)
    rc = _RC_RE.search(vis)
    res: dict[str, Any] = {"summary": summary, "oom": bool(oom),
                           "wrapper_rc": int(rc.group(1)) if rc else None}
    if _TRAIN_FAILED_RE.search(vis) or oom:
        line = next((ln for ln in vis.splitlines() if _TRAIN_FAILED_RE.search(ln) or _OOM_RE.search(ln)), "")
        res.update(status="training_failed", detail=line.strip())
    elif _ERROR_RE.search(vis):
        line = next((ln for ln in vis.splitlines() if _ERROR_RE.search(ln)), "")
        res.update(status="error", detail=line.strip())
    elif re.search(r"\bpromoted=adapter-", vis):
        res.update(status="promoted", detail=summary)
    elif re.search(r"\brolled_back=adapter-|L4 auto-rollback guard — rolled_back", vis):
        res.update(status="rolled_back", detail=summary)
    elif (m := _SKIPPED_RE.search(vis)):
        res.update(status="skipped", detail=(m.group(1) or m.group(2) or "").strip())
    elif re.search(r"LoRA training \S+: adapter=", vis):
        res.update(status="trained", detail=summary)
    elif re.search(r"qwen-lora dry-run|--dry-run|Verdict:", vis, re.I):
        res.update(status="dry_run", detail=summary)
    else:
        res.update(status="unknown", detail=None)
    return res


# --------------------------------------------------------------------------- 1. serving

def default_probe(url: str) -> Optional[list[str]]:
    """Model ids :8000 reports, or None if it does not answer (loopback only)."""
    if not url.startswith(("http://127.0.0.1:", "http://localhost:")):
        return None
    try:
        # nosemgrep: python.lang.security.audit.dynamic-urllib-use-detected.dynamic-urllib-use-detected -- URL comes from local config or env, not request input
        with urllib.request.urlopen(url, timeout=PROBE_TIMEOUT_S) as r:  # noqa: S310 - loopback only
            d = json.loads(r.read().decode("utf-8", "replace"))
    except (OSError, ValueError):
        return None
    rows = d.get("data") if isinstance(d, dict) else None
    if not isinstance(rows, list):
        return None
    return [str(x.get("id")) for x in rows if isinstance(x, dict) and x.get("id")]


def live_serve_args(runner: Optional[Runner]) -> Optional[list[str]]:
    """Running ``rapid-mlx … serve … --port 8000`` command lines, None if ps is unavailable."""
    if runner is None:
        return None
    try:
        res = runner(["ps", "-axo", "args"])
    except Exception:  # noqa: BLE001 - probe only
        return None
    if getattr(res, "returncode", 1) != 0:
        return None
    out = []
    for line in (getattr(res, "stdout", "") or "").splitlines():
        if re.search(r"rapid-mlx.* serve", line) and re.search(rf"--port {PORT}(\s|$)", line) \
                and "pytest" not in line and "grep " not in line:
            out.append(line.strip())
    return out


def _model_kind(name: Optional[str]) -> Optional[dict[str, Any]]:
    if not name:
        return None
    m = _ADAPTER_RE.search(name)
    return {"kind": "adapter", "adapter_id": m.group(0), "model": name} if m else \
        {"kind": "base", "adapter_id": None, "model": name}


def _serve_arg_model(line: str) -> Optional[str]:
    m = re.search(r"\bserve\s+(\S+)", line)
    return m.group(1) if m else None


def serving_view(kb: str, probe: Optional[Probe], runner: Optional[Runner], probe_url: str,
                 gap: Callable[[str, str], None], redact: _Redact) -> dict[str, Any]:
    path = os.path.join(kb, "reports", "lora-serving-state.json")
    data, err = _read_json(path)
    state: Optional[dict[str, Any]] = None
    data = data if isinstance(data, dict) else {}
    if err:
        gap("lora_serving_state", f"lora-serving-state.json {err}: recorded serving model unknown. "
                                  f"{WRITE_STATE_HINT}")
    elif data.get("current_model"):
        state = _model_kind(str(data["current_model"]))
        state.update(base_model=data.get("base_model"), previous_model=data.get("previous_model"))
    elif data.get("base_model_id"):
        # Written by the loop at startup (base model, active adapter or none) before any promote.
        active = data.get("active_adapter")
        state = {"kind": "adapter" if active else "base", "adapter_id": active or None,
                 "model": str(active or data["base_model_id"]), "base_model": None, "previous_model": None}
    else:
        gap("lora_serving_state", f"lora-serving-state.json has no current_model or base_model_id. {WRITE_STATE_HINT}")
    if state:
        state["base_model_id"] = data.get("base_model_id")
        for k in ("model", "base_model", "previous_model", "base_model_id"):
            state[k] = redact(state.get(k)) if state.get(k) else state.get(k)

    live: Optional[dict[str, Any]] = None
    models = None
    if probe is None or probe_url.lower() == "off":
        gap("lora_serving_live", "live :8000 probe disabled (FACTORY_METRICS_LORA_PROBE_URL=off)")
    else:
        models = probe(probe_url)
        if models is None:
            gap("lora_serving_live", f"{probe_url} did not answer: live serving model unknown")
    args = live_serve_args(runner)
    arg_models = [m for m in (_serve_arg_model(a) for a in (args or [])) if m]
    if models:
        adapters = [m for m in models if _ADAPTER_RE.search(m)]
        live = _model_kind(adapters[0] if adapters else models[0])
        live["source"] = "/v1/models"
    elif arg_models:
        live = _model_kind(arg_models[0])
        live["source"] = "serve args"
    if live:
        live["model"] = redact(live["model"])
        live["models"] = [redact(m) for m in (models or [])]
        live["serve_args_model"] = redact(arg_models[0]) if arg_models else None
    if args is None:
        gap("lora_serving_args", "ps unavailable: live rapid-mlx serve args not checked")

    agree: Optional[bool] = None
    note = None
    if state and live:
        agree = state["kind"] == live["kind"] and state["adapter_id"] == live["adapter_id"]
        if not agree:
            note = (f"DISAGREE: lora-serving-state.json says {state['kind']} "
                    f"{state['adapter_id'] or state['model']}, live :8000 reports {live['kind']} "
                    f"{live['adapter_id'] or live['model']}")
    if live and live.get("serve_args_model"):
        a = _model_kind(live["serve_args_model"])
        if a and (a["kind"], a["adapter_id"]) != (live["kind"], live["adapter_id"]):
            note = (note + "; " if note else "") + (
                f"DISAGREE: /v1/models reports {live['kind']} but the running serve args show "
                f"{a['kind']} {a['adapter_id'] or a['model']}")
            agree = False
    last = data.get("last_run") if isinstance(data.get("last_run"), dict) else None
    last_run = None
    if last:
        last_run = {"at": _fmt_ts(_parse_time(last.get("at"))), "result": str(last.get("result") or "") or None,
                    "reason": redact(str(last.get("reason") or "")[:MAX_DETAIL]) or None,
                    "adapter_id": last.get("adapter_id") or None}
    return {"state": state, "live": live, "agree": agree, "note": note, "probe_url": probe_url,
            "base_model_id": redact(str(data["base_model_id"])) if data.get("base_model_id") else None,
            "last_run": last_run}


# --------------------------------------------------------------------------- 2. pairs

def pairs_view(kb: str, min_pairs: int, gap: Callable[[str, str], None]) -> dict[str, Any]:
    """Same counter as ``factory.tuning.job.count_new_pairs``, but missing stays None (a gap)."""
    path = os.path.join(kb, "datasets", "manifest.json")
    data, err = _read_json(path)
    count = None
    last = None
    if err:
        gap("lora_pairs", f"datasets/manifest.json {err}: new-pair count unknown (the job would count 0)")
    elif not isinstance(data, dict) or "new_since_last_training" not in data:
        gap("lora_pairs", "datasets/manifest.json has no new_since_last_training")
    else:
        try:
            count = int(data["new_since_last_training"])
        except (TypeError, ValueError):
            gap("lora_pairs", "datasets/manifest.json new_since_last_training is not a number")
        last = _fmt_ts(_parse_time(data.get("last_training_at")))
    return {"new_since_last_training": count, "min_pairs": min_pairs,
            "gate_met": None if count is None else count >= min_pairs,
            "short_by": None if count is None else max(0, min_pairs - count),
            "last_training_at": last}


# --------------------------------------------------------------------------- 3. cron

def _cron_jobs(data: Any) -> list[dict[str, Any]]:
    jobs = data.get("jobs", data) if isinstance(data, dict) else data
    if isinstance(jobs, dict):
        jobs = list(jobs.values())
    return [j for j in jobs if isinstance(j, dict)] if isinstance(jobs, list) else []


def cron_view(hh: str, gap: Callable[[str, str], None]) -> dict[str, Any]:
    """Only schedule / run times / status of the weekly job; never script or prompt."""
    data, err = _read_json(os.path.join(hh, "cron", "jobs.json"))
    out: dict[str, Any] = {"id": CRON_ID, "name": CRON_NAME, "found": False, "schedule": None,
                           "enabled": None, "state": None, "last_run_at": None, "next_run_at": None,
                           "last_status": None}
    if err:
        gap("lora_cron", f"cron/jobs.json {err}: last/next weekly run unknown")
        return out
    job = next((j for j in _cron_jobs(data) if str(j.get("id")) == CRON_ID), None) or \
        next((j for j in _cron_jobs(data) if j.get("name") == CRON_NAME), None)
    if job is None:
        gap("lora_cron", f"cron {CRON_ID} ({CRON_NAME}) not in cron/jobs.json")
        return out
    safe = {k: job.get(k) for k in _CRON_FIELDS if k in job}
    sched = job.get("schedule")
    if isinstance(sched, dict):
        sched = sched.get("display") or sched.get("expr") or sched.get("cron")
    out.update(found=True, name=safe.get("name") or CRON_NAME, enabled=safe.get("enabled"),
               state=safe.get("state") or ("paused" if safe.get("paused") else None),
               schedule=safe.get("schedule_display") or (sched if isinstance(sched, str) else None),
               last_status=safe.get("last_status") if isinstance(safe.get("last_status"), str) else None,
               last_run_at=_fmt_ts(_parse_time(safe.get("last_run_at"))),
               next_run_at=_fmt_ts(_parse_time(safe.get("next_run_at"))))
    if out["next_run_at"] is None:
        gap("lora_cron", f"cron {CRON_ID} has no next_run_at")
    return out


# --------------------------------------------------------------------------- 4. runs

def _run_start(path: str, text: str) -> Optional[float]:
    m = _RUNTIME_RE.search(text)
    if m:
        t = _parse_time(m.group(1) or m.group(2))
        if t is not None:
            return t
    m = _STAMP_RE.search(os.path.basename(path))
    return _parse_time(m.group(0)) if m else None


def cron_runs(hh: str, gap: Callable[[str, str], None], redact: _Redact) -> list[dict[str, Any]]:
    d = os.path.join(hh, "cron", "output", CRON_ID)
    if not os.path.isdir(d):
        gap("lora_runs", f"no cron output dir cron/output/{CRON_ID}: run status/duration unknown")
        return []
    rows = []
    for path in sorted(glob.glob(os.path.join(d, "*"))):
        if not os.path.isfile(path):
            continue
        text = _read_text(path)
        if text is None:
            gap("lora_runs", f"unreadable cron output {os.path.basename(path)}")
            continue
        try:
            end = os.path.getmtime(path)
        except OSError:
            end = None
        start = _run_start(path, text)
        c = classify_output(text)
        dur = round(end - start) if start is not None and end is not None and end >= start else None
        rows.append({"source": "cron output", "file": os.path.basename(path), "started_at": _fmt_ts(start),
                     "ended_at": _fmt_ts(end), "duration_s": dur, "status": c["status"],
                     "wrapper_rc": c["wrapper_rc"], "oom": c["oom"], "detail": redact(c["detail"]),
                     "_ts": start if start is not None else end})
    if not rows:
        gap("lora_runs", f"cron/output/{CRON_ID} is empty: the weekly job has not written a run yet")
    return rows


def _md_sections(text: str, head: str) -> list[str]:
    parts = re.split(rf"(?m)^(?={re.escape(head)})", text)
    return [p for p in parts if p.startswith(head)]


def report_runs(kb: str, hh: str, gap: Callable[[str, str], None], redact: _Redact) -> list[dict[str, Any]]:
    """Training reports ($KB lora-<date>.md, appended per run) and weekly/dry-run handoff reports."""
    rows: list[dict[str, Any]] = []
    kb_files = sorted(glob.glob(os.path.join(kb, "reports", "lora-*.md")))
    for path in kb_files:
        text = _read_text(path) or ""
        m = re.search(r"lora-(\d{4}-\d{2}-\d{2})", os.path.basename(path))
        day = _parse_time(m.group(1) + "T00:00:00") if m else None
        for sec in _md_sections(text, "# LoRA training report") or [text]:
            c = classify_output(sec)
            rows.append({"source": "training report", "file": os.path.basename(path), "started_at": _fmt_ts(day),
                         "ended_at": None, "duration_s": None, "status": c["status"], "wrapper_rc": None,
                         "oom": c["oom"], "detail": redact(c["detail"] or c["summary"]),
                         "adapter_id": (_ADAPTER_RE.search(sec) or [None])[0], "_ts": day})
    hd = os.path.join(hh, "handoffs", "reports")
    hf = sorted(glob.glob(os.path.join(hd, "*qwen-lora*")))
    for path in hf:
        text = _read_text(path) or ""
        m = _STAMP_RE.search(os.path.basename(path))
        t = _parse_time(m.group(0)) if m else None
        c = classify_output(text)
        ev = {}
        for key, rx in (("benchmark", r"Benchmark: baseline (\S+), candidate (\S+)"),
                        ("heldout", r"Held-out: baseline (\S+), candidate (\S+)")):
            mm = re.search(rx, text)
            if mm:
                ev[key + "_base"], ev[key + "_adapter"] = (_to_float(mm.group(1)), _to_float(mm.group(2)))
        mm = re.search(r"Margin: (\S+) \(required (\S+)\)", text)
        if mm:
            ev["margin"], ev["margin_required"] = _to_float(mm.group(1)), _to_float(mm.group(2).rstrip(")"))
        rows.append({"source": "dry-run report" if "dry-run" in path else "weekly report",
                     "file": os.path.basename(path), "started_at": _fmt_ts(t), "ended_at": None,
                     "duration_s": None, "status": "dry_run" if "dry-run" in path and c["status"] == "unknown"
                     else c["status"], "wrapper_rc": None, "oom": c["oom"],
                     "detail": redact(c["detail"] or c["summary"]), "eval": ev or None,
                     "adapter_id": (_ADAPTER_RE.search(text) or [None])[0], "_ts": t})
    if not kb_files and not hf:
        gap("lora_reports", "no LoRA training reports (reports/lora-*.md) or qwen-lora handoff reports yet")
    return rows


def _to_float(s: str) -> Optional[float]:
    try:
        return float(s.rstrip(",;"))
    except ValueError:
        return None


# --------------------------------------------------------------------------- 5. evals

def evals_view(kb: str, margin: float, gap: Callable[[str, str], None], redact: _Redact) -> list[dict[str, Any]]:
    from factory.tuning import job

    files = sorted(glob.glob(os.path.join(kb, "reports", "lora-evals", "*.json")))
    if not files:
        gap("lora_evals", "no recorded eval (reports/lora-evals/<adapter-id>.json): candidate vs base unknown")
    out = []
    for path in files:
        aid = os.path.basename(path)[:-5]
        data, err = _read_json(path)
        if err or not isinstance(data, dict):
            gap("lora_evals", f"{aid}.json {err or 'not an object'}")
            continue
        scores = {k: _num(data.get(k)) for k in _EVAL_SCORES}
        missing = [k for k, v in scores.items() if v is None]
        if missing:
            gap("lora_evals", f"{aid}: missing {', '.join(missing)} (shown as gaps, not zero)")
        would, why, got = None, None, None
        if scores["benchmark_base"] is None or scores["benchmark_adapter"] is None:
            would, why = False, "no candidate-vs-base benchmark score: the job refuses promotion"
        elif scores["heldout_base"] is None or scores["heldout_adapter"] is None:
            why = "held-out scores missing: promotion outcome unknown"
        else:
            d = job.compute_promotion_decision(
                aid, "", scores["benchmark_base"], scores["benchmark_adapter"], scores["heldout_base"],
                scores["heldout_adapter"], Path(os.devnull), first_promotion=False, margin_required=margin)
            would, why, got = d.promoted, d.reason, round(d.margin, 4)
        if data.get("rolled_back"):
            would, why = False, f"rolled back: {data.get('rollback_reason') or 'regression'} (never re-promoted)"
        out.append({"adapter_id": data.get("adapter_id") or aid, "recorded_at": _fmt_ts(_parse_time(data.get("recorded_at"))),
                    **scores, "margin": _num(data.get("margin")), "margin_computed": got,
                    "margin_required": _num(data.get("margin_required")), "margin_now": margin,
                    "beats_baseline": data.get("beats_baseline"),
                    "benchmark_regression": data.get("benchmark_regression"),
                    "reason": redact(str(data.get("reason") or "")) or None, "missing": missing,
                    "would_promote": would, "would_promote_reason": redact(why) if why else None,
                    "promoted_at": _fmt_ts(_parse_time(data.get("promoted_at"))),
                    "rolled_back": bool(data.get("rolled_back")),
                    "rolled_back_at": _fmt_ts(_parse_time(data.get("rolled_back_at"))),
                    "_ts": _parse_time(data.get("recorded_at")) or 0})
    out.sort(key=lambda r: r["_ts"], reverse=True)
    for r in out:
        r.pop("_ts", None)
    return out


# --------------------------------------------------------------------------- 6. promotion history

def history_view(kb: str, hh: str, gap: Callable[[str, str], None], redact: _Redact) -> dict[str, Any]:
    data, err = _read_json(os.path.join(kb, "reports", "lora-promotion-state.json"))
    promotions: Optional[list[dict[str, Any]]] = None
    rollbacks: Optional[list[dict[str, Any]]] = None
    gate_: Optional[dict[str, Any]] = None
    if err:
        gap("lora_promotion_state", f"lora-promotion-state.json {err}: promotion/rollback history unknown")
    elif not isinstance(data, dict):
        gap("lora_promotion_state", "lora-promotion-state.json is not an object")
    else:
        promotions = [{"adapter_id": p.get("adapter_id"), "date": p.get("date")}
                      for p in data.get("promotions") or [] if isinstance(p, dict)]
        rollbacks = [{"adapter_id": r.get("adapter_id"), "at": _fmt_ts(_parse_time(r.get("at"))),
                      "reason": redact(str(r.get("reason") or "")) or None, "ok": r.get("ok")}
                     for r in data.get("rollbacks") or [] if isinstance(r, dict)]
        g = data.get("l4_gate")
        gate_ = {k: g.get(k) for k in _GATE_FIELDS if k in g} if isinstance(g, dict) else {}
        for k in ("rollback_reason",):
            if gate_.get(k):
                gate_[k] = redact(str(gate_[k]))
    guard = []
    for path in sorted(glob.glob(os.path.join(hh, "handoffs", "reports", "*l4-auto-rollback*"))):
        text = _read_text(path) or ""
        m = _STAMP_RE.search(os.path.basename(path))
        act = re.search(r"L4 auto-rollback guard — (\S+)", text)
        aid = re.search(r"- Adapter: (\S+)", text)
        why = re.search(r"- Reason: (.+)", text)
        guard.append({"file": os.path.basename(path), "at": _fmt_ts(_parse_time(m.group(0)) if m else None),
                      "action": act.group(1) if act else None, "adapter_id": aid.group(1) if aid else None,
                      "reason": redact(why.group(1)) if why else None})
    guard.reverse()
    return {"promotions": promotions, "rollbacks": rollbacks, "l4_gate": gate_, "guard_reports": guard}


# --------------------------------------------------------------------------- entry point

def lora_view(runner: Optional[Runner] = None, probe: Optional[Probe] = default_probe,
              kb: Optional[str] = None, hh: Optional[str] = None,
              probe_url: Optional[str] = None) -> tuple[dict[str, Any], list[dict[str, str]]]:
    """(view, gaps).  Each part fails on its own: one bad file never blanks the section."""
    from factory.tuning import job

    kb = kb or kb_root()
    hh = hh or hermes_home()
    probe_url = probe_url or os.environ.get("FACTORY_METRICS_LORA_PROBE_URL") or PROBE_URL
    gaps: list[dict[str, str]] = []

    def gap(source: str, detail: str) -> None:
        gaps.append({"source": source, "detail": detail})

    redact = _Redact(kb)
    margin = job.promotion_margin()
    raw_margin = os.environ.get("FACTORY_LORA_PROMOTION_MARGIN")
    try:
        from_env = bool(raw_margin) and float(raw_margin) == margin
    except ValueError:
        from_env = False
    view: dict[str, Any] = {
        "min_pairs": _min_pairs(job),
        "promotion_margin": margin,
        "margin_source": "FACTORY_LORA_PROMOTION_MARGIN" if from_env else "PROMOTION_MARGIN",
        "rollback_command": ROLLBACK_COMMAND,
        "rollback_note": "Documentation only: copy and run it in a terminal. The dashboard never runs it.",
        "cron_id": CRON_ID,
    }
    parts: list[tuple[str, Callable[[], Any]]] = [
        ("serving", lambda: serving_view(kb, probe, runner, probe_url, gap, redact)),
        ("pairs", lambda: pairs_view(kb, _min_pairs(job), gap)),
        ("cron", lambda: cron_view(hh, gap)),
        ("runs", lambda: cron_runs(hh, gap, redact)),
        ("reports", lambda: report_runs(kb, hh, gap, redact)),
        ("evals", lambda: evals_view(kb, margin, gap, redact)),
        ("history", lambda: history_view(kb, hh, gap, redact)),
    ]
    for key, fn in parts:
        try:
            view[key] = fn()
        except Exception as e:  # noqa: BLE001 - one bad source must not blank the section
            view[key] = None
            gap(f"lora_{key}", f"{key} failed: {type(e).__name__}: {e}")
    for key in ("runs", "reports"):
        rows = view.get(key) or []
        rows.sort(key=lambda r: r.get("_ts") or 0, reverse=True)
        for r in rows:
            r.pop("_ts", None)
        if view.get(key) is not None:
            view[key] = rows[:MAX_RUNS]
    serving = view.get("serving") or {}
    view["last_run"] = serving.get("last_run")
    view["base_model"] = serving.get("base_model_id")
    view["base_model_source"] = "lora-serving-state.json" if view["base_model"] else None
    if not view["base_model"]:
        try:  # config files only; no network
            view["base_model"] = redact(job.lora_config.resolve_base_model().id)
            view["base_model_source"] = "config (not yet recorded by the loop)"
        except Exception as e:  # noqa: BLE001 - a broken config is a gap, not a crash
            gap("lora_base_model", f"base model unknown: {type(e).__name__}: {e}")
    runs = view.get("runs") or []
    view["last_training_failed"] = next(
        ({"started_at": r["started_at"], "detail": r["detail"], "oom": r["oom"]} for r in runs
         if r["status"] == "training_failed"), None)
    return view, gaps
