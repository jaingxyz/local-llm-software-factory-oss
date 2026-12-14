"""Apply a frontier SPLIT decision at card intake (factory-135-a).

``apply_split(parent, decision, flag)`` takes the breakdown dict returned by
``factory.s0.card_intake_plan.frontier_breakdown`` (factory-134). Only a
non-skipped frontier ``VERDICT: SPLIT`` with a parseable child list is ever
applied; this module never builds a breakdown of its own, so the local model
cannot invent one.

Caps (any failure refuses the whole split, writes one log line, and leaves the
parent and the inbox queue unchanged):

  - one level only: the parent must not itself be a split child, and no child
    may carry its own split (nested id like ``<parent>-a-b``, a nested
    ``VERDICT: SPLIT`` or a deeper ``####`` child heading),
  - 1..``MAX_CHILDREN`` children with safe, new ids (``<parent>-<slug>``),
  - every child's own spec (title, scope, tests) passes ``cardsize.estimate``.

Flag (``card_intake_plan``: off | shadow | on):

  - off: no-op, nothing logged.
  - shadow: run every check and log the same decision line; write no files and
    leave the queue unchanged.
  - on: write the child cards under ``tasks/`` (each copies the parent's
    header constraints and its ``Engine:`` line verbatim), then hand one
    ``Decision(release=children, hold=[parent])`` to the inbox helper
    ``factory.inbox.processor.apply_decision`` (order ``sequential`` for more
    than one child or any dependency, else ``listed``). That is the only queue
    write. If the parent carried a ``.hold`` marker, each child gets a copy of
    it afterwards, so a held parent yields held children.

Every decision appends one JSON line to ``state/intake-plan-apply.jsonl``.
``plan_gate(card_ids, ...)`` (factory-135-b) writes a plan per card with the
local Hermes plan writer, then grills it with Claude (factory-134 helper) and
revises until Claude approves, bounded by the card's round cap. It returns an
approval state per card; shadow mode logs only and never gates. The orchestrator
hook (factory-135-c) is not part of this module.
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

from factory.flags import REPO_ROOT
from factory.s0 import cardsize
from factory.s0.card_intake_plan import ALLOWED, _flag_value
from factory.runner.timeout_split import SubCard, parse_subcards, valid_subcard_id

LOG_NAME = "intake-plan-apply.jsonl"
# Revision prompts include the previous plan and Claude's challenges, which can
# take the local model more than two minutes. 120s timed out mid-revision and
# deferred the queue head. The orchestrator stale-lock window must stay longer
# than DEFAULT_PLAN_ROUND_CAP * (this timeout + the grill timeout CLAUDE_TIMEOUT_S)
# (see scripts/factory-kanban-orchestrator.sh; tests/test_plan_gate.py checks it).
PLAN_WRITER_TIMEOUT_S = 300.0
MAX_CHILDREN = 5
SOURCE = "intake-plan-apply"

_NESTED_VERDICT_RE = re.compile(r"^\s*VERDICT:\s*SPLIT\b", re.M | re.I)
_SPLIT_CHILD_MARK_RE = re.compile(r"^Split from `", re.M)

ApplyFn = Callable[..., Dict[str, Any]]


def _read(path: str) -> Optional[str]:
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return None


def _header_lines(parent_text: str) -> Tuple[List[str], str]:
    """Return (constraint lines, Engine line) from the parent's header, verbatim.

    The header is everything after the ``# `` title and before the first
    ``## `` section. ``Depends:`` is dropped (children get their own).
    """
    keep: List[str] = []
    engine = ""
    for line in (parent_text or "").splitlines():
        if line.startswith("# "):
            continue
        if line.startswith("## "):
            break
        if line.startswith("Engine:"):
            engine = line
            continue
        if line.startswith("Depends:"):
            continue
        keep.append(line)
    while keep and not keep[-1].strip():
        keep.pop()
    while keep and not keep[0].strip():
        keep.pop(0)
    return keep, engine


def child_spec(sub: SubCard) -> str:
    """The child's own spec text (what the size check measures)."""
    scope = "\n".join(f"- {s}" for s in sub.scope) or "- (see the parent's split decision)"
    tests = "\n".join(f"- {t}" for t in sub.tests) or "- Add tests for this card's scope."
    return f"## Scope\n{scope}\n\n## Tests\n{tests}\n"


def render_child(sub: SubCard, parent: str, parent_text: str) -> str:
    header, engine = _header_lines(parent_text)
    depends = ", ".join(sub.depends) if sub.depends else "none"
    lines = [f"# {sub.card_id} — {sub.title}"]
    lines.extend(header)
    if engine:
        lines.append(engine)
    lines.append(f"Depends: {depends}.")
    lines.append("")
    lines.append("## Context")
    lines.append(
        f"Split from `{parent}` at intake by the frontier breakdown (factory-135; "
        f"flag `card_intake_plan`). The parent is held. Do not split this card again."
    )
    lines.append("")
    body = "\n".join(lines) + "\n" + child_spec(sub)
    return body + "\n## Out of scope\nAnything not listed in Scope, including work reserved for sibling cards.\n"


def _nested_reason(parent: str, sub: SubCard, plan: str) -> Optional[str]:
    """A child that is itself a split (one level only)."""
    if re.fullmatch(re.escape(parent) + r"-[a-z0-9]+-[A-Za-z0-9_-]+", sub.card_id):
        return f"{sub.card_id} is a nested split id"
    m = re.search(r"^###\s+" + re.escape(sub.card_id) + r"\s*$(?P<body>.*?)(?=^###\s|\Z)", plan, re.M | re.S)
    body = m.group("body") if m else ""
    if _NESTED_VERDICT_RE.search(body):
        return f"{sub.card_id} carries its own VERDICT: SPLIT"
    if re.search(r"^#{4,}\s+\S", body, re.M):
        return f"{sub.card_id} lists its own children"
    return None


def check_split(parent: str, decision: Dict[str, Any], parent_text: str,
                tasks_dir: str) -> Tuple[List[SubCard], List[str]]:
    """Return (children, refusal reasons). Empty reasons => the split may apply."""
    plan = str(decision.get("split_plan") or "")
    if _SPLIT_CHILD_MARK_RE.search(parent_text or ""):
        return [], [f"{parent} is already a split child (one level only)"]
    children = parse_subcards(plan, parent)
    reasons: List[str] = []
    if not children:
        return [], ["SPLIT decision has no parseable children"]
    if len(children) > MAX_CHILDREN:
        reasons.append(f"{len(children)} children > {MAX_CHILDREN}")
    seen = set()
    for sub in children:
        nested = _nested_reason(parent, sub, plan)
        if nested:
            reasons.append(nested)
            continue
        if not valid_subcard_id(parent, sub.card_id):
            reasons.append(f"{sub.card_id!r} is not a safe child id (must be {parent}-<slug>)")
            continue
        if sub.card_id in seen:
            reasons.append(f"{sub.card_id} is listed twice")
            continue
        seen.add(sub.card_id)
        if os.path.exists(os.path.join(tasks_dir, f"{sub.card_id}.md")):
            reasons.append(f"{sub.card_id} already exists")
        est = cardsize.estimate(f"# {sub.title}\n" + child_spec(sub))
        if est.split:
            reasons.append(f"{sub.card_id} fails the size check ({'; '.join(est.reasons)})")
    return children, reasons


def _log(state_dir: str, line: Dict[str, Any]) -> None:
    try:
        os.makedirs(state_dir, exist_ok=True)
        with open(os.path.join(state_dir, LOG_NAME), "a", encoding="utf-8") as f:
            f.write(json.dumps(line) + "\n")
    except OSError:
        pass


def _default_apply(decision: Any, source: str, tasks_dir: str, inbox_dir: str) -> Dict[str, Any]:
    from factory.inbox.processor import apply_decision
    return apply_decision(decision, source=source, tasks_dir=tasks_dir, inbox_dir=inbox_dir)


def apply_split(
    parent: str,
    decision: Optional[Dict[str, Any]],
    flag: Optional[str] = None,
    *,
    tasks_dir: Optional[str] = None,
    inbox_dir: Optional[str] = None,
    state_dir: Optional[str] = None,
    flags_path: Optional[str] = None,
    apply_fn: Optional[ApplyFn] = None,
) -> Optional[Dict[str, Any]]:
    """Apply (on), log only (shadow) or ignore (off) a frontier SPLIT decision.

    Returns the log line, or None when the flag is off.
    """
    flag = flag if flag in ALLOWED else _flag_value(flags_path)
    if flag == "off":
        return None

    tasks_dir = tasks_dir or os.path.join(REPO_ROOT, "tasks")
    state_dir = state_dir or os.path.join(REPO_ROOT, "state")
    if inbox_dir is None:
        from factory.inbox.processor import default_inbox_dir
        inbox_dir = default_inbox_dir(tasks_dir)

    line: Dict[str, Any] = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "card": parent,
        "flag": flag,
        "action": "",
        "reason": "",
        "children": [],
        "order": "",
    }

    decision = decision or {}
    if decision.get("skipped") or decision.get("verdict") != "SPLIT":
        line["action"] = "no_split"
        line["reason"] = (decision.get("skip_reason") or
                          f"frontier verdict {decision.get('verdict')!r}; nothing to apply")
        _log(state_dir, line)
        return line

    parent_text = _read(os.path.join(tasks_dir, f"{parent}.md"))
    if not parent_text:
        line["action"] = "refused"
        line["reason"] = f"parent card file missing: {parent}.md"
        _log(state_dir, line)
        return line

    children, reasons = check_split(parent, decision, parent_text, tasks_dir)
    line["children"] = [c.card_id for c in children]
    order = "sequential" if len(children) > 1 or any(c.depends for c in children) else "listed"
    line["order"] = order
    if reasons:
        line["action"] = "refused"
        line["reason"] = "; ".join(reasons)
        _log(state_dir, line)
        return line

    if flag == "shadow":
        line["action"] = "shadow"
        line["reason"] = "would hold the parent and queue the children"
        _log(state_dir, line)
        return line

    # on: write child cards, then one inbox decision (the only queue write).
    written: List[str] = []
    try:
        for sub in children:
            with open(os.path.join(tasks_dir, f"{sub.card_id}.md"), "w", encoding="utf-8") as f:
                f.write(render_child(sub, parent, parent_text))
            written.append(sub.card_id)
    except OSError as e:
        for cid in written:
            try:
                os.remove(os.path.join(tasks_dir, f"{cid}.md"))
            except OSError:
                pass
        line["action"] = "refused"
        line["reason"] = f"failed writing child cards: {e}"
        _log(state_dir, line)
        return line

    parent_hold = _read(os.path.join(tasks_dir, f"{parent}.hold"))
    from factory.inbox.schema import Decision
    d = Decision(release=list(written), hold=[parent], order=order, rebase_to="main")
    try:
        out = (apply_fn or _default_apply)(d, source=f"{SOURCE}:{parent}",
                                           tasks_dir=tasks_dir, inbox_dir=inbox_dir)
    except Exception as e:  # noqa: BLE001 - log and leave the parent for a human
        line["action"] = "error"
        line["reason"] = f"inbox apply failed: {type(e).__name__}: {e}"
        _log(state_dir, line)
        return line

    # Children inherit the parent's hold marker verbatim (written after the
    # release so the inbox helper does not move it aside).
    inherited: List[str] = []
    if parent_hold is not None:
        for cid in written:
            path = os.path.join(tasks_dir, f"{cid}.hold")
            if not os.path.exists(path):
                with open(path, "w", encoding="utf-8") as f:
                    f.write(parent_hold)
                inherited.append(cid)

    line["action"] = "applied"
    line["reason"] = f"parent held; {len(written)} children queued ({order})"
    line["queue"] = list((out or {}).get("queue") or [])
    line["inherited_holds"] = inherited
    _log(state_dir, line)
    return line


# --- Hermes plan / Claude grill gate (factory-135-b) --------------------------


def _plan_writer_model(client):
    """For a loopback endpoint, use the model :8000 actually serves (factory/model/served.py).

    The registry default is still ``qwen3.6-35b-4bit``. When the host is serving a different
    local model (e.g. Inkling), a chat that names the default id is HTTP 404, and the intake
    gate would defer the queue head forever with "local plan writer returned nothing".
    Non-loopback endpoints keep ``endpoint.model``. Unreachable servers fall through to the
    configured id (same as today).
    """
    try:
        from factory.model.registry import is_loopback_url
        from factory.model import served
        base = getattr(getattr(client, "endpoint", None), "base_url", None)
        if not is_loopback_url(base):
            return None
        sm = served.resolve_served_model(base)
        if sm and sm.model_id and sm.source in ("server", "env"):
            return sm.model_id
    except Exception:
        return None
    return None


def _default_plan_fn(flags_path=None):
    """Local Hermes plan writer using the registry-resolved endpoint and the served model id."""
    from factory.model.registry import get_client

    last_error = {"error": ""}

    def _fn(prompt):
        last_error["error"] = ""
        try:
            client = get_client(timeout=PLAN_WRITER_TIMEOUT_S)
            resp = client.chat(
                messages=[{"role": "user", "content": prompt}],
                model=_plan_writer_model(client),
            )
            try:
                return (resp["choices"][0]["message"]["content"] or "").strip() or None
            except Exception as e:
                last_error["error"] = f"{type(e).__name__}: unexpected chat payload"
                return None
        except Exception as e:
            # Type + short message only; never log headers, bodies, or env values.
            last_error["error"] = f"{type(e).__name__}: {str(e).splitlines()[0][:200]}"
            return None

    _fn.last_error = last_error
    return _fn



_PLAN_WRITE_PROMPT = """\
You are a planning assistant for a local software factory.
Read the card text, gathered lessons and size estimate below, then write a concrete plan.

Rules:
- Be specific and bounded; do not invent scope beyond the card.
- The card's "Design decisions" section is locked; follow it and do not contradict or re-decide it.
- If this is a revision, address every challenge from the previous grill round.
- Settle every open question you can from the card text, the repo, the design docs, the lessons and
  the knowledge base, and state the answer in the plan. Any "## ... locked" section is answered;
  treat it as decided.

Card text:
---
"""


_PLAN_SKIP_RE = re.compile(r"^[ \t]*Plan gate:[ \t]*skip\b[^\n]*$", re.M | re.I)


def plan_gate_skip_line(card_text: str) -> Optional[str]:
    """Return the task file's ``Plan gate: skip (...)`` header line, else None.

    Deterministic escape hatch: only a header line (before the first ``## `` heading)
    counts, so prose or a quoted example further down never switches the gate off.
    """
    text = card_text or ""
    m = re.search(r"^##\s", text, re.M)
    header = text[:m.start()] if m else text
    hit = _PLAN_SKIP_RE.search(header)
    return hit.group(0).strip() if hit else None


# Plan-gate round cap: separate from the build "Round cap: N" line, which does not limit
# plan rounds. A card may set its own with a "Plan round cap: N" header line.
DEFAULT_PLAN_ROUND_CAP = 6
_PLAN_CAP_RE = re.compile(r"\bPlan round cap:[ \t]*(\d+)")


def _plan_round_cap_from_text(card_text: str, default: int = DEFAULT_PLAN_ROUND_CAP) -> int:
    """Return the header's ``Plan round cap: N`` (before the first ``## `` heading), else default."""
    text = card_text or ""
    m = re.search(r"^##\s", text, re.M)
    header = text[:m.start()] if m else text
    hit = _PLAN_CAP_RE.search(header)
    return int(hit.group(1)) if hit and int(hit.group(1)) >= 1 else default


def _plan_write_prompt(card_text: str, lessons: List[Dict[str, Any]], estimate: Dict[str, Any],
                       plan: str, challenges: str) -> str:
    out = (_PLAN_WRITE_PROMPT + card_text
           + "\n---\nLessons used today:\n"
           + "\n".join(f"- {l.get('text','')}" for l in lessons)
           + "\n---\nSize estimate:\n" + json.dumps(estimate) + "\n")
    if plan:
        out += "\n---\nPrevious plan:\n" + plan + "\n"
    if challenges:
        out += "\n---\nChallenges from the previous grill round:\n" + challenges + "\n"
    return out


def plan_gate(
    card_ids: List[str],
    *,
    tasks_dir: Optional[str] = None,
    state_dir: Optional[str] = None,
    flags_path: Optional[str] = None,
    flag: Optional[str] = None,
    round_cap: Optional[int] = None,
    plan_fn: Optional[Callable[[str], Optional[str]]] = None,
    grill_fn: Optional[Callable[[str], Optional[str]]] = None,
) -> Optional[List[Dict[str, Any]]]:
    """Write a plan per card (Hermes) and grill it (Claude), bounded by the plan round cap.

    The cap is ``round_cap`` when given, else the card's ``Plan round cap: N`` header line,
    else DEFAULT_PLAN_ROUND_CAP; the build ``Round cap: N`` line does not limit plan rounds.

    Returns a list of approval-state dicts, one per card, or None when the flag is off.
    This gate never executes anything and never writes the queue; it only returns the
    approval state and logs one JSON line per card to ``state/intake-plan-apply.jsonl``.
    """
    from factory.s0.card_intake_plan import (
        frontier_grill, _gate_reason, _lessons_used_today, _kb_recall,
        _engine_scope_learnings, split_needs_locks_items,
    )
    from factory.s0.intake_locks import dedupe, drop_answered

    flag = flag if flag in ALLOWED else _flag_value(flags_path)
    if flag == "off":
        return None

    tasks_dir = tasks_dir or os.path.join(REPO_ROOT, "tasks")
    state_dir = state_dir or os.path.join(REPO_ROOT, "state")
    if plan_fn is None:
        plan_fn = _default_plan_fn(flags_path)

    gate_reason = _gate_reason(flags_path, state_dir)
    lessons = _lessons_used_today(state_dir, flags_path)
    out: List[Dict[str, Any]] = []
    for card_id in card_ids:
        raw_text = _read(os.path.join(tasks_dir, f"{card_id}.md"))
        card_text = raw_text or ""
        estimate = cardsize.estimate(card_text).as_dict()
        cap = round_cap if round_cap is not None else _plan_round_cap_from_text(card_text)

        state: Dict[str, Any] = {
            "card": card_id,
            "flag": flag,
            "action": "",
            "rounds": 0,
            "plan": "",
            "challenges": "",
            "reason": "",
            "approved": False,
            "gate": flag == "on",
            "execution_allowed": None,
        }
        # Shadow mode never gates: report non-gating state regardless of outcome.
        if flag == "shadow":
            state["gate"] = False
            state["execution_allowed"] = None

        plan = ""
        challenges = ""
        approved = False
        skip_line = plan_gate_skip_line(raw_text) if raw_text else None
        locks: List[str] = []
        lock_items: List[Dict[str, str]] = []
        if raw_text is None:
            state["action"] = "skipped"
            state["reason"] = "card text missing"
        elif skip_line:
            approved = True
            state["reason"] = f"plan gate skipped by task file: {skip_line}"[:300]
        elif gate_reason:
            state["action"] = "skipped"
            state["reason"] = gate_reason
        else:
            kb_entries = _kb_recall(card_id, card_text, flags_path)
            scope_learnings = _engine_scope_learnings(REPO_ROOT)
            per_card_lessons = list(lessons) + [{"id": f"kb-{i}", "text": e.get("filename",""), "theme": "kb"} for i, e in enumerate(kb_entries)] + [{"id": f"scope-{i}", "text": t, "theme": "engine-scope"} for i, t in enumerate(scope_learnings)]
            for r in range(1, cap + 1):
                state["rounds"] = r
                prompt = _plan_write_prompt(card_text, per_card_lessons, estimate, plan, challenges)
                plan = (plan_fn(prompt) or "").strip()
                if not plan:
                    state["action"] = "skipped"
                    detail = ""
                    err = getattr(plan_fn, "last_error", None) or {}
                    msg = (err.get("error") or "").strip()
                    if msg:
                        detail = f" ({msg})"
                    state["reason"] = "local plan writer returned nothing" + detail
                    break
                grill = frontier_grill(card_text, per_card_lessons, estimate, plan,
                                      call_fn=grill_fn, gate_reason=None)
                if grill.get("skipped"):
                    state["action"] = "skipped"
                    state["reason"] = grill.get("skip_reason") or "claude grill skipped"
                    break
                verdict = grill.get("verdict")
                challenges = grill.get("challenges") or ""
                if verdict == "APPROVE":
                    approved = True
                    break
                if verdict in ("CHANGES REQUESTED", "NEEDS-LOCKS"):
                    rest, found = split_needs_locks_items(challenges)
                    # One complete, deduped list; questions already answered under a locked
                    # section of the card are never asked again.
                    lock_items = drop_answered(dedupe(lock_items + found), card_text)
                    locks = [i["question"] for i in lock_items]
                    if verdict == "NEEDS-LOCKS":
                        if not lock_items and found:
                            # Everything it asked is already answered: nothing left to lock.
                            approved = True
                            challenges = rest
                            break
                        if not lock_items and rest:
                            lock_items = [{"question": " ".join(rest.split())[:600],
                                           "default": "", "reason": ""}]
                            locks = [lock_items[0]["question"]]
                        challenges = rest
                        break
                    # Open decisions are for the task file, not the plan writer.
                    challenges = rest
                    if locks and not rest:
                        break  # nothing left for the plan to fix: stop spending rounds
                if verdict not in ("CHANGES REQUESTED", "NEEDS-LOCKS"):
                    state["action"] = "skipped"
                    state["reason"] = "claude grill returned no parseable verdict"
                    break
                # CHANGES REQUESTED: revise and re-grill on the next round.
            if not approved and not state["action"]:
                if locks:
                    # One outcome listing every open decision, instead of burning rounds on them.
                    state["action"] = "needs-locks"
                    state["reason"] = f"needs-locks: {len(locks)} open question(s)"
                else:
                    state["action"] = "held"
                    state["reason"] = f"round cap ({cap}) reached; not approved"
        if locks:
            state["locks"] = list(locks)
            state["lock_items"] = [dict(i) for i in lock_items]
        if approved:
            state["action"] = "approved"
            state["approved"] = True
            if not skip_line:
                state["reason"] = ""
        if flag == "on":
            state["execution_allowed"] = bool(state["approved"])
        state["plan"] = plan
        state["challenges"] = challenges
        _log(state_dir, {
            "ts": datetime.now(timezone.utc).isoformat(),
            "card": card_id,
            "flag": flag,
            "action": ("plan_skipped_by_task" if skip_line and approved else f"plan_{state['action']}"),
            "reason": state["reason"],
            "rounds": state["rounds"],
            "approved": approved,
            "challenges": challenges,
            **({"locks": list(locks)} if locks else {}),
        })
        out.append(state)
    return out
