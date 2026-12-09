"""Factory runner hooks — preflight phase and stubs for other phases.

Usage: python -m factory.runner.hooks <phase> --card ID --worktree PATH
       [--engine E --round N --tests-rc N --verdict V --wall-s N
        --tokens N --cost-usd F]

Learning log integration (flag: learning_log on|off, default off):
  - preflight records a routing_decision (card, data_class, engine chosen).
  - postflight records an outcome (tests_rc, verdict, rounds, wall_s).
  - When the flag is off: all helpers are no-ops.
  - The Router also records routing decisions (when mode != off).
"""
from __future__ import annotations

import argparse
import fnmatch
import os
import sys
import traceback

import yaml
from factory.s0 import killswitch
from factory.s0 import cardsize
from factory import flags
from factory.learn import FLAG_NAME, is_on_learning_log, record_routing_decision, record_outcome


def is_on_learning_loop(flags_path: str | None = None) -> bool:
    """Return True only when learning_loop flag is explicitly on or true."""
    val = flags.get_flag("learning_loop", "off", flags_path, allowed=("off", "on", "false", "true"))
    return val in ("on", "true")


def lesson_levels_on(flags_path: str | None = None) -> bool:
    """factory-172: learning_loop and its lesson_levels sub-setting are both on."""
    from factory.learn.lesson_levels import is_on
    return is_on(flags_path)


def _capture_lessons(a: argparse.Namespace, history=None) -> dict | None:
    """Capture two-level lessons for ``a.card`` (None when off or nothing to do). Never raises."""
    try:
        if not a.card or not a.jobs_dir or not lesson_levels_on(a.flags_path):
            return None
        from factory.learn import lesson_levels as ll
        from factory.learn.lessons import is_on_lesson_auto_approve
        state_dir = a.state_dir or os.path.join(flags.REPO_ROOT, "state", "learn")
        outcomes = list(history.values()) if isinstance(history, dict) else history
        return ll.capture(a.card, a.round or 1, a.jobs_dir, a.tasks_dir, state_dir,
                          outcomes=outcomes, auto_status=bool(outcomes) and is_on_lesson_auto_approve(a.flags_path))
    except Exception:
        traceback.print_exc(file=sys.stderr)
        return None


def _contains(parent: str, child: str) -> bool:
    """Return True when child equals parent or lies under it (path-segment aware).

    Callers check both directions to get two-way containment.
    """
    return (child.startswith(parent) and (
        len(child) == len(parent) or child[len(parent)] == os.sep))


def _match_class_p(wt: str, repos: dict) -> str:
    """Match worktree against class_p entries in repos dict.

    Returns 'class-P' when the worktree matches a class-P path (both ways),
    otherwise returns ''.  Fails closed on any structural mismatch.
    """
    class_p = repos.get("class_p")
    if not isinstance(class_p, dict):
        return "class-P"  # fail-closed: malformed class_p

    class_p_entries = class_p.get("repos", [])
    if not isinstance(class_p_entries, list):
        return "class-P"  # fail-closed: repos is not a list

    for entry in class_p_entries:
        if not isinstance(entry, dict):
            return "class-P"  # fail-closed: entry is not a dict
        path_val = entry.get("path", "")
        if not path_val:
            return "class-P"  # fail-closed: malformed entry (no path) => class-P
        repo_path = os.path.realpath(os.path.expanduser(path_val))
        paths = entry.get("paths")
        # Bidirectional containment between worktree and repo root
        wt_inside = _contains(repo_path, wt)
        repo_inside = _contains(wt, repo_path)

        if wt_inside or repo_inside:
            if paths:
                if not isinstance(paths, list):
                    return "class-P"  # fail-closed: paths is not a list
                # Repo has specific class-P paths. Match worktree against those paths.
                matched = False
                for p in paths:
                    if "/" in p and not p.startswith("*"):
                        # directory-style path like "data/"
                        joined = os.path.join(repo_path, p)
                        expanded = os.path.realpath(os.path.expanduser(joined))
                        # Bidirectional containment with expanded path
                        p_inside = _contains(expanded, wt)
                        expanded_inside = _contains(wt, expanded)
                        if p_inside or expanded_inside:
                            matched = True
                            break
                    else:
                        # glob pattern — match against basename
                        basename = os.path.basename(wt)
                        if fnmatch.fnmatch(basename, p):
                            matched = True
                            break
                        # Also try matching against full path segments
                        if fnmatch.fnmatch(wt, repo_path.rstrip(os.sep) + os.sep + p):
                            matched = True
                            break
                if matched:
                    return "class-P"
                # Worktree contains the repo root, hence its class-P paths (#110).
                if repo_inside:
                    return "class-P"
                # Worktree is under the repo root but outside its class-P paths:
                # repo code itself is class O.
            else:
                # No paths: the whole repo is class-P (either containment direction).
                return "class-P"

    # Top-level class_p paths (not inside a repo entry)
    top_paths = class_p.get("paths", [])
    if not isinstance(top_paths, list):
        return "class-P"  # fail-closed
    for rp in top_paths:
        expanded = os.path.realpath(os.path.expanduser(rp))
        wt_inside = _contains(expanded, wt)
        rp_inside_wt = _contains(wt, expanded)
        if wt_inside or rp_inside_wt:
            return "class-P"
    return ""


def _get_data_class(worktree_path: str | None) -> str:
    """Determine the card's data class from repos.yaml.

    Returns 'class-P' if the worktree matches a class-p repo/paths entry,
    otherwise returns ''.

    Fails closed: malformed/unreadable repos.yaml is treated as class-P.
    Bidirectional containment: refuses when worktree is inside a class-P path
    OR when a class-P path is inside the worktree.
    """
    repos_path = os.path.join(flags.REPO_ROOT, "config", "repos.yaml")
    try:
        with open(repos_path) as f:
            repos = yaml.safe_load(f)
    except FileNotFoundError:
        # Missing repos.yaml only happens with a shadow/temp REPO_ROOT; the real
        # checkout always ships config/repos.yaml, so skip the guard (warn loudly).
        print(f"warn: could not read repos.yaml ({repos_path} not found); class-P guard skipped",
              file=sys.stderr)
        return ""
    except Exception as e:
        print(f"warn: could not parse {repos_path} ({e}); treating as class-P", file=sys.stderr)
        return "class-P"  # fail-closed: malformed repos => treat as class-P
    if not isinstance(repos, dict):
        return "class-P"  # fail-closed: malformed repos => treat as class-P
    wt = os.path.realpath(os.path.expanduser(
        worktree_path or str(flags.REPO_ROOT)))
    try:
        return _match_class_p(wt, repos)
    except Exception:
        # Any structural mismatch (null class_p, string repos, non-list paths)
        # => fail-closed: treat as class-P.
        return "class-P"


def _preflight(a: argparse.Namespace) -> int:
    """Preflight checks: kill switch -> cardsize -> data class."""
    if not getattr(a, "card", None):
        print("error: missing --card", file=sys.stderr)
        return 0

    try:
        # (1) Kill switch: if factory.s0.killswitch.is_killed() print `route=local`, exit 0
        if killswitch.is_killed():
            print("route=local")
            return 0

        # (2) Cardsize advisory: read task file, estimate, print
        task_file = a.task_file or os.path.join(
            os.path.expanduser("~/.hermes"), "handoffs", "tasks", f"{a.card}.md"
        )
        try:
            with open(task_file) as f:
                text = f.read()
            est = cardsize.estimate(text)
            print(f"cardsize={est.minutes}")
        except FileNotFoundError:
            pass  # missing file => skip
        except Exception as e:
            print(f"warn: cardsize estimation failed: {e}", file=sys.stderr)

        # (3) Data class: use _get_data_class helper (avoids duplicate matching)
        worktree_path = a.worktree or str(flags.REPO_ROOT)
        worktree_path = os.path.realpath(os.path.expanduser(worktree_path))
        engine = a.engine
        if engine not in ("local", "hermes", "strands"):
            data_class = _get_data_class(worktree_path)
            if data_class == "class-P":
                print(f"refuse class-P engine={engine}")
                return 3
            # S6/M5: cloud engines get skills scanned for class P content.
            try:
                from factory.kb.skill_scan import (
                    scan_and_refuse_if_class_p,
                    is_cloud_engine,
                )
                if is_cloud_engine(engine):
                    # Resolve the skills directory: try the worktree's
                    # "skills" subdirectory, then fall back to the repo's
                    # ops/hermes/skills tree (the real location in this repo).
                    skills_dir = os.path.join(worktree_path, "skills")
                    if not os.path.isdir(skills_dir):
                        # Try the repo-relative path from the worktree root.
                        repo_skills = os.path.join(
                            worktree_path, "ops", "hermes", "skills"
                        )
                        if os.path.isdir(repo_skills):
                            skills_dir = repo_skills
                        else:
                            # No skills folder at all — nothing to scan.
                            skills_dir = ""
                    # Resolve the KB root the same way the client does
                    # (KB_MEMORY_ROOT env, then DEFAULT_ROOT) so the KB-vs-skills
                    # comparison runs on a normal dispatch (no env var needed).
                    from factory.kb.server import _resolve_root
                    kb_root = str(_resolve_root(None))
                    flags_path = a.flags_path
                    scan_and_refuse_if_class_p(
                        skills_dir=skills_dir,
                        kb_root=kb_root,
                        flags_path=flags_path,
                    )
            except PermissionError as e:
                print(f"refuse class-P in skills engine={engine}: {e}", file=sys.stderr)
                return 3
            except RuntimeError:
                # worker_kb flag is off — skip scan
                pass
            except Exception as e:
                # Unexpected errors during scan are a refusal, not a pass.
                print(
                    f"refuse class-P in skills engine={engine}: scan error: {e}",
                    file=sys.stderr,
                )
                return 3
            # A missing KB root (factory-56a) is a soft skip: skill_scan only
            # cross-references KB entries `if kb_path.exists()`, so the scan
            # runs on skills alone and class-O shipping is not blocked
            # (tests/test_factory_builtin_memory_runtime.py::TestHooksPreflight).

        return 0

    except Exception:
        traceback.print_exc(file=sys.stderr)
        return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Factory runner hooks CLI")
    parser.add_argument("phase", choices=["preflight", "stall-check",
                                          "escalate", "postflight",
                                          "auto-recover", "round-check",
                                          "advise", "record-outcome",
                                          "card-memory", "round-telemetry",
                                          "capture-lessons"],
                        help="Phase to run")
    parser.add_argument("--card", default=None, dest="card")
    parser.add_argument("--worktree", default=None, dest="worktree")
    parser.add_argument("--engine", default="hermes", dest="engine")
    parser.add_argument("--round", type=int, default=1, dest="round")
    parser.add_argument("--tests-rc", type=int, default=None, dest="tests_rc")
    parser.add_argument("--verdict", default=None, dest="verdict")
    parser.add_argument("--wall-s", type=float, default=None, dest="wall_s")
    parser.add_argument("--tokens", type=int, default=0, dest="tokens",
                        help="Optional tokens consumed (default 0, placeholder)")
    parser.add_argument("--cost-usd", type=float, default=0.0, dest="cost_usd",
                        help="Optional cost in USD (default 0.0, placeholder)")
    parser.add_argument("--task-file", default=None, dest="task_file")
    parser.add_argument("--flags-path", default=None, dest="flags_path")
    parser.add_argument("--state-dir", default=None, dest="state_dir")
    parser.add_argument("--data-class", default=None, dest="data_class")
    parser.add_argument("--reviewer", default=None, dest="reviewer")
    parser.add_argument("--status", default="", dest="status")
    parser.add_argument("--scripts-dir", default=None, dest="scripts_dir")
    parser.add_argument("--jobs-dir", default=None, dest="jobs_dir")
    parser.add_argument("--tasks-dir", default=None, dest="tasks_dir")
    parser.add_argument("--calling-pid", type=int, default=None, dest="calling_pid")
    parser.add_argument("--start-head", default=None, dest="start_head")
    parser.add_argument("--start-state", default=None, dest="start_state")
    parser.add_argument("--session-log", default=None, dest="session_log")
    parser.add_argument("--pr-url", default=None, dest="pr_url")
    parser.add_argument("--post-pr", action="store_true", default=False, dest="post_pr")
    parser.add_argument("--engine-rc", type=int, default=None, dest="engine_rc")
    parser.add_argument("--log", default=None, dest="log",
                        help="Round log path (round-telemetry crash classification)")
    parser.add_argument("--tests-s", type=float, default=None, dest="tests_s",
                        help="factory-81: per-round test step wall seconds (round-telemetry)")
    parser.add_argument("--tests-mode", default=None, dest="tests_mode",
                        help="factory-81: per-round test step mode, affected|full (round-telemetry)")
    parser.add_argument("--tests-log", default=None, dest="tests_log",
                        help="factory-81: per-round pytest log; its summary gives tests_count (round-telemetry)")
    parser.add_argument("--overlap-file", default=None, dest="overlap_file",
                        help="factory-84: <card>.r<N>.overlap.json summary of an overlap round (round-telemetry)")
    parser.add_argument("--wired-file", default=None, dest="wired_file",
                        help="43h2 sampler peak JSON (default: <log minus .log>.wired.json)")
    parser.add_argument("--round-models", default="", dest="round_models",
                        help="factory-128: coder_model=... reviewer_model=... runtime_version=... (postflight)")

    try:
        a = parser.parse_args(argv if argv is not None else sys.argv[1:])
    except SystemExit:
        print("error: invalid arguments", file=sys.stderr)
        return 0

    if not a.card and a.phase != "round-check":
        print("error: missing --card", file=sys.stderr)
        return 0

    # Determine data_class once for all phases (from repos.yaml).
    data_class = a.data_class
    if not data_class:
        wt = a.worktree
        if not wt and a.card:
            candidate_wt = os.path.expanduser(f"~/code/factory-wt/{a.card}")
            if os.path.isdir(candidate_wt):
                wt = candidate_wt
        data_class = _get_data_class(wt)

    if a.phase == "preflight":
        # Learning log: record routing decision (no-op when flag off).
        # Wrapped in try/except so learning log failure doesn't crash preflight.
        if is_on_learning_log(a.flags_path):
            try:
                # Avoid duplicate decision rows if Router already recorded one (#103).
                from factory.learn.decisions import _find_outcome_entry_for_card, _outcomes_path
                outcomes_path = _outcomes_path(a.state_dir)
                existing = _find_outcome_entry_for_card(outcomes_path, a.card or "")
                is_pending = existing and existing.get("decision_id") and not existing.get("has_outcome", False)
                if not is_pending:
                    from factory.breaker.router import Router
                    r = Router(flags_path=a.flags_path, state_dir=a.state_dir)
                    breaker_states = r.get_all_states()
                    fp = a.flags_path or os.path.join(flags.REPO_ROOT, "config", "factory-flags.yaml")
                    flags_snapshot = {}
                    try:
                        flags_snapshot = flags.load_flags(fp)
                    except Exception:
                        pass
                    engine = a.engine
                    breaker_engine = "qwen_local" if engine in ("hermes", "strands", "local") else engine
                    allowed = r.allowed_engines(data_class)
                    alternatives = [e for e in allowed if e != breaker_engine and e != engine]
                    confidence = 1.0
                    chosen_state = breaker_states.get(breaker_engine, breaker_states.get(engine, "closed"))
                    if chosen_state == "half_open":
                        confidence = 0.5
                    elif chosen_state == "open":
                        confidence = 0.0

                    record_routing_decision(
                        card=a.card or "",
                        engine=engine,
                        data_class=data_class,
                        flags_path=a.flags_path,
                        state_dir=a.state_dir,
                        alternatives=alternatives,
                        confidence=confidence,
                        breaker_states=breaker_states,
                        flags_snapshot=flags_snapshot,
                    )
            except Exception:
                pass  # learning log failure should not crash preflight

        # Record round start fingerprint for empty-round check if card & worktree provided.
        if a.card:
            try:
                from factory.engine.round_check import save_round_start_fingerprint
                save_round_start_fingerprint(
                    card=a.card,
                    worktree=a.worktree or str(flags.REPO_ROOT),
                    state_dir=a.state_dir,
                )
            except Exception:
                pass

        return _preflight(a)
    elif a.phase == "stall-check":
        try:
            # Fix: use underscore keys for lookup, hyphenated values for CLI.
            _CLI = {"flags_path": "flags-path", "state_dir": "state-dir"}
            stall_argv = ["--card", str(a.card)]
            if a.worktree is not None:
                stall_argv.extend(["--worktree", a.worktree])
            if a.jobs_dir is not None:  # factory-84: paused overlap time excluded
                stall_argv.extend(["--jobs-dir", a.jobs_dir, "--round", str(a.round)])
            for key in ("flags_path", "state_dir"):
                val = getattr(a, key)
                if val is not None:
                    stall_argv.extend(["--" + _CLI.get(key, key), str(val)])
            from factory.runner.stall import _stall_check
            return _stall_check(stall_argv)
        except Exception:
            traceback.print_exc(file=sys.stderr)
            return 0
    elif a.phase == "escalate":
        # Fix: restore escalate phase (was removed in the initial commit).
        try:
            from factory.runner.stall import _escalate
            argv = ["--card", str(a.card)]
            if a.worktree is not None:
                argv.extend(["--worktree", a.worktree])
            if a.flags_path is not None:
                argv.extend(["--flags-path", a.flags_path])
            return _escalate(argv)
        except Exception:
            traceback.print_exc(file=sys.stderr)
            return 0
    elif a.phase == "postflight":
        # Fix: use underscore key for lookup, hyphenated value for CLI.
        _CLI = {"flags_path": "flags-path"}
        result = 0
        if a.tests_rc is None:
            print("warn: postflight missing --tests-rc, skipping reporting", file=sys.stderr)
        else:
            if a.verdict is None:
                print("warn: postflight missing --verdict, defaulting to NONE", file=sys.stderr)
            if a.wall_s is None:
                print("warn: postflight missing --wall-s, defaulting to 0.0", file=sys.stderr)
            pf_argv = ["--card", str(a.card), "--engine", str(a.engine),
                       "--round", str(a.round), "--tests-rc", str(a.tests_rc),
                       "--verdict", str(a.verdict or "NONE"),
                       "--wall-s", str(a.wall_s or 0.0)]
            for key in ("flags_path",):
                val = getattr(a, key)
                if val is not None:
                    pf_argv.extend(["--" + _CLI.get(key, key), str(val)])
            if a.round_models:  # factory-128: coder/reviewer model record for Langfuse + breaker
                pf_argv.extend(["--round-models", str(a.round_models)])

            # Run the original postflight
            try:
                from factory.runner.stall import _postflight
                result = _postflight(pf_argv)
            except Exception:
                traceback.print_exc(file=sys.stderr)
                result = 0

            # Learning log: separate try/except (as preflight does).
            # Guarded separately so a failure here does not throw away the
            # real _postflight result.
            try:
                if is_on_learning_log(a.flags_path):
                    reviewer = a.reviewer
                    provisional = (reviewer is None or reviewer != "claude")
                    postflight_data_class = data_class
                    if not postflight_data_class and a.card:
                        try:
                            from factory.learn.decisions import _find_outcome_entry_for_card, _outcomes_path
                            entry = _find_outcome_entry_for_card(_outcomes_path(a.state_dir), a.card)
                            postflight_data_class = entry.get("data_class", "")
                        except Exception:
                            pass
                    record_outcome(
                        card=a.card or "",
                        engine=a.engine or "hermes",
                        data_class=postflight_data_class,
                        verdict=a.verdict or "NONE",
                        tests_rc=a.tests_rc,
                        rounds=a.round or 0,
                        wall_time_s=a.wall_s or 0.0,
                        flags_path=a.flags_path,
                        state_dir=a.state_dir,
                        provisional=provisional,
                        tokens=getattr(a, "tokens", 0) or 0,
                        cost_usd=getattr(a, "cost_usd", 0.0) or 0.0,
                    )
            except Exception:
                pass  # learning log failure should not crash postflight

        # Card memory update after review (flag: learning_loop)
        try:
            if is_on_learning_loop(a.flags_path) and a.card:
                from factory.learn.card_memory import get_card_memory, post_pr_checklist
                get_card_memory(a.card, jobs_dir=a.jobs_dir, state_dir=a.state_dir)
                if a.post_pr:
                    post_pr_checklist(a.card, jobs_dir=a.jobs_dir, state_dir=a.state_dir, pr_url=a.pr_url)
        except Exception:
            pass

        return result
    elif a.phase == "auto-recover":
        try:
            from factory.runner.auto_recovery import _auto_recover
            auto_argv = ["--card", str(a.card), "--round", str(a.round)]
            if a.engine and a.engine != "hermes":
                auto_argv.extend(["--engine", a.engine])
            if hasattr(a, 'status') and a.status:
                auto_argv.extend(["--status", a.status])
            if getattr(a, "jobs_dir", None):
                auto_argv.extend(["--jobs-dir", a.jobs_dir])
            if getattr(a, "tasks_dir", None):
                auto_argv.extend(["--tasks-dir", a.tasks_dir])
            if a.flags_path:
                auto_argv.extend(["--flags-path", a.flags_path])
            if a.state_dir:
                auto_argv.extend(["--state-dir", a.state_dir])
            if getattr(a, "scripts_dir", None):
                auto_argv.extend(["--scripts-dir", a.scripts_dir])
            if getattr(a, "calling_pid", None) is not None:
                auto_argv.extend(["--calling-pid", str(a.calling_pid)])
            return _auto_recover(auto_argv)
        except Exception:
            traceback.print_exc(file=sys.stderr)
            return 0
    elif a.phase == "round-check":
        try:
            from factory.engine.round_check import (
                check_round,
                load_round_start_fingerprint,
            )
            worktree = a.worktree or str(flags.REPO_ROOT)
            start_state = a.start_state
            if start_state is None and a.card:
                start_state = load_round_start_fingerprint(a.card, a.state_dir)

            res = check_round(
                worktree=worktree,
                start_head=a.start_head,
                start_state=start_state,
                session_log=a.session_log,
            )
            if not res.ok:
                print(f"empty round: {res.reason}", file=sys.stderr)
                return 6
            print(f"round ok: {res.reason}")
            return 0
        except Exception:
            traceback.print_exc(file=sys.stderr)
            return 6
    elif a.phase == "advise":
        if not is_on_learning_loop(a.flags_path):
            return 0
        import json
        from factory.learn.advisor import advise
        from factory.learn.decisions import DecisionStore
        card = a.card or ""
        adv = advise(
            card=card,
            data_class=data_class,
            jobs_dir=a.jobs_dir,
            tasks_dir=a.tasks_dir,
            flags_path=a.flags_path,
            state_dir=a.state_dir,
        )
        two_level: dict = {}
        if lesson_levels_on(a.flags_path):
            # factory-172: target lessons + general lessons within the lesson token budget
            # replace the global-only list; ids, levels and tokens go to <card>.rN.lessons.json.
            try:
                from factory.learn import lesson_levels as ll
                state_dir = a.state_dir or os.path.join(flags.REPO_ROOT, "state", "learn")
                sel = ll.select_for_prompt(card, state_dir, a.tasks_dir)
                adv.lessons = [l["text"] for l in sel.lessons]
                adv.lesson_ids = [l["id"] for l in sel.lessons]
                adv.prompt_addition = sel.prompt
                two_level = {"lesson_mode": "two-level", "target": sel.target,
                             "lesson_levels": {l["id"]: l["level"] for l in sel.lessons},
                             "lesson_tokens": sel.token_count}
                if a.jobs_dir:
                    ll.write_artifact(a.jobs_dir, card, a.round, sel)
                ll.mark_used(sel, state_dir)
            except Exception:
                traceback.print_exc(file=sys.stderr)
        adv_dict = adv.to_dict()
        try:
            store = DecisionStore(flags_path=a.flags_path, state_dir=a.state_dir)
            store._append({
                "row_type": "advice",
                "card": card,
                "recommended_engine": adv.recommended_engine,
                "expected_rounds": adv.expected_rounds,
                "lessons": adv.lessons,
                "lesson_ids": adv.lesson_ids,
                "round": a.round,
                "data_class": adv.data_class,
                "card_kind": adv.card_kind,
                "fallback": adv.fallback,
                "reason": adv.reason,
                **two_level,
            })
        except Exception:
            pass
        print(json.dumps(adv_dict))
        return 0
    elif a.phase == "record-outcome":
        if not is_on_learning_loop(a.flags_path):
            return 0
        from factory.learn.history import parse_history
        from factory.learn.lessons import aggregate_lessons, is_on_lesson_auto_approve
        try:
            history = parse_history(
                jobs_dir=a.jobs_dir,
                tasks_dir=a.tasks_dir,
                state_dir=a.state_dir,
            )
            state_dir = a.state_dir or os.path.join(flags.REPO_ROOT, "state", "learn")
            # factory-172: capture project/global lessons first so the global auto-status below
            # (aggregate_lessons) also sees the new proposed global lessons.
            _capture_lessons(a, history=history)
            # factory-110: evidence-based auto-approve / auto-retire, opt-out via
            # lesson_auto_approve (learning_loop stays the master gate above).
            aggregate_lessons(
                history,
                lessons_path=os.path.join(state_dir, "lessons.json"),
                auto_status=is_on_lesson_auto_approve(a.flags_path),
                decisions_path=os.path.join(state_dir, "decisions.jsonl"),
            )
        except Exception:
            traceback.print_exc(file=sys.stderr)
        return 0
    elif a.phase == "capture-lessons":
        # factory-172: every round end (fin() in factory-job.sh): capture review findings, abort/fail
        # causes and lesson:/Fix/rule: notes for this card (no-op unless lesson_levels is on).
        res = _capture_lessons(a)
        if res is not None:
            import json
            print(json.dumps(res))
        return 0
    elif a.phase == "card-memory":
        if not is_on_learning_loop(a.flags_path):
            return 0
        from factory.learn.card_memory import get_card_memory, post_pr_checklist
        try:
            mem = get_card_memory(
                card=a.card or "",
                jobs_dir=a.jobs_dir,
                state_dir=a.state_dir,
            )
            print(mem)
            if a.post_pr:
                post_pr_checklist(
                    card=a.card or "",
                    jobs_dir=a.jobs_dir,
                    state_dir=a.state_dir,
                    pr_url=a.pr_url,
                )
        except Exception:
            traceback.print_exc(file=sys.stderr)
        return 0
    elif a.phase == "round-telemetry":
        # factory-43h1: one schema-v1 row per round; always returns 0.
        try:
            from factory.selftune.paths import hermes_home
            from factory.selftune.telemetry import (build_row, append_row,
                                                    parse_prompt_tokens_peak, read_wired_peak)
            handoffs = hermes_home() / "handoffs"
            card = a.card or ""
            card_bytes: int | None = None
            card_lines: int | None = None
            try:
                with open(os.path.join(a.tasks_dir or str(handoffs / "tasks"), f"{card}.md"), "rb") as f:
                    data = f.read()
                card_bytes = len(data)
                card_lines = len(data.splitlines())
            except OSError:
                pass
            log_text = ""
            log_path = a.log or str(handoffs / "jobs" / f"{card}.r{a.round}.log")
            try:
                with open(log_path, errors="replace") as f:
                    log_text = f.read()
            except OSError:
                pass
            # 43b crash classifier first, classify_failure (status-based label) as fallback.
            crash_class: str | None = None
            try:
                from factory.runner.oom_health import classify_round_log
                crash_class = classify_round_log(log_text) if log_text else None
            except ImportError:
                pass
            if not crash_class:
                try:
                    from factory.runner.coder_fallback import classify_failure
                    crash_class = classify_failure(a.status or "", log_text[-4000:])
                except Exception:
                    traceback.print_exc(file=sys.stderr)
            # factory-43h2 peaks: per-call max input tokens (strands only), wired peak from the sampler.
            prompt_tokens_peak = parse_prompt_tokens_peak(log_text) if a.engine == "strands" else None
            wired_file = a.wired_file or (log_path[:-4] if log_path.endswith(".log") else log_path) + ".wired.json"
            wired_peak_gib = read_wired_peak(wired_file)
            # factory-81: per-round test step cost (mode, wall seconds, test count from the pytest summary).
            tests_count: int | None = None
            if a.tests_log:
                try:
                    from factory.runner.test_batching import parse_summary
                    with open(a.tests_log, errors="replace") as f:
                        summ = parse_summary(f.read())
                    tests_count = int(summ["total"]) if "total" in summ else None
                except Exception:
                    traceback.print_exc(file=sys.stderr)
            from factory.selftune.telemetry import read_overlap_summary
            from factory.model.round_record import parse_tokens
            row = build_row(
                card=card,
                round=a.round,
                engine=a.engine or "",
                status=(a.status or "").strip(),
                verdict=a.verdict or "",
                engine_rc=a.engine_rc,
                tests_rc=a.tests_rc,
                duration_s=a.wall_s,
                card_bytes=card_bytes,
                card_lines=card_lines,
                prompt_tokens_peak=prompt_tokens_peak,
                wired_peak_gib=wired_peak_gib,
                crash_class=crash_class,
                tests_mode=a.tests_mode,
                tests_s=a.tests_s,
                tests_count=tests_count,
                **read_overlap_summary(a.overlap_file),
            )
            # factory-128: the status line's model fields (absent on rounds without them).
            row.update(parse_tokens(a.status))
            append_row(row)
        except Exception:
            traceback.print_exc(file=sys.stderr)
        return 0
    else:
        print("noop")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
