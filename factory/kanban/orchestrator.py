"""Factory kanban orchestrator.

Orchestrates factory cards based on Hermes kanban board state and local jobs/logs.
Runs periodically on a schedule (e.g. Hermes cron 5m).
"""
from __future__ import annotations

import glob
import json
import os
import re
import subprocess
import sys
import time
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from factory.flags import REPO_ROOT, get_flag, get_controller_mode
from factory.kanban.board import KanbanBoard
from factory.kanban.cards import (
    CardMetadata,
    clear_stale_failed_marker,
    derive_card_state,
    get_merged_cards_from_git,
    is_dep_merged,
    load_card_metadata,
    map_card_state_to_column,
    merged_marker_cards,
)
from factory.kanban.engine_choice import choose_engine, is_strands_broken
from factory.kanban import parallel_slots, rust_slot, start_pick
from factory.kanban import overlap
from factory.kanban import board_order, claim_lane
from factory.kanban import target_merge
from factory.kanban import held_dep_eligibility
from factory.queue import dep_audit
from factory.runner import coder_fallback, escalation_route, wrappers
from factory import inbox as inbox_hook
from factory.learn.decisions import is_on_learning_log
from factory.kanban import shadow_hook
from factory.kanban import cards as cards_mod
from factory.publish import github as gh_status, markers as publish_markers
from factory.runner import auto_recovery
from factory.s0 import card_sizing_review
from factory.s0 import intake_plan_apply as intake_plan_apply_mod
from factory.s0 import intake_locks

FLAG_NAME = "kanban_orchestrator"


def is_kanban_orchestrator_enabled(flags_path: Optional[str] = None) -> bool:
    """Return True only when kanban_orchestrator flag is explicitly 'on'."""
    return get_flag(FLAG_NAME, "off", flags_path, ("off", "on")) == "on"


def log_kanban_decision(
    card: str,
    round_num: int,
    engine: str,
    from_col: str,
    to_col: str,
    reason: str,
    action: str = "decision",
    flags_path: Optional[str] = None,
    state_dir: Optional[str] = None,
) -> None:
    """Append a decision record to the L0 decision log."""
    if not is_on_learning_log(flags_path):
        return

    row = {
        "row_type": f"kanban_{action}",
        "action": action,
        "card": card,
        "round": round_num,
        "engine": engine,
        "from": from_col,
        "to": to_col,
        "from_to": f"{from_col}->{to_col}",
        "reason": reason,
        "ts": time.time(),
    }
    # Same append-only JSONL file DecisionStore reads (state_dir/decisions.jsonl).
    log_dir = state_dir or os.path.join(REPO_ROOT, "state", "learn")
    try:
        os.makedirs(log_dir, exist_ok=True)
        with open(os.path.join(log_dir, "decisions.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")
    except Exception:
        pass


from factory.kanban.card_text import (
    card_body, display_title, heading_and_summary, index_by_card_id,
    plain_status, pr_url, repo_url_from_task,
)

# factory-96: the live probes live in factory/kanban/probes.py (stdlib only) so the
# LaunchAgent wrapper need not import this module; re-exported under the old names.
from factory.kanban.probes import (  # noqa: E402,F401
    _CRON_FJ_RE,
    _CRON_HEADER_RE,
    _CRON_IDLE_STATES,
    _CRON_NAME_RE,
    get_active_cron_names,
    is_local_agent_running,
)


def send_report(
    card: str,
    event: str,
    summary: str,
    runner: Optional[Callable[[List[str]], Any]] = None,
) -> None:
    """Send Grok Bot webhook report via factory-report.sh."""
    report_bin = os.path.expanduser("~/.hermes/bin/factory-report.sh")
    if not os.path.exists(report_bin):
        report_bin = "factory-report.sh"
    cmd = [report_bin, card, event, summary]
    try:
        if runner is not None:
            runner(cmd)
        else:
            subprocess.run(cmd, capture_output=True, text=True, check=False)
    except Exception:
        pass


def merge_card_pr(
    card: str,
    runner: Optional[Callable[[List[str]], Any]] = None,
) -> bool:
    """True when factory-merge-pr.sh exited 0 (see merge_card_pr_rc)."""
    return merge_card_pr_rc(card, runner=runner) == 0


def merge_card_pr_rc(
    card: str,
    runner: Optional[Callable[[List[str]], Any]] = None,
) -> int:
    """Run factory-merge-pr.sh for card; return its exit code.

    factory-94: exit 75 (gh_status.EXIT_GITHUB_UNAVAILABLE) means GitHub was unavailable, not a
    refusal: the card is pending-publish and the publish retrier takes it over.

    factory-71 hard merge gate: the orchestrator does not decide mergeability itself. factory-merge-pr.sh
    refuses (non-zero exit) unless the card's latest round has a Claude APPROVE review (Claude review_route,
    or the round's .review.md.claude artifact) and green tests, and it runs pytest on base + PR head before
    ``gh pr merge``. agy reviews are advisory only. Never call ``gh pr merge`` directly from here.
    See docs/runner-wrappers.md "Merge gate".
    """
    merge_bin = os.path.expanduser("~/.hermes/bin/factory-merge-pr.sh")
    if not os.path.exists(merge_bin):
        merge_bin = "factory-merge-pr.sh"
    cmd = [merge_bin, card]
    try:
        if runner is not None:
            res = runner(cmd)
            return int(getattr(res, "returncode", 1))
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        return proc.returncode
    except Exception:
        return 1


def is_card_merge_blocked(card: str, tasks_dir: str) -> bool:
    """Check if card is blocked due to a merge failure."""
    failed_path = os.path.join(tasks_dir, f"{card}.failed")
    if not os.path.exists(failed_path):
        return False
    try:
        with open(failed_path, encoding="utf-8", errors="ignore") as f:
            content = f.read()
        return "merge failed" in content
    except Exception:
        return True


def start_round(
    card: str,
    engine: str,
    round_num: int,
    scripts_dir: str,
    jobs_dir: str,
    runner: Optional[Callable[[List[str]], Any]] = None,
    tasks_dir: Optional[str] = None,
) -> bool:
    """Write fj-<card>-<engine>-r<N>.sh wrapper and create 1m hermes cron."""
    existing_wrappers = glob.glob(os.path.join(scripts_dir, f"fj-{card}-*-r{round_num}.sh"))
    if existing_wrappers:
        return False

    state_file = os.path.join(jobs_dir, f"{card}.started")
    if os.path.exists(state_file):
        return False

    # factory-63: detached wrapper (docs/runner-wrappers.md); the cron script exits in ~1s.
    wrapper_path = wrappers.write_wrapper(scripts_dir, card, engine, round_num)
    wrapper_name = os.path.basename(wrapper_path)

    cmd = [
        "hermes", "cron", "create", "1m",
        "--name", f"fj-{card}-r{round_num}",
        "--no-agent",
        "--script", wrapper_name,
        "--repeat", "1",
        "--deliver", "local",
    ]
    if runner is not None:
        res = runner(cmd)
        rc = getattr(res, "returncode", 0)
    else:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        rc = proc.returncode

    if rc != 0:
        try:
            os.remove(wrapper_path)
        except Exception:
            pass
        return False

    if tasks_dir:
        failed_file = os.path.join(tasks_dir, f"{card}.failed")
        if os.path.exists(failed_file):
            try:
                os.remove(failed_file)
            except Exception:
                pass

    try:
        os.makedirs(jobs_dir, exist_ok=True)
        with open(state_file, "w", encoding="utf-8") as f:
            f.write(f"started card={card} engine={engine} round={round_num} ts={time.time()}\n")
    except Exception:
        pass
    return True


def launch_job(
    card: str,
    engine: str,
    round_num: int,
    task_id: str,
    scripts_dir: str,
    run_round_sh: Optional[str] = None,
) -> Optional[int]:
    """factory-61 pull lane: start factory-job.sh directly for a card the tick just claimed.

    Detached (own session) so the tick returns at once; FACTORY_KANBAN_TASK_ID lets the job
    adopt the tick's claim (any other launcher of the same card is refused as a double
    start).  factory-63: started through factory-run-round.sh when installed (sources
    ~/.hermes/config/factory-stall.env, then execs factory-job.sh, so the PID is the job's).
    Returns the job PID (registered as the run's worker_pid) or None.
    """
    script = os.path.join(scripts_dir, "factory-job.sh")
    if not os.path.exists(script):
        return None
    env = dict(os.environ, FACTORY_KANBAN_TASK_ID=task_id, FACTORY_JOB_SH=script)
    run_round = run_round_sh or os.path.expanduser("~/.hermes/bin/factory-run-round.sh")
    entry = run_round if os.path.exists(run_round) else script
    try:
        proc = subprocess.Popen(
            ["/bin/bash", entry, card, engine, str(round_num)],
            env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True,
        )
        return proc.pid
    except Exception:
        return None


def _run_card_sizing_review(
    card: str,
    tasks_dir: str,
    flags_path: Optional[str] = None,
    claude_fn: Optional[Callable[[str], Optional[str]]] = None,
    state_dir: Optional[str] = None,
) -> bool:
    """Run the card sizing review gate for *card*.

    Returns False only when the card was actually held (SPLIT and the hold
    marker was written).  Otherwise True: flag off, Claude OK, review
    unavailable, or the hold write failed (fail-open, logged).
    """
    try:
        result = card_sizing_review.review_card(
            card, tasks_dir, flags_path, claude_fn=claude_fn,
        )
    except Exception as e:
        # A bad card must not crash tick() — pass it through.
        result = {"status": "error", "reason": f"review crashed: {e}"}
    status = result.get("status")
    if status == "skipped":
        return True
    held = status == "split" and bool(result.get("held"))
    reason = result.get("reason", "")
    if status == "split" and not held:
        reason += "; proposal/hold write failed, passing through"
    elif not held and not result.get("reviewed", False):
        reason += "; passing through unreviewed"
    log_kanban_decision(
        card=card, round_num=1, engine="", from_col="queued",
        to_col="held" if held else "queued", reason=f"card sizing review: {reason}",
        action="sizing_review", flags_path=flags_path, state_dir=state_dir,
    )
    if not held and not result.get("reviewed", False):
        print(f"card_sizing_review: {card}: {reason}", file=sys.stderr)
    return not held


def _hold_budget_blocked(
    card: str,
    engine: str,
    reason: str,
    tasks_dir: str,
    flags_path: Optional[str] = None,
    state_dir: Optional[str] = None,
    runner: Optional[Callable[[List[str]], Any]] = None,
) -> None:
    """Hold a card the budget gate refused, so it stops being picked.

    Rust would otherwise re-pick it every tick and stall the cards behind it.
    The hold is never auto-released.  If the write fails the card stays
    unheld: it still cannot start, but it keeps its place at the queue head.
    """
    hold_path = os.path.join(tasks_dir, f"{card}.hold")
    try:
        with open(hold_path, "x", encoding="utf-8") as f:
            f.write(f"budget gate: {reason}\n")
    except OSError as e:
        print(f"rust budget gate: {card}: hold write failed: {e}", file=sys.stderr)
        return
    log_kanban_decision(
        card=card, round_num=1, engine=engine, from_col="queued", to_col="held",
        reason=reason, action="budget_gate", flags_path=flags_path, state_dir=state_dir,
    )
    send_report(card, "needs-action", f"held: {reason}", runner=runner)


def _rust_gate_status(rust_status: str) -> str:
    """Map a refused Rust status to the status a deferred tick reports."""
    return rust_status if rust_status in ("running", "idle", "budget") else "error"


# factory-61: "board-held" = a round deferred by a human hold on the board; the card is not finished.
ACTIVE_CARD_STATES = ("building", "running", "in-review", "approved", "changes-requested", "board-held")


def _intake_flag_value(flags_path: Optional[str]) -> str:
    """Read the card_intake_plan flag for the hook.

    Missing key or bad value reads as off for the orchestrator hook: this hook is
    opt-in, so an unmarked flags file keeps the pre-135-c behaviour unchanged.
    (The flag itself defaults to on for factory-133/135-b modules, which read it
    through card_intake_plan._flag_value.)
    """
    return get_flag("card_intake_plan", default="off", path=flags_path,
                    allowed=("off", "shadow", "on"))


def _run_intake_hook(
    card: str,
    tasks_dir: str,
    state_dir: Optional[str],
    flags_path: Optional[str],
    grill_fn: Optional[Callable[[str], Optional[str]]] = None,
) -> Optional[Dict[str, Any]]:
    """factory-135-c: run the intake plan/grill gate for a newly released card.

    Returns the approval-state dict for the card, or None when the flag is off.
    """
    try:
        out = intake_plan_apply_mod.plan_gate(
            [card], tasks_dir=tasks_dir, state_dir=state_dir, flags_path=flags_path,
            grill_fn=grill_fn,
        )
    except Exception as e:
        print(f"intake plan gate: plan_gate raised: {e}", file=sys.stderr)
        return {"card": card, "action": "skipped", "reason": f"plan_gate error: {e}",
                "execution_allowed": None, "approved": False, "gate": False}
    return out[0] if out else None


def tick(
    tasks_dir: Optional[str] = None,
    jobs_dir: Optional[str] = None,
    scripts_dir: Optional[str] = None,
    flags_path: Optional[str] = None,
    state_dir: Optional[str] = None,
    repos_yaml_path: Optional[str] = None,
    board: Optional[KanbanBoard] = None,
    runner: Optional[Callable[[List[str]], Any]] = None,
    merge_runner: Optional[Callable[[List[str]], Any]] = None,
    report_runner: Optional[Callable[[List[str]], Any]] = None,
    cron_runner: Optional[Callable[[List[str]], Any]] = None,
    agent_check_runner: Optional[Callable[[List[str]], Any]] = None,
    merged_cards_override: Optional[Set[str]] = None,
    changes_requested_timeout_s: float = 300.0,
    inbox_dir: Optional[str] = None,
    agy_probe_fn: Optional[Callable[[], Any]] = None,
    claude_fn: Optional[Callable[[str], Optional[str]]] = None,
    memgate_fn: Optional[Callable[[str], Any]] = None,
    launch_fn: Optional[Callable[[str, str, int, str], Optional[int]]] = None,
    dep_judge_fn: Optional[Callable[[str], Optional[str]]] = None,
) -> Dict[str, Any]:
    """Execute one orchestrator tick pass.

    With ``kanban_claim_lane: on`` (factory-61) this is the thin pre-claim tick:
    board Ready order, eligibility and gates, ``hermes kanban claim`` with a long
    TTL, worker_pid, then factory-job.sh; board writes never clobber a claim or a
    human hold (factory/kanban/claim_lane.py).  Off: legacy mirror behaviour.

    Returns a summary dictionary of decisions and actions taken.
    """
    # Pre-declare for shadow hook early-return paths (findings 42b#1); it is
    # still empty on the fallback/auto-recovery returns, which precede selection.
    eligible_cards: List[str] = []

    if not is_kanban_orchestrator_enabled(flags_path):
        shadow_hook.write_shadow_record(
            status="disabled", reason="kanban_orchestrator flag off",
            next_card=None, active_crons=None, merged_cards=set(),
            card_ids=[], card_states={}, eligible_cards=[],
            flags_path=flags_path,
        )
        return {"status": "disabled", "action": "none"}

    tasks_dir = tasks_dir or os.path.join(os.path.expanduser("~/.hermes"), "handoffs", "tasks")
    jobs_dir = jobs_dir or os.path.join(os.path.expanduser("~/.hermes"), "handoffs", "jobs")
    scripts_dir = scripts_dir or os.path.join(os.path.expanduser("~/.hermes"), "scripts")
    state_dir = state_dir or os.path.join(REPO_ROOT, "state", "learn")

    board = board or KanbanBoard(runner=runner)
    lane_on = claim_lane.is_claim_lane_enabled(flags_path)
    lane_state = claim_lane.LaneState(jobs_dir) if lane_on else None
    if lane_on:
        board.ensure_board_exists(name=claim_lane.BOARD_NAME, description=claim_lane.BOARD_DESCRIPTION)
    else:
        board.ensure_board_exists()

    def _move(card: str, tid: str, target: str, desc: str, rn: int = 0, eng: str = "") -> Optional[str]:
        """Board write: legacy move_task, or the lane-safe move (never running, never a human hold)."""
        if lane_state is None:
            board.move_task(tid, target, desc)
            return target
        return claim_lane.lane_move(board, lane_state, card, tid, target, desc, round_num=rn, engine=eng,
                                     runner=runner)

    # Card 29: apply Grok Bot decision files (data only) before deriving card state
    inbox_dir = inbox_dir or inbox_hook.default_inbox_dir(tasks_dir)
    try:
        inbox_hook.process_inbox(inbox_dir, tasks_dir, board=board, report_runner=report_runner or runner)
    except Exception:
        pass

    # factory-230: every factory board steers the one global line (holds, releases, priority,
    # hand-made cards).  Board down => queue.json order, no board writes, logged hourly.
    board_up = True
    board_sync: Dict[str, Any] = {"board_up": True, "boards": None, "priorities": {}}
    board_factory = board_order.make_board_factory(board, runner=runner)
    if lane_on:
        try:
            board_sync = board_order.sync_tick(
                tasks_dir, jobs_dir, inbox_dir, board_factory, runner=runner,
                report=lambda msg: inbox_hook.send_ack(msg, runner=report_runner or runner))
            board_up = bool(board_sync.get("board_up"))
        except Exception as e:  # the board must never stop the queue
            print(f"board order sync: {type(e).__name__}: {e}", file=sys.stderr)

    # Discover active crons with fail-closed semantics
    active_crons = get_active_cron_names(runner=cron_runner or runner)
    if active_crons is None:
        shadow_hook.write_shadow_record(
            status="error", reason="cron list failed (fail closed)",
            next_card=None, active_crons=None, merged_cards=set(),
            card_ids=[], card_states={}, eligible_cards=[],
            flags_path=flags_path,
        )
        return {"status": "error", "action": "deferred", "reason": "cron list failed (fail closed)"}

    # Discover merged cards from git log (card/ and named direct/ merges), plus the
    # jobs/<card>.merged and tasks/<card>.done markers (factory-96).
    if merged_cards_override is not None:
        merged_cards = set(merged_cards_override) | merged_marker_cards(jobs_dir, tasks_dir)
    else:
        merged_cards = get_merged_cards_from_git(REPO_ROOT, runner=runner, jobs_dir=jobs_dir, tasks_dir=tasks_dir)

    # factory-191: a card whose Repo: line names another target merges in that repo, so the factory
    # git log never shows it.  Check the target for each such merge-pending card; when merged, write
    # .merged/.done, rename the marker aside and count the card merged this tick.  Factory-repo cards
    # are untouched (the git-log path above).  Fail closed: errors leave the marker in place.
    def _log_pending(card: str, action: str, reason: str) -> None:
        log_kanban_decision(card=card, round_num=0, engine="", from_col="review",
                            to_col="done" if action == "merge-pending-cleared" else "review",
                            reason=reason, action=action, flags_path=flags_path, state_dir=state_dir)

    try:
        merged_cards |= target_merge.clear_target_merge_pending(jobs_dir, tasks_dir, runner=runner,
                                                                log=_log_pending)
    except Exception as e:  # never break the tick
        print(f"target merge-pending: {type(e).__name__}: {e}", file=sys.stderr)

    existing_tasks = board.get_tasks_by_title()
    for cid, task in index_by_card_id(existing_tasks.values()).items():
        existing_tasks.setdefault(cid, task)
    if lane_on:
        # factory-61: cards still on the old mirror assignee move to the pull-lane assignee.
        claim_lane.adopt_legacy_assignees(board, existing_tasks, existing_tasks.keys())
    # Snapshot initial task statuses to detect genuine first-time transitions vs repeats
    initial_task_status: Dict[str, Optional[str]] = {
        title: task.get("status") for title, task in existing_tasks.items()
    }

    # List all card specs
    card_files = sorted(glob.glob(os.path.join(tasks_dir, "factory-*.md")))
    cards = [
        os.path.basename(p)[:-3]
        for p in card_files
        if not p.endswith((".claude-review.md", ".locks-needed.md"))
    ]

    card_states: Dict[str, Tuple[str, str, int, str]] = {}
    metadata_map: Dict[str, Optional[CardMetadata]] = {}

    for c in cards:
        meta = load_card_metadata(c, tasks_dir)
        metadata_map[c] = meta
        # Newest evidence wins: a merge or a round status newer than tasks/<c>.failed
        # supersedes the marker, so drop it before deriving state.
        if clear_stale_failed_marker(c, tasks_dir, jobs_dir, merged_cards):
            log_kanban_decision(
                card=c,
                round_num=0,
                engine="",
                from_col=(existing_tasks.get(c) or {}).get("status") or "unknown",
                to_col="",
                reason="cleared stale .failed marker (newer round or merge evidence)",
                action="clear-failed",
                flags_path=flags_path,
                state_dir=state_dir,
            )
        state_key, desc, rn, eng = derive_card_state(c, tasks_dir, jobs_dir, merged_cards,
                                                      scripts_dir=scripts_dir, active_crons=active_crons)
        card_states[c] = (state_key, desc, rn, eng)

        col = map_card_state_to_column(state_key)
        task_data = existing_tasks.get(c)
        tid = task_data.get("id") if task_data else None

        if not tid:
            md = ""
            try:
                with open(os.path.join(tasks_dir, f"{c}.md"), errors="ignore") as fh:
                    md = fh.read()
            except OSError:
                pass
            _, summary = heading_and_summary(md)
            title = display_title(c, md)
            body = card_body(
                c,
                status_line=plain_status(state_key, desc),
                summary=summary,
                pr=pr_url(repo_url_from_task(md), desc=desc),
            )
            tid = board.create_task(
                title=title,
                body=body,
                assignee=claim_lane.ASSIGNEE if lane_on else "factory-mirror",
                initial_status="blocked",
                card_id=c,
            )
            if tid:
                existing_tasks[c] = {"id": tid, "status": "blocked", "title": title, "body": body}
                if lane_state is not None:
                    # created blocked by the factory: a factory hold, released below if queued
                    lane_state.update(c, tid=tid, factory_hold="factory: new card")

        current_col = task_data.get("status") if task_data else "blocked"
        # Preserve parked Todo status: do not promote queued cards from todo to ready
        if current_col == "todo" and state_key == "queued":
            col = "todo"
        # Preserve blocked column if already blocked (failed marker or failed merge)
        # (stale markers were cleared above, so only a current .failed holds it)
        if current_col == "blocked" and os.path.exists(os.path.join(tasks_dir, f"{c}.failed")):
            col = "blocked"

        if lane_on and state_key in ("building", "running", "in-review", "board-held"):
            # A live round owns its claim (factory-job.sh begin/heartbeat/end); a board-held
            # round waits for a human.  The tick never moves either.
            continue
        if tid and current_col != col:
            if _move(c, tid, col, desc, rn, eng) is None:
                continue
            if c in existing_tasks:
                existing_tasks[c]["status"] = col
            log_kanban_decision(
                card=c,
                round_num=rn,
                engine=eng,
                from_col=current_col or "unknown",
                to_col=col,
                reason=desc,
                action="move",
                flags_path=flags_path,
                state_dir=state_dir,
            )

    # Handle transitions / failures / approvals
    for c in cards:
        state_key, desc, rn, eng = card_states[c]
        current_col = (existing_tasks.get(c) or {}).get("status") or map_card_state_to_column(state_key)
        init_st = initial_task_status.get(c)
        failed_marker_exists = os.path.exists(os.path.join(tasks_dir, f"{c}.failed"))
        already_blocked = (init_st == "blocked") and failed_marker_exists

        # 1. Approved -> Merge PR
        if state_key == "approved":
            if already_blocked or is_card_merge_blocked(c, tasks_dir):
                continue
            pending_marker = os.path.join(jobs_dir, f"{c}.merge-pending")
            if os.path.exists(pending_marker):
                # Merge script already exited 0; wait for the merge to show in git log
                continue
            # factory-94 (docs/github-outage.md): GitHub unavailable is never a card failure. A
            # pending-publish card belongs to the publish retrier; while an outage is recorded we do
            # not call the merge script at all, we hand the card to the retrier.  Other cards go on.
            if publish_markers.exists(jobs_dir, c):
                continue
            if gh_status.is_down(jobs_dir):
                gst = gh_status.read_status(jobs_dir)
                publish_markers.write(jobs_dir, c, "merge", gst.get("kind"), gst.get("reason", ""),
                                      round_num=rn, source="orchestrator")
                log_kanban_decision(
                    card=c, round_num=rn, engine=eng, from_col=current_col, to_col=current_col,
                    reason="github unavailable; approved work pending publish (retrier merges it)",
                    action="pending-publish", flags_path=flags_path, state_dir=state_dir,
                )
                continue

            merge_rc = merge_card_pr_rc(c, runner=merge_runner or runner)
            if merge_rc == gh_status.EXIT_GITHUB_UNAVAILABLE:
                if not publish_markers.exists(jobs_dir, c):
                    publish_markers.write(jobs_dir, c, "merge", None,
                                          "factory-merge-pr.sh exit 75 (github unavailable)",
                                          round_num=rn, source="orchestrator")
                log_kanban_decision(
                    card=c, round_num=rn, engine=eng, from_col=current_col, to_col=current_col,
                    reason="merge script: github unavailable; approved work pending publish",
                    action="pending-publish", flags_path=flags_path, state_dir=state_dir,
                )
                continue
            merge_ok = merge_rc == 0
            # Done only once the merge is visible in `git log --merges main`
            merge_visible = merge_ok and is_dep_merged(c, get_merged_cards_from_git(REPO_ROOT, runner=runner))
            if merge_ok and not merge_visible:
                try:
                    os.makedirs(jobs_dir, exist_ok=True)
                    with open(pending_marker, "w", encoding="utf-8") as f:
                        f.write(f"merge script ok {time.strftime('%F %T')}; awaiting git log\n")
                except Exception:
                    pass
                log_kanban_decision(
                    card=c,
                    round_num=rn,
                    engine=eng,
                    from_col=current_col,
                    to_col=current_col,
                    reason="merge script exited 0 but merge not yet visible in git log main",
                    action="merge-pending",
                    flags_path=flags_path,
                    state_dir=state_dir,
                )
            elif merge_visible:
                merged_cards.add(c)
                try:
                    os.makedirs(jobs_dir, exist_ok=True)
                    with open(os.path.join(jobs_dir, f"{c}.merged"), "w", encoding="utf-8") as f:
                        f.write(f"merged {time.strftime('%F %T')}\n")
                except Exception:
                    pass
                tid = (existing_tasks.get(c) or {}).get("id")
                if tid:
                    _move(c, tid, "done", "merged PR into main", rn, eng)
                log_kanban_decision(
                    card=c,
                    round_num=rn,
                    engine=eng,
                    from_col=current_col,
                    to_col="done",
                    reason="PR merged into main",
                    action="merge",
                    flags_path=flags_path,
                    state_dir=state_dir,
                )
            else:
                if not already_blocked:
                    tid = (existing_tasks.get(c) or {}).get("id")
                    if tid:
                        _move(c, tid, "blocked", f"merge failed for {c}", rn, eng)
                    log_kanban_decision(
                        card=c,
                        round_num=rn,
                        engine=eng,
                        from_col=current_col,
                        to_col="blocked",
                        reason=f"merge failed for {c}",
                        action="escalation",
                        flags_path=flags_path,
                        state_dir=state_dir,
                    )
                    # factory-merge-pr.sh fail() already sent needs-action; do not duplicate
                    try:
                        with open(os.path.join(tasks_dir, f"{c}.failed"), "w", encoding="utf-8") as f:
                            f.write(f"merge failed for {c}\n")
                    except Exception:
                        pass

        # 2. Failed / Stuck / Empty round
        elif state_key in ("failed_empty_round", "stuck", "failed"):
            auto_rec_on = get_flag("auto_stall_recovery", "off", flags_path, ("off", "on")) == "on"
            status_file = os.path.join(jobs_dir, f"{c}.r{rn}.status")
            raw_status = ""
            if os.path.exists(status_file):
                try:
                    with open(status_file, encoding="utf-8") as f:
                        raw_status = f.read().strip()
                except Exception:
                    pass
            # A next round is already queued (e.g. factory-job.sh's coder fallback): leave it alone.
            if coder_fallback.is_round_queued(c, rn + 1, jobs_dir, scripts_dir, active_crons, state_dir):
                continue
            # Standing coder fallback (factory-39); Claude by default, agy only if escalation_engine is agy.
            # A failed agy round hands the card to claude. Not gated by auto_stall_recovery.
            # Skipped once the card is blocked so a failed probe is reported only once.
            # factory-43c: a local coder round that ended in an OOM crash takes the same path
            # onto the next healthy engine in CODER_FALLBACK_CHAIN (docs/oom-guard.md); so does
            # factory-43e's round that never started for lack of headroom (aborted preflight-headroom).
            # factory-50: so does a failed local round that brings the card to N failed local rounds
            # (escalation to claude, docs/engine-escalation.md); below N the paths below are unchanged
            # unless the task header declares an Engine-line fallback (e.g. Engine: hermes
            # (fallback: claude).), which queues r+1 on that coder within the card cap so this
            # tick does not leave a stuck .failed marker.
            if (eng in ("claude", "agy") or coder_fallback.oom_round(jobs_dir, c, rn, eng)
                    or coder_fallback.headroom_round(raw_status, eng)
                    or escalation_route.wants_escalation(c, rn, eng, raw_status or desc, jobs_dir, tasks_dir,
                                                         flags_path=flags_path)
                    or auto_recovery.declared_coder_fallback(c, tasks_dir, eng)) and not already_blocked:
                has_other_cron = any(cron.startswith("fj-") and not cron.startswith(f"fj-{c}-") for cron in active_crons)
                fb = coder_fallback.decide(
                    card=c, round=rn, engine=eng, status=raw_status or desc,
                    jobs_dir=jobs_dir, tasks_dir=tasks_dir, scripts_dir=scripts_dir,
                    active_crons=active_crons,
                    agent_running=lambda: has_other_cron or is_local_agent_running(runner=agent_check_runner or runner),
                    probe=agy_probe_fn, state_dir=state_dir, flags_path=flags_path,
                )
                if fb.action == "defer":
                    continue
                if coder_fallback.apply(fb, jobs_dir, scripts_dir, runner=runner, state_dir=state_dir,
                                         report_runner=report_runner or runner, tasks_dir=tasks_dir):
                    tid = (existing_tasks.get(c) or {}).get("id")
                    if tid:
                        _move(c, tid, "running", f"{fb.to_engine} fallback r{fb.next_round}")
                    log_kanban_decision(
                        card=c,
                        round_num=fb.next_round,
                        engine=fb.to_engine,
                        from_col=current_col,
                        to_col="running",
                        reason=fb.reason,
                        action="start",
                        flags_path=flags_path,
                        state_dir=state_dir,
                    )
                    shadow_hook.write_shadow_record(
                        status="fallback", reason=fb.reason,
                        next_card=c, active_crons=active_crons,
                        merged_cards=merged_cards,
                        card_ids=cards, card_states=card_states,
                        eligible_cards=eligible_cards,
                        flags_path=flags_path,
                    )
                    return {"status": "fallback", "card": c, "round": fb.next_round, "engine": fb.to_engine}
                if fb.action in ("needs-action", "blocked"):
                    # needs-action already sent once (here or by factory-job.sh) and {c}.failed
                    # written; block the card without a second "stuck" escalation.
                    tid = (existing_tasks.get(c) or {}).get("id")
                    if tid and current_col != "blocked":
                        _move(c, tid, "blocked", fb.reason, rn, eng)
                    if fb.action == "needs-action" or current_col != "blocked":
                        log_kanban_decision(
                            card=c,
                            round_num=rn,
                            engine=eng,
                            from_col=current_col,
                            to_col="blocked",
                            reason=fb.reason,
                            action="escalation",
                            flags_path=flags_path,
                            state_dir=state_dir,
                        )
                    continue
            if auto_rec_on:
                esc = auto_recovery.check_retry_cap(
                    card=c,
                    jobs_dir=jobs_dir,
                    tasks_dir=tasks_dir,
                    flags_path=flags_path,
                    state_dir=state_dir,
                    round=rn,
                    engine=eng,
                    runner=report_runner or runner,
                )
                if esc is not None:
                    if not already_blocked:
                        tid = (existing_tasks.get(c) or {}).get("id")
                        if tid:
                            _move(c, tid, "blocked", f"stuck: {esc.reason}", rn, eng)
                        log_kanban_decision(
                            card=c,
                            round_num=rn,
                            engine=eng,
                            from_col=current_col,
                            to_col="blocked",
                            reason=esc.reason,
                            action="escalation",
                            flags_path=flags_path,
                            state_dir=state_dir,
                        )
                        # check_retry_cap already sent needs-action and wrote {c}.failed via _escalate_stuck
                else:
                    plan = auto_recovery.decide(
                        card=c,
                        round=rn,
                        engine=eng,
                        status=raw_status or desc,
                        jobs_dir=jobs_dir,
                        tasks_dir=tasks_dir,
                        flags_path=flags_path,
                        state_dir=state_dir,
                    )
                    if plan and not auto_recovery.is_already_launched(c, plan.next_round, jobs_dir, scripts_dir, state_dir):
                        has_other_cron = any(cron.startswith("fj-") and not cron.startswith(f"fj-{c}-") for cron in active_crons)
                        if not is_local_agent_running(runner=agent_check_runner or runner) and not has_other_cron:
                            # Clear any stale .failed marker before auto-recovery round launches
                            failed_file = os.path.join(tasks_dir, f"{c}.failed")
                            if os.path.exists(failed_file):
                                try:
                                    os.remove(failed_file)
                                except Exception:
                                    pass
                            auto_recovery.write_note(plan, jobs_dir, tasks_dir, flags_path, state_dir)
                            auto_recovery.launch(plan, jobs_dir, scripts_dir, runner=runner, flags_path=flags_path, state_dir=state_dir)
                            tid = (existing_tasks.get(c) or {}).get("id")
                            if tid:
                                _move(c, tid, "running", f"auto-recovery r{plan.next_round}")
                            log_kanban_decision(
                                card=c,
                                round_num=plan.next_round,
                                engine=plan.engine,
                                from_col=current_col,
                                to_col="running",
                                reason=f"auto-recovery r{plan.next_round} launched",
                                action="start",
                                flags_path=flags_path,
                                state_dir=state_dir,
                            )
                            batch_state_file = os.path.join(jobs_dir, "kanban-batch-finished.flag")
                            if os.path.exists(batch_state_file):
                                try:
                                    os.remove(batch_state_file)
                                except Exception:
                                    pass
                            shadow_hook.write_shadow_record(
                                status="recovered", reason=f"auto-recovery r{plan.next_round} launched",
                                next_card=c, active_crons=active_crons,
                                merged_cards=merged_cards,
                                card_ids=cards, card_states=card_states,
                                eligible_cards=eligible_cards,
                                flags_path=flags_path,
                            )
                            return {"status": "recovered", "card": c, "round": plan.next_round, "engine": plan.engine}
                    elif plan is None:
                        if not already_blocked:
                            tid = (existing_tasks.get(c) or {}).get("id")
                            if tid:
                                _move(c, tid, "blocked", f"stuck: {desc}", rn, eng)
                            log_kanban_decision(
                                card=c,
                                round_num=rn,
                                engine=eng,
                                from_col=current_col,
                                to_col="blocked",
                                reason=desc,
                                action="escalation",
                                flags_path=flags_path,
                                state_dir=state_dir,
                            )
                            if not (raw_status.startswith("done") and rn >= 4):
                                send_report(c, "needs-action", f"stuck: {desc}", runner=report_runner or runner)
                            try:
                                with open(os.path.join(tasks_dir, f"{c}.failed"), "w", encoding="utf-8") as f:
                                    f.write(f"stuck: {desc}\n")
                            except Exception:
                                pass
            else:
                if not already_blocked:
                    tid = (existing_tasks.get(c) or {}).get("id")
                    if tid and current_col != "blocked":
                        _move(c, tid, "blocked", f"stuck: {desc}", rn, eng)
                    log_kanban_decision(
                        card=c,
                        round_num=rn,
                        engine=eng,
                        from_col=current_col,
                        to_col="blocked",
                        reason=desc,
                        action="escalation",
                        flags_path=flags_path,
                        state_dir=state_dir,
                    )
                    if not (raw_status.startswith("done") and rn >= 4):
                        send_report(c, "needs-action", f"stuck: {desc}", runner=report_runner or runner)
                    try:
                        with open(os.path.join(tasks_dir, f"{c}.failed"), "w", encoding="utf-8") as f:
                            f.write(f"stuck: {desc}\n")
                    except Exception:
                        pass

        # 3. Changes requested with no queued next round
        elif state_key == "changes-requested":
            next_round = rn + 1
            has_next_round = (
                any(cron == f"fj-{c}-r{next_round}" or cron.startswith(f"fj-{c}-r{next_round}") for cron in active_crons)
                or bool(glob.glob(os.path.join(scripts_dir, f"fj-{c}-*-r{next_round}.sh")))
                or os.path.exists(os.path.join(jobs_dir, f"{c}.r{next_round}.status"))
            )
            if not has_next_round:
                status_file = os.path.join(jobs_dir, f"{c}.r{rn}.status")
                is_timed_out = True
                if changes_requested_timeout_s > 0.0 and os.path.exists(status_file):
                    try:
                        is_timed_out = (time.time() - os.path.getmtime(status_file)) >= changes_requested_timeout_s
                    except Exception:
                        is_timed_out = True

                if is_timed_out:
                    # factory-126: an APPROVE round with red tests is not "changes requested".
                    red_rc = cards_mod.approved_red_tests_rc(c, jobs_dir, rn)
                    if red_rc is not None:
                        reason_msg = cards_mod.approved_red_text(c, rn, red_rc, tasks_dir, jobs_dir,
                                                                 queued=False, failed_ids=True)
                        state_desc = f"stuck: {reason_msg}"
                    else:
                        reason_msg = f"changes requested r{rn} (engine={eng}) timed out with no next round queued"
                        state_desc = f"stuck: changes requested r{rn} timed out with no next round queued"
                    if not already_blocked:
                        tid = (existing_tasks.get(c) or {}).get("id")
                        if tid and current_col != "blocked":
                            _move(c, tid, "blocked", f"stuck: {reason_msg}", rn, eng)
                        log_kanban_decision(
                            card=c,
                            round_num=rn,
                            engine=eng,
                            from_col=current_col,
                            to_col="blocked",
                            reason=reason_msg,
                            action="escalation",
                            flags_path=flags_path,
                            state_dir=state_dir,
                        )
                        # factory-job.sh already sent needs-action when it queued no next round
                        try:
                            with open(os.path.join(tasks_dir, f"{c}.failed"), "w", encoding="utf-8") as f:
                                f.write(f"stuck: {reason_msg}\n")
                        except Exception:
                            pass
                    card_states[c] = ("stuck", state_desc, rn, eng)

    # factory-76: audit Depends tokens of queued / held cards and re-sequence the inbox queue
    # (dep_auditor flag: off = findings + proposed order only).  Never touches an in-flight card.
    try:
        in_flight = {c for c in cards if card_states[c][0] in ACTIVE_CARD_STATES
                     or any(cron.startswith(f"fj-{c}-") for cron in active_crons)}
        audit = dep_audit.run_audit(
            tasks_dir, jobs_dir, inbox_dir, merged_cards,
            card_states={c: card_states[c][0] for c in cards}, in_flight=in_flight,
            mode=dep_audit.audit_mode(flags_path), judge_fn=dep_judge_fn, flags_path=flags_path,
            report_runner=report_runner or runner,
        )
        for c in audit.get("edited", []):
            metadata_map[c] = load_card_metadata(c, tasks_dir)  # a dropped token counts this tick
    except Exception as e:  # the auditor must never break the tick
        print(f"dep_audit: {type(e).__name__}: {e}", file=sys.stderr)

    # factory-84 (docs/overlap-during-review.md): guard a running overlap round every tick (kill switch on or
    # memory gate failing => paused; hold timeouts => resumed; dead record => cleared). Flag off => skipped.
    try:
        if overlap.overlap_mode(flags_path) != "off" and overlap.load_state(jobs_dir):
            overlap.enforce(jobs_dir, flags_path=flags_path, memgate_fn=memgate_fn,
                            ps_out=parallel_slots.read_ps(agent_check_runner or runner))
    except Exception as e:  # never break the tick
        print(f"overlap enforce: {type(e).__name__}: {e}", file=sys.stderr)

    # Find next eligible Ready card (factory-96: one definition, shared with the
    # Rust parity checks): queued, no own cron, is_card_eligible, by (order, card).
    # factory-61: with the claim lane on, only the board's Ready column may be claimed.
    eligible_cards = start_pick.eligible_cards(
        cards, {c: card_states[c][0] for c in cards}, metadata_map, active_crons,
        tasks_dir, jobs_dir, scripts_dir, merged_cards,
        board_status={c: (existing_tasks.get(c) or {}).get("status") for c in cards},
        require_ready=lane_on and board_up,
    )

    # Card 29: inbox queue order first; order: sequential waits for the previous card's merge
    try:
        eligible_cards = inbox_hook.order_eligible(
            eligible_cards, {c: card_states[c][0] for c in cards}, merged_cards, inbox_dir,
            report_runner=report_runner or runner,
            # Stall guard: a card waiting on intake locks does not stop the queue; the next
            # card that does not depend on it may start (as for any held card).
            pass_through=lambda c, after: (
                intake_locks.waiting_on_locks(after, tasks_dir)
                and not held_dep_eligibility._depends_on(c, after, tasks_dir)),
        )
    except Exception:
        pass

    # (round, engine) to start per candidate; engine None => choose_engine below.
    start_plan: Dict[str, Tuple[int, Optional[str]]] = {c: (1, None) for c in eligible_cards}
    if lane_on and board_up:
        # factory-61: a round factory-job.sh deferred for a board hold resumes once a human
        # moves the card back to Ready.  Then the board's Ready order (priority, ties in the
        # factory order above) picks the card.
        for c in cards:
            st_key, _, rn_c, eng_c = card_states[c]
            if (st_key == "board-held" and c not in start_plan
                    and (existing_tasks.get(c) or {}).get("status") == "ready"
                    and not any(cron.startswith(f"fj-{c}-") for cron in active_crons)):
                eligible_cards.append(c)
                start_plan[c] = (max(rn_c, 1), eng_c if eng_c not in ("", "?") else None)
        eligible_cards = claim_lane.ready_order(eligible_cards, existing_tasks,
                                                priorities=board_sync.get("priorities"))
    if lane_on:
        # factory-230: the real run order on every board card face and in `status`.
        try:
            rows = board_order.run_order(
                inbox_hook.load_queue(inbox_dir), board_sync.get("priorities") or {}, card_states,
                ACTIVE_CARD_STATES,
                {c: str(t.get("title") or c) for c, t in existing_tasks.items() if isinstance(t, dict)},
                tasks_dir,
                done=lambda c: c in merged_cards or card_states.get(c, ("",))[0] in ("merged", "superseded"),
                eligible=eligible_cards,
            )
            board_order.publish_order(rows, board_sync.get("boards"), inbox_dir, board_factory)
        except Exception as e:  # display only: never break the tick
            print(f"board order publish: {type(e).__name__}: {e}", file=sys.stderr)

    if not eligible_cards:
        # Check if batch finished: no eligible cards left and no rounds currently active
        has_active_cards = any(
            card_states[c][0] in ACTIVE_CARD_STATES
            for c in cards
        ) or any(cron.startswith("fj-") for cron in active_crons)
        batch_state_file = os.path.join(jobs_dir, "kanban-batch-finished.flag")
        # factory-72: inbox-queued cards that cannot start are not a finished batch.
        blockers: List[Tuple[str, str]] = []
        if not has_active_cards:
            try:
                blockers = held_dep_eligibility.queue_blockers(
                    inbox_hook.load_queue(inbox_dir), tasks_dir, jobs_dir, scripts_dir, merged_cards,
                    board_status={t: (v or {}).get("status") for t, v in existing_tasks.items()},
                    require_ready=lane_on,
                )
            except Exception:
                blockers = []
        idle_reason = "no eligible cards remaining"
        if blockers:
            idle_reason = held_dep_eligibility.build_blocked_summary(blockers)
            if os.path.exists(batch_state_file):
                try:
                    os.remove(batch_state_file)  # the batch is not finished; re-arm batch-finished
                except Exception:
                    pass
            if held_dep_eligibility.record_blocked(jobs_dir, idle_reason):
                send_report("factory", "needs-action", idle_reason, runner=report_runner or runner)
        else:
            held_dep_eligibility.clear_blocked(jobs_dir)
        if (not blockers and not has_active_cards and cards and merged_cards
                and not os.path.exists(batch_state_file)):
            try:
                os.makedirs(jobs_dir, exist_ok=True)
                with open(batch_state_file, "w", encoding="utf-8") as f:
                    f.write(f"batch finished {time.strftime('%F %T')}\n")
            except Exception:
                pass
            send_report("factory", "batch-finished", "batch finished: no eligible cards remaining", runner=report_runner or runner)
        # factory-95: a running factory-job holds the slot on the idle row too, as on the
        # Rust LaunchAgent row (its wrapper passes --agent-running); probed only when recorded.
        idle_agent_running = (
            get_controller_mode(flags_path) in ("rust-shadow", "rust")
            and is_local_agent_running(runner=agent_check_runner or runner)
        )
        shadow_hook.write_shadow_record(
            status="idle", reason=idle_reason,
            next_card=None, active_crons=active_crons,
            merged_cards=merged_cards,
            card_ids=cards, card_states=card_states,
            eligible_cards=eligible_cards,
            flags_path=flags_path,
            agent_running=idle_agent_running,
        )
        if blockers:
            return {"status": "idle", "action": "none", "reason": idle_reason,
                    "queue_blocked": [{"card": c, "reason": r} for c, r in blockers]}
        return {"status": "idle", "action": "none"}

    held_dep_eligibility.clear_blocked(jobs_dir)
    next_card = eligible_cards[0]

    # Resolve controller mode and the local-agent probe once per tick.
    controller_mode = get_controller_mode(flags_path)
    agent_running = is_local_agent_running(runner=agent_check_runner or runner)
    second = None  # factory-62 second-slot decision (Python slot test, parallel_slots: on only)
    overlap_pick = None  # factory-84 overlap decision (Python slot test, overlap: on only)

    if controller_mode == "rust":
        # Rust slot gate (factory-44b): the Rust binary is the sole authority
        # for the pre-start_round slot test.  Fail closed on error, on a
        # non-positive slots_free, or on a disabled/error status.  It runs
        # before the sizing review; the Python slot test below is skipped.
        #
        # factory-45a: Rust also picks the card.  No --next-card is sent (the
        # binary echoes one back unchanged), so it selects from the inbox
        # queue.  Its pick must be in eligible_cards: Rust has no merge or
        # card-state information, and Python keeps that veto.  When Python
        # found nothing eligible the tick already returned idle above, so
        # Rust is only consulted when there is a card that could start.
        python_next = next_card
        slots_total, slots_used, slots_free, rust_next, rust_status = rust_slot.check_slot(
            active_crons=active_crons,
            next_card=None,
            agent_running=agent_running,
            flags_path=flags_path,
            tasks_dir=tasks_dir,
            runner=runner,
            inbox_dir=inbox_dir,
            jobs_dir=jobs_dir,
            scripts_dir=scripts_dir,
            merged_cards=merged_cards,
        )
        if rust_next is not None and rust_next != python_next:
            print(
                f"rust_slot: divergence: dispatcher next_card={python_next} "
                f"rust next_card={rust_next}",
                file=sys.stderr,
            )
        gate_status = None
        if not rust_slot.slot_is_free(slots_free, rust_status):
            gate_status = _rust_gate_status(rust_status)
            gate_reason = f"rust slot gate: slots_free={slots_free} (status={rust_status})"
        elif lane_on:
            # factory-61: the board's Ready order picks the card; Rust only gates the slot.
            if rust_next is not None and rust_next != python_next:
                print(f"rust_slot: lane on, board order wins: {python_next} (rust {rust_next})", file=sys.stderr)
        elif rust_next is None:
            gate_status = "idle" if rust_status == "idle" else "error"
            gate_reason = (
                f"rust slot gate: no rust next_card (status={rust_status}, "
                f"dispatcher next_card={python_next})"
            )
        elif rust_next not in eligible_cards:
            # queue.json keeps a card until it merges, so Rust re-picks a card
            # whose round is still in flight; that is a busy slot, not a fault.
            rust_state = card_states.get(rust_next, ("unknown",))[0]
            in_flight = rust_state in ACTIVE_CARD_STATES or any(
                cron.startswith(f"fj-{rust_next}-") for cron in active_crons
            )
            gate_status = "running" if in_flight else "error"
            gate_reason = f"rust slot gate: rust next_card={rust_next} not eligible (state={rust_state})"
        if gate_status is not None:
            shadow_hook.write_shadow_record(
                status=gate_status, reason=gate_reason,
                next_card=rust_next, active_crons=active_crons,
                merged_cards=merged_cards,
                card_ids=cards, card_states=card_states,
                eligible_cards=eligible_cards,
                flags_path=flags_path,
                agent_running=agent_running,
            )
            return {"status": gate_status, "action": "deferred", "reason": gate_reason}
        if not lane_on:
            next_card = rust_next
    else:
        # Python slot test: another local agent running or another card's
        # fj- cron scheduled.
        has_other_cron = any(cron.startswith("fj-") and not cron.startswith(f"fj-{next_card}-") for cron in active_crons)
        # factory-62 (docs/parallel-slots.md): flag parallel_slots off => nothing below runs (single slot);
        # shadow => log the second-slot decision and defer as before; on => start the allowed card.
        if agent_running or has_other_cron:
            ps_mode = parallel_slots.slots_mode(flags_path)
            if ps_mode != "off":
                def _engine_for(c: str) -> str:
                    m = metadata_map.get(c)
                    return choose_engine(
                        card=c,
                        data_class=m.data_class if m else "O",
                        allowlist=m.engine_allowlist if m else [],
                        merged_cards=merged_cards,
                        strands_broken=is_strands_broken(jobs_dir=jobs_dir, state_dir=state_dir, tasks_dir=tasks_dir),
                        repos_yaml_path=repos_yaml_path,
                        flags_path=flags_path,
                    )
                second = parallel_slots.decide_second_slot(
                    eligible_cards, card_states, active_crons, merged_cards, tasks_dir,
                    engine_for=_engine_for, agent_running=agent_running, jobs_dir=jobs_dir,
                    scripts_dir=scripts_dir, inbox_dir=inbox_dir, metadata_map=metadata_map,
                    memgate_fn=memgate_fn,
                    # live rounds + agents outside a known round (manual hermes chat) block slot 2
                    ps_out=parallel_slots.read_ps(agent_check_runner or runner),
                )
                parallel_slots.write_row(second, ps_mode)
                if ps_mode != "on" or not second.allow:
                    second = None
            # factory-84: no second slot => while the one in-flight card is in its Claude review, start one
            # overlap round on the live local builder (engine flag: hermes or strands). Flag off => nothing;
            # shadow => logged decision only.
            ov_mode = overlap.overlap_mode(flags_path) if second is None else "off"
            if ov_mode != "off":
                ov = overlap.decide_overlap(
                    eligible_cards, card_states, active_crons, merged_cards, tasks_dir, jobs_dir,
                    scripts_dir=scripts_dir, inbox_dir=inbox_dir, metadata_map=metadata_map,
                    memgate_fn=memgate_fn, ps_out=parallel_slots.read_ps(agent_check_runner or runner),
                    flags_path=flags_path,
                    strands_broken=is_strands_broken(jobs_dir=jobs_dir, state_dir=state_dir, tasks_dir=tasks_dir),
                )
                overlap.write_row(ov, ov_mode)
                if ov_mode == "on" and ov.allow:
                    overlap_pick = ov
        if overlap_pick is not None:
            next_card = overlap_pick.card
        elif second is not None:
            next_card = second.card
        elif agent_running or has_other_cron:
            shadow_hook.write_shadow_record(
                status="running", reason="local agent running or scheduled",
                next_card=next_card, active_crons=active_crons,
                merged_cards=merged_cards,
                card_ids=cards, card_states=card_states,
                eligible_cards=eligible_cards,
                flags_path=flags_path,
                agent_running=agent_running,
            )
            return {"status": "running", "action": "deferred", "reason": "local agent running or scheduled"}

    next_meta = metadata_map.get(next_card)
    data_class = next_meta.data_class if next_meta else "O"
    allowlist = next_meta.engine_allowlist if next_meta else []

    round_num, planned_engine = start_plan.get(next_card, (1, None))
    if overlap_pick is not None:
        engine = overlap_pick.engine or overlap.overlap_engine(flags_path)
    elif planned_engine:
        engine = planned_engine
    else:
        strands_broken = is_strands_broken(jobs_dir=jobs_dir, state_dir=state_dir, tasks_dir=tasks_dir)
        engine = choose_engine(
            card=next_card,
            data_class=data_class,
            allowlist=allowlist,
            merged_cards=merged_cards,
            strands_broken=strands_broken,
            repos_yaml_path=repos_yaml_path,
            flags_path=flags_path,
        )

    if controller_mode == "rust":
        # Budget gate (factory-45b): the engine depends on Rust's pick, so this
        # is a second call, made before the sizing review can spend anything.
        slots_free, budget_status, budget_reason = rust_slot.check_budget(
            card=next_card,
            engine=engine,
            active_crons=active_crons,
            agent_running=agent_running,
            flags_path=flags_path,
            tasks_dir=tasks_dir,
            runner=runner,
            inbox_dir=inbox_dir,
        )
        if not rust_slot.slot_is_free(slots_free, budget_status):
            gate_status = _rust_gate_status(budget_status)
            gate_reason = f"rust budget gate: {budget_reason} (status={budget_status})"
            if gate_status == "budget":
                _hold_budget_blocked(
                    next_card, engine, budget_reason, tasks_dir,
                    flags_path=flags_path, state_dir=state_dir,
                    runner=report_runner or runner,
                )
            shadow_hook.write_shadow_record(
                status=gate_status, reason=gate_reason,
                next_card=next_card, active_crons=active_crons,
                merged_cards=merged_cards,
                card_ids=cards, card_states=card_states,
                eligible_cards=eligible_cards,
                flags_path=flags_path,
                agent_running=agent_running,
            )
            return {"status": gate_status, "action": "deferred", "reason": gate_reason}

    # factory-135-c: intake hook ahead of the sizing-review gate.
    intake_flag = _intake_flag_value(flags_path)
    intake_skip_sizing = False
    if round_num == 1 and intake_flag in ("shadow", "on"):
        approval = _run_intake_hook(
            next_card, tasks_dir, state_dir, flags_path,
            grill_fn=claude_fn,
        )
        if intake_flag == "on":
            locks_out = None
            if approval is not None and approval.get("action") == "needs-locks":
                # One complete list per pass: tasks/<card>.locks-needed.md plus one check-in.
                # Past the intake pass cap the defaults are applied and the card proceeds.
                try:
                    locks_out = intake_locks.handle_needs_locks(
                        next_card,
                        approval.get("lock_items") or [{"question": q, "default": "", "reason": ""}
                                                       for q in approval.get("locks") or []],
                        tasks_dir=tasks_dir, state_dir=state_dir,
                        board=getattr(board, "board", None) or "software-factory")
                except Exception as e:  # noqa: BLE001 - fall back to the plain hold below
                    print(f"intake plan gate: locks list failed: {type(e).__name__}: {e}", file=sys.stderr)
                if locks_out is not None and not locks_out.get("notified"):
                    print(f"intake plan gate: {next_card}: check-in not sent "
                          f"({locks_out.get('notify_error') or 'post failed'}); next pass sends again",
                          file=sys.stderr)
                if locks_out is not None and locks_out.get("action") == "proceed":
                    approval = dict(approval, action="approved", execution_allowed=True,
                                    reason=locks_out.get("reason", ""))
            if approval is not None and approval.get("action") in ("held", "needs-locks"):
                # Round cap reached, or the grill listed open decisions the task file must lock:
                # the plan was really not approved — hold the card.
                overlap_pick = None
                hold_reason = (locks_out or {}).get("reason") if (locks_out or {}).get("action") == "hold" \
                    else f"intake plan gate: {approval.get('reason') or 'not approved'}"
                hold_path = os.path.join(tasks_dir, f"{next_card}.hold")
                if not os.path.exists(hold_path):
                    try:
                        with open(hold_path, "w", encoding="utf-8") as f:
                            f.write(f"{hold_reason}\n")
                    except OSError as e:
                        print(f"intake plan gate: hold write failed: {e}", file=sys.stderr)
                log_kanban_decision(
                    card=next_card, round_num=round_num, engine=engine, from_col="queued",
                    to_col="held", reason=hold_reason,
                    action="intake_plan_gate", flags_path=flags_path, state_dir=state_dir,
                )
                shadow_hook.write_shadow_record(
                    status="held", reason=hold_reason,
                    next_card=next_card, active_crons=active_crons,
                    merged_cards=merged_cards,
                    card_ids=cards, card_states=card_states,
                    eligible_cards=eligible_cards,
                    flags_path=flags_path,
                )
                return {"status": "held", "card": next_card, "reason": hold_reason}
            # Launch only after a real approval. Defer (no hold) on skipped/infra,
            # exceptions, a missing result, or any unknown action.
            if not (approval and approval.get("execution_allowed") is True):
                defer_reason = f"intake plan gate: {(approval or {}).get('reason') or 'not approved'}"
                shadow_hook.write_shadow_record(
                    status="deferred", reason=defer_reason,
                    next_card=next_card, active_crons=active_crons,
                    merged_cards=merged_cards,
                    card_ids=cards, card_states=card_states,
                    eligible_cards=eligible_cards,
                    flags_path=flags_path,
                )
                return {"status": "deferred", "action": "deferred", "card": next_card,
                        "reason": defer_reason}
        intake_skip_sizing = True

    # Card sizing review gate (factory-43g): review before starting round 1.
    if round_num == 1 and not intake_skip_sizing and not _run_card_sizing_review(
        next_card, tasks_dir, flags_path, claude_fn=claude_fn, state_dir=state_dir,
    ):
        overlap_pick = None
        shadow_hook.write_shadow_record(
            status="held", reason="card sizing review SPLIT — card held, split proposal written",
            next_card=next_card, active_crons=active_crons,
            merged_cards=merged_cards,
            card_ids=cards, card_states=card_states,
            eligible_cards=eligible_cards,
            flags_path=flags_path,
        )
        return {"status": "held", "card": next_card, "reason": "card sizing review SPLIT — card held, split proposal written"}

    if overlap_pick is not None and not overlap.begin(jobs_dir, overlap_pick, round_num):
        # factory-84: the record is written before the launch so the job knows it is the overlap round.
        reason = "overlap record already present (never two overlaps)"
        shadow_hook.write_shadow_record(
            status="running", reason=reason,
            next_card=next_card, active_crons=active_crons,
            merged_cards=merged_cards,
            card_ids=cards, card_states=card_states,
            eligible_cards=eligible_cards,
            flags_path=flags_path,
        )
        return {"status": "running", "action": "deferred", "reason": reason}

    if lane_state is not None and board_up:
        # factory-61 pull lane: atomic claim (long TTL) -> factory-job.sh -> worker_pid.
        tid = (existing_tasks.get(next_card) or {}).get("id")
        if not tid or not board.claim(tid, claim_lane.claim_ttl()):
            reason = f"claim of {next_card} ({tid or 'no task id'}) lost or refused; not starting"
            if overlap_pick is not None:
                overlap.abandon(jobs_dir, next_card)
            shadow_hook.write_shadow_record(
                status="claim-lost", reason=reason,
                next_card=next_card, active_crons=active_crons,
                merged_cards=merged_cards,
                card_ids=cards, card_states=card_states,
                eligible_cards=eligible_cards,
                flags_path=flags_path,
            )
            return {"status": "claim-lost", "action": "deferred", "card": next_card, "reason": reason}
        launcher = launch_fn or (lambda c, e, r, t: launch_job(c, e, r, t, scripts_dir))
        pid = launcher(next_card, engine, round_num, tid)
        if not pid:
            board.reclaim(tid, "factory: factory-job.sh launch failed")
            if overlap_pick is not None:
                overlap.abandon(jobs_dir, next_card)
            shadow_hook.write_shadow_record(
                status="error", reason="factory-job.sh launch failed",
                next_card=next_card, active_crons=active_crons,
                merged_cards=merged_cards,
                card_ids=cards, card_states=card_states,
                eligible_cards=eligible_cards,
                flags_path=flags_path,
            )
            return {"status": "error", "action": "deferred", "reason": "factory-job.sh launch failed"}
        claim_lane.register_worker_pid(tid, pid, board=board.board, runner=runner)
        board.heartbeat(tid, f"r{round_num} engine={engine} launched by tick pid={pid}")
        lane_state.update(next_card, tid=tid, round=round_num, engine=engine, factory_hold=None)
        if round_num == 1:
            try:
                os.makedirs(jobs_dir, exist_ok=True)
                with open(os.path.join(jobs_dir, f"{next_card}.started"), "w", encoding="utf-8") as f:
                    f.write(f"started card={next_card} engine={engine} round=1 ts={time.time()} "
                            f"claim={tid} pid={pid}\n")
            except Exception:
                pass
        start_ok = True
    else:
        start_ok = start_round(
            card=next_card,
            engine=engine,
            round_num=1,
            scripts_dir=scripts_dir,
            jobs_dir=jobs_dir,
            runner=runner,
            tasks_dir=tasks_dir,
        )
    if not start_ok:
        if overlap_pick is not None:
            overlap.abandon(jobs_dir, next_card)
        shadow_hook.write_shadow_record(
            status="error", reason="cron creation failed",
            next_card=next_card, active_crons=active_crons,
            merged_cards=merged_cards,
            card_ids=cards, card_states=card_states,
            eligible_cards=eligible_cards,
            flags_path=flags_path,
        )
        return {"status": "error", "action": "deferred", "reason": "cron creation failed"}

    batch_state_file = os.path.join(jobs_dir, "kanban-batch-finished.flag")
    if os.path.exists(batch_state_file):
        try:
            os.remove(batch_state_file)
        except Exception:
            pass

    tid = (existing_tasks.get(next_card) or {}).get("id")
    if tid and lane_state is None:
        board.move_task(tid, "running", f"started r1 on {engine}")

    log_kanban_decision(
        card=next_card,
        round_num=round_num,
        engine=engine,
        from_col="ready",
        to_col="running",
        reason=f"started r{round_num} on {engine}" + (" (claimed)" if lane_on else ""),
        action="start",
        flags_path=flags_path,
        state_dir=state_dir,
    )

    # Shadow hook: record slot decision (no behaviour change)
    shadow_hook.write_shadow_record(
        status="started",
        reason=f"started r{round_num} on {engine}",
        next_card=next_card,
        active_crons=active_crons,
        merged_cards=merged_cards,
        card_ids=cards,
        card_states=card_states,
        eligible_cards=eligible_cards,
        flags_path=flags_path,
    )

    result = {"status": "started", "card": next_card, "engine": engine, "round": round_num}
    if second is not None:
        result["slot"] = 2
    if overlap_pick is not None:
        result["overlap"] = True
        result["for_card"] = overlap_pick.for_card
    return result


if __name__ == "__main__":
    tick()
    sys.exit(0)
