"""factory-85: Claude quota window (factory/runner/engine_quota.py + factory-job.sh / merge-gate wiring).

Covers detection parsing, auto-expiry + clear-on-success, the operator CLI, class P waiting, the reviewer and
builder swap to agy, the factory-71 class-O exception in the merge gates, and the post-window Claude re-review
queue. No network, no real claude/agy/gh: stubs only, all state under tmp_path.
"""
import datetime as dt
import json
import os
import signal
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from factory.runner import engine_quota as eq

REPO_ROOT = Path(__file__).resolve().parent.parent
JOB_SH = REPO_ROOT / "ops" / "hermes" / "factory-job.sh"
PTZ = ZoneInfo("America/Los_Angeles")
CARD = "test-card"
# 21 Nov 2026 20:26 PT (the evening the card was written)
NOW = dt.datetime(2026, 11, 21, 20, 26, tzinfo=PTZ).astimezone(dt.timezone.utc)


@pytest.fixture(autouse=True)
def quota_file(tmp_path, monkeypatch):
    p = tmp_path / "hh" / "state" / "engines" / "claude-quota.json"
    monkeypatch.setenv("FACTORY_CLAUDE_QUOTA_FILE", str(p))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hh"))
    monkeypatch.setenv("FACTORY_LEARN_STATE_DIR", str(tmp_path / "learn"))
    return p


def _task(tasks: Path, data_class="O", card=CARD, allowlist=None):
    tasks.mkdir(parents=True, exist_ok=True)
    al = f" Engine allowlist: {allowlist}." if allowlist is not None else ""
    # Repo: must be a listed target: factory-merge-pr.sh refuses an unlisted Repo: value (factory-156).
    (tasks / f"{card}.md").write_text(
        f"# {card}\nRepo: local-llm-software-factory. Data class: {data_class}.{al} Round cap: 3.\n")


def _pt(t):
    return t.astimezone(PTZ)


# --- detection --------------------------------------------------------------------------------

@pytest.mark.parametrize("msg", [
    "Claude AI usage limit reached|1763791200",
    "Claude usage limit reached. Your limit will reset at 11pm (America/Los_Angeles).",
    "5-hour limit reached ∙ resets 11pm",
    "You've hit your limit · resets 11pm (America/Los_Angeles)",
    'API Error: 429 {"type":"error","error":{"type":"rate_limit_error","message":"..."}}',
    "Weekly limit reached ∙ resets Nov 24, 9am",
])
def test_detects_claude_usage_limits(msg):
    assert eq.is_quota_error(msg)


@pytest.mark.parametrize("msg", [
    "Error: not logged in. Please run /login",
    "Invalid API key · Please run /login",
    "authentication failed",
    "429 passed in 300s",
    "see line 429 of foo.py",
    "",
])
def test_auth_failures_and_noise_are_not_quota(msg):
    assert not eq.is_quota_error(msg)


def test_parse_reset_clock_pt():
    t = eq.parse_reset("Your limit will reset at 11pm (America/Los_Angeles).", NOW)
    assert _pt(t) == dt.datetime(2026, 11, 21, 23, 0, tzinfo=PTZ)


def test_parse_reset_clock_minutes_and_other_tz():
    t = eq.parse_reset("resets 11:30pm (America/New_York)", NOW)
    assert t == dt.datetime(2026, 11, 21, 23, 30, tzinfo=ZoneInfo("America/New_York")).astimezone(dt.timezone.utc)


def test_parse_reset_clock_already_past_is_tomorrow():
    t = eq.parse_reset("5-hour limit reached ∙ resets 8pm", NOW)  # 20:00 < 20:26 => next day
    assert _pt(t) == dt.datetime(2026, 11, 22, 20, 0, tzinfo=PTZ)


def test_parse_reset_epoch_iso_and_month():
    assert eq.parse_reset("usage limit reached|1763791200", NOW) == dt.datetime.fromtimestamp(1763791200, dt.timezone.utc)
    assert eq.parse_reset("quota exceeded, reset: 2026-11-22T07:00:00Z", NOW) == dt.datetime(2026, 11, 22, 7, tzinfo=dt.timezone.utc)
    assert _pt(eq.parse_reset("Weekly limit reached ∙ resets Nov 24, 9am", NOW)) == dt.datetime(2026, 11, 24, 9, tzinfo=PTZ)
    assert eq.parse_reset("rate limit exceeded", NOW) is None


def test_observe_records_parsed_reset(quota_file):
    res = eq.observe("x\nYou've hit your limit · resets 11pm (America/Los_Angeles)\n", 1, "review", NOW)
    assert res.startswith("exhausted until=2026-11-21T23:00:00-08:00")
    st = json.loads(quota_file.read_text())
    assert st["status"] == "exhausted" and st["source"] == "detected" and st["until"] == "2026-11-21T23:00:00-08:00"
    assert "hit your limit" in st["reason"]


def test_observe_default_plus_one_hour(quota_file):
    assert "default +1h" in eq.observe("API Error: 429 rate_limit_error", 1, "build", NOW)
    assert eq.active_until(NOW) == NOW + dt.timedelta(hours=1)


def test_observe_auth_failure_and_unrelated_failure_record_nothing(quota_file):
    assert eq.observe("Error: invalid api key", 1, "review", NOW) == "noop"
    assert eq.observe("Traceback: boom", 1, "build", NOW) == "noop"
    assert not quota_file.exists()


def test_observe_review_with_verdict_is_success_even_if_it_mentions_rate_limits(quota_file):
    eq.set_exhausted(NOW + dt.timedelta(hours=1), "operator", now=NOW)
    out = "Finding: the rate limit exceeded path is untested.\nVERDICT: APPROVE\n"
    assert eq.observe(out, 0, "review", NOW + dt.timedelta(hours=2)) == "cleared"
    assert json.loads(quota_file.read_text())["status"] == "available"


def test_observe_keeps_later_operator_window(quota_file):
    later = NOW + dt.timedelta(hours=5)
    eq.set_exhausted(later, "operator", now=NOW)
    eq.observe("API Error: 429 rate_limit_error", 1, "build", NOW)
    assert eq.active_until(NOW) == later


# --- expiry / re-probe ------------------------------------------------------------------------

def test_auto_expiry_then_first_success_clears(quota_file):
    eq.set_exhausted(NOW + dt.timedelta(minutes=34), "operator", now=NOW)
    assert eq.is_exhausted(NOW)
    after = NOW + dt.timedelta(hours=1)
    assert not eq.is_exhausted(after)  # window over by itself: Claude is used again (the re-probe)
    assert json.loads(quota_file.read_text())["status"] == "exhausted"  # not cleared until a success
    assert eq.observe("", 0, "build", after) == "cleared"
    st = json.loads(quota_file.read_text())
    assert st["status"] == "available" and st["source"] == "claude-success" and st["previous"]["source"] == "operator"


def test_reprobe_failure_opens_new_window(quota_file):
    eq.set_exhausted(NOW + dt.timedelta(minutes=10), "detected", now=NOW)
    later = NOW + dt.timedelta(minutes=20)
    eq.observe("Claude AI usage limit reached", 1, "review", later)
    assert eq.active_until(later) == later + dt.timedelta(hours=1)


def test_malformed_state_fails_open(quota_file):
    quota_file.parent.mkdir(parents=True)
    quota_file.write_text('{"status": "exhausted", "until": "garbage"}')
    assert not eq.is_exhausted(NOW)
    quota_file.write_text("not json")
    assert not eq.is_exhausted(NOW)


def test_state_path_is_shared_not_per_worktree(monkeypatch, tmp_path):
    monkeypatch.delenv("FACTORY_CLAUDE_QUOTA_FILE")
    monkeypatch.setenv("FACTORY_DATA_ROOT", str(tmp_path / "some-worktree"))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
    assert eq.state_path() == str(tmp_path / "hermes" / "state" / "engines" / "claude-quota.json")


# --- operator CLI -----------------------------------------------------------------------------

@pytest.mark.parametrize("text,want", [
    ("23:00", dt.datetime(2026, 11, 21, 23, 0, tzinfo=PTZ)),
    ("11pm", dt.datetime(2026, 11, 21, 23, 0, tzinfo=PTZ)),
    ("20:00", dt.datetime(2026, 11, 22, 20, 0, tzinfo=PTZ)),  # already past today => tomorrow
    ("+90m", _pt(NOW + dt.timedelta(minutes=90))),
    ("2026-11-21T23:00", dt.datetime(2026, 11, 21, 23, 0, tzinfo=PTZ)),  # naive ISO = PT
    ("2026-11-22T07:00:00Z", dt.datetime(2026, 11, 21, 23, 0, tzinfo=PTZ)),
])
def test_parse_until(text, want):
    assert eq.parse_until(text, NOW) == want


@pytest.mark.parametrize("text", ["garbage", "25:00", "13pm", "2026-11-20T10:00", ""])
def test_parse_until_rejects(text):
    with pytest.raises(ValueError):
        eq.parse_until(text, NOW)


def test_cli_set_status_clear(quota_file, capsys):
    assert eq.main(["set-exhausted", "--until", "+2h"]) == 0
    assert "exhausted until" in capsys.readouterr().out
    st = json.loads(quota_file.read_text())
    assert st["status"] == "exhausted" and st["source"] == "operator" and st["until"].endswith(("-08:00", "-07:00"))
    assert eq.main(["status"]) == 0
    assert json.loads(capsys.readouterr().out)["active"] is True
    assert eq.main(["clear"]) == 0
    assert json.loads(quota_file.read_text())["status"] == "available"


def test_cli_errors_are_nonzero(quota_file, capsys):
    assert eq.main(["set-exhausted", "--until", "garbage"]) == 2
    assert eq.main(["set-exhausted"]) == 2
    assert eq.main(["bogus"]) == 2
    assert not quota_file.exists()


# --- routing: class P waits, class O swaps ----------------------------------------------------

def _agy_flags(tmp_path):
    f = tmp_path / "flags-agy.yaml"
    f.write_text("escalation_engine: agy\n")
    return str(f)


def test_route(tmp_path):
    tasks = tmp_path / "tasks"
    _task(tasks, "O", "card-o")
    _task(tasks, "P", "card-p")
    flags = _agy_flags(tmp_path)
    assert eq.route("claude", "card-o", str(tasks), now=NOW) == "claude"  # no window
    eq.set_exhausted(NOW + dt.timedelta(hours=1), "operator", now=NOW)
    # Default (escalation_engine: claude) waits instead of driving agy.
    assert eq.route("claude", "card-o", str(tasks), now=NOW).startswith("wait ")
    assert eq.route("claude", "card-o", str(tasks), now=NOW, flags_path=flags).startswith("agy 2026-11-21T21:26")
    assert eq.route("claude", "card-p", str(tasks), now=NOW, flags_path=flags).startswith("wait ")
    assert eq.route("claude", "missing", str(tasks), now=NOW, flags_path=flags).startswith("wait ")  # unknown class fails closed
    assert eq.route("strands", "card-o", str(tasks), now=NOW) == "strands"
    assert eq.route("claude", "card-o", str(tasks), now=NOW + dt.timedelta(hours=2), flags_path=flags) == "claude"  # expired


def test_route_cli_logs_engine_fallback(tmp_path, capsys, monkeypatch):
    tasks = tmp_path / "tasks"
    _task(tasks, "O")
    eq.set_exhausted(eq._now() + dt.timedelta(hours=1), "operator")
    # Default flag: wait, do not drive agy.
    assert eq.main(["route", "--use", "fix", "--engine", "claude", "--card", CARD, "--tasks-dir", str(tasks),
                    "--round", "2", "--log-decision"]) == 0
    assert capsys.readouterr().out.startswith("wait ")
    flagroot = tmp_path / "flagroot"
    (flagroot / "config").mkdir(parents=True)
    (flagroot / "config" / "factory-flags.yaml").write_text("escalation_engine: agy\n")
    monkeypatch.setenv("FACTORY_DATA_ROOT", str(flagroot))
    # Re-import path already bound; pass flags_path instead of relying on env for this process.
    assert eq.route("claude", CARD, str(tasks), now=eq._now(), flags_path=str(flagroot / "config" / "factory-flags.yaml")).startswith("agy ")


# --- factory-job.sh review section (real code, stub claude/agy) -------------------------------

def _job_lines():
    return JOB_SH.read_text().splitlines()


def _helpers():
    return "\n".join(l for l in _job_lines() if l.startswith(("quota_route(){", "quota_observe(){",
                                                                "quota_rereview_enqueue(){")))


def _review_slice():
    code = JOB_SH.read_text()
    return code[code.index("log_reviewer_fallback() {"):code.index('echo "REVIEW route=$route')]


def _run_review(tmp_path, data_class="O", claude="echo 'VERDICT: APPROVE'", agy="echo 'VERDICT: APPROVE'",
                window=True, allowlist=None, opt_in_agy=False):
    home = tmp_path / "home"
    bin_ = tmp_path / "bin"
    tasks = home / ".hermes" / "handoffs" / "tasks"
    jobs = home / ".hermes" / "handoffs" / "jobs"
    for d in (bin_, jobs):
        d.mkdir(parents=True, exist_ok=True)
    _task(tasks, data_class, allowlist=allowlist)
    for name, body in (("claude", f'echo called >> "{tmp_path}/claude.calls"\n{claude}'),
                       ("agy", f'echo "$*" >> "{tmp_path}/agy.calls"\n{agy}'),
                       ("git", "exit 0")):
        (bin_ / name).write_text(f"#!/bin/bash\n{body}\n")
        (bin_ / name).chmod(0o755)
    if window:
        eq.set_exhausted(eq._now() + dt.timedelta(hours=1), "operator")
    script = f"""set -u
T="{tasks}" J="{jobs}" S="{jobs}/{CARD}.r1" card={CARD} round=1 WT="{tmp_path}" PRURL="https://example.invalid/pull/9"
out="$S.review.md" PROMPT="READ-ONLY review" ALLOW="" DENY="" PY="{sys.executable}"
FACTORY_REVIEWER=claude
R="{tmp_path / "flagroot"}"
rep() {{ echo "REP: $*"; }}
{_helpers()}
{_review_slice()}
echo "FINAL_REVIEWER=$REVIEWER"; echo "FINAL_VERDICT=${{v:-none}}"; echo "FINAL_ROUTE=$route"
echo "QUOTA_HOLD=${{QUOTA_HOLD:-}}"; echo "CLAUDE_HOLD=$CLAUDE_HOLD"
"""
    env = {**os.environ, "HOME": str(home), "PATH": f"{bin_}:{os.environ['PATH']}",
           "PYTHONPATH": str(REPO_ROOT)}
    flagroot = tmp_path / "flagroot"  # the factory checkout ($R): job helpers read its flags
    (flagroot / "config").mkdir(parents=True, exist_ok=True)
    if opt_in_agy:
        (flagroot / "config" / "factory-flags.yaml").write_text("escalation_engine: agy\n")
        env["FACTORY_DATA_ROOT"] = str(flagroot)
    r = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    calls = lambda n: (tmp_path / f"{n}.calls").read_text() if (tmp_path / f"{n}.calls").exists() else ""
    return r.stdout, calls("claude"), calls("agy"), jobs / f"{CARD}.r1.review.md"


def test_window_class_o_reviews_on_agy_without_claude_call(tmp_path):
    out, claude_calls, agy_calls, rev = _run_review(tmp_path, opt_in_agy=True)
    assert claude_calls == ""  # no wasted Claude call
    assert "--dangerously" not in agy_calls and "skip" not in agy_calls  # factory-62 safe mode
    assert "FINAL_REVIEWER=agy" in out and "FINAL_VERDICT=APPROVE" in out
    assert "FINAL_ROUTE=hermes-cron-agy-quota-window" in out
    assert out.count("REVIEWER FALLBACK: claude -> agy") == 1
    assert eq.QUOTA_MARK in rev.read_text()
    q = eq.rereview_pending()
    assert len(q) == 1 and q[0]["card"] == CARD and q[0]["pr"] == "https://example.invalid/pull/9"
    rows = [json.loads(x) for x in (tmp_path / "learn" / "decisions.jsonl").read_text().splitlines()]
    assert [r["row_type"] for r in rows] == ["reviewer_fallback"]


def test_window_class_o_changes_requested_not_requeued(tmp_path):
    out, claude_calls, _, rev = _run_review(tmp_path, agy="echo 'VERDICT: CHANGES REQUESTED'", opt_in_agy=True)
    assert claude_calls == "" and "FINAL_VERDICT=CHANGES REQUESTED" in out
    assert eq.QUOTA_MARK in rev.read_text()
    assert eq.rereview_pending() == []  # only approvals get a re-review


def test_window_agy_no_verdict_holds_without_claude(tmp_path):
    out, claude_calls, _, _ = _run_review(tmp_path, agy="echo 'agy crashed'; exit 1", opt_in_agy=True)
    assert claude_calls == "" and "FINAL_VERDICT=none" in out and "QUOTA_HOLD=1" in out


def test_window_class_p_waits_no_agy_no_claude(tmp_path):
    out, claude_calls, agy_calls, rev = _run_review(tmp_path, data_class="P")
    assert claude_calls == "" and agy_calls == ""
    assert "FINAL_VERDICT=none" in out and "QUOTA_HOLD=1" in out and "FINAL_ROUTE=claude-quota-wait" in out
    assert "card waits (escalation_engine is not agy, class P, or agy not in its Engine allowlist" in rev.read_text()
    rows = [json.loads(x) for x in (tmp_path / "learn" / "decisions.jsonl").read_text().splitlines()]
    assert rows[-1]["row_type"] == "reviewer_fallback" and rows[-1]["to_reviewer"] == ""


def test_no_window_claude_reviews_and_success_clears_expired_state(tmp_path, quota_file):
    eq.set_exhausted(eq._now() - dt.timedelta(minutes=1), "operator")  # window already over
    out, claude_calls, agy_calls, _ = _run_review(tmp_path, window=False)
    assert claude_calls and agy_calls == ""
    assert "FINAL_ROUTE=hermes-cron-claude-native" in out
    assert json.loads(quota_file.read_text())["status"] == "available"


def test_reactive_quota_records_window_but_factory71_still_holds(tmp_path, quota_file):
    """No window at review start: a Claude usage-limit error records the window (next rounds use agy at once);
    this round's agy APPROVE stays advisory (factory-71 unchanged)."""
    out, _, _, rev = _run_review(tmp_path, window=False, opt_in_agy=True,
                                 claude="echo 'Claude usage limit reached. Your limit will reset at 11pm.' ; exit 1")
    assert "FINAL_VERDICT=none" in out and "CLAUDE_HOLD=1" in out
    st = json.loads(quota_file.read_text())
    assert st["status"] == "exhausted" and st["source"] == "detected" and st["until"].startswith(
        ("2026", "2027")) and "T23:00:00" in st["until"]
    assert eq.QUOTA_MARK not in rev.read_text()


# --- factory-job.sh build + fix-round swap ----------------------------------------------------

def test_build_start_swap_line(tmp_path):
    lines = _job_lines()
    i = next(i for i, l in enumerate(lines) if l.startswith('  if [ "$engine" = claude ]; then _q=$(quota_route build'))
    block = "\n".join(lines[i:i + 2])
    for q, want in (("agy 2026-11-21T23:00:00-08:00", "ENGINE=agy"), ("claude", "ENGINE=claude")):
        script = (f'engine=claude round=1 S="{tmp_path}/s"\nrep(){{ echo "REP $*"; }}\n'
                  f'quota_route(){{ echo "{q}"; }}\n{block}\necho "ENGINE=$engine"\n')
        r = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
        assert want in r.stdout, r.stdout + r.stderr
    script = (f'engine=claude round=1 S="{tmp_path}/s"\nrep(){{ echo "REP $*"; }}\n'
              f'quota_route(){{ echo "wait 2026-11-21T23:00:00-08:00"; }}\n{block}\necho "ENGINE=$engine"\n')
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
    assert "ENGINE=" not in r.stdout and "card waits (escalation_engine is not agy, class P, or agy not in its Engine allowlist" in r.stdout
    assert (tmp_path / "s.status").read_text().startswith("aborted preflight-refused")  # coder_fallback skips it
    # placed after the kill-switch reroute and before the engine starts
    s = JOB_SH.read_text()
    assert s.index("routing engine to local hermes") < s.index("quota_route build claude") < s.index('echo engine > "$S.phase"')


def test_build_detection_hook_after_engine_exit():
    s = JOB_SH.read_text()
    i = s.index("[ $erc -ne 0 ] && oom_check\n")
    assert s[i:].splitlines()[1].strip() == '[ "$engine" = claude ] && quota_observe "$log" "$erc" build "ENGINE START engine=claude"'


def _fix_tail(tmp_path, quota_out):
    lines = _job_lines()
    tail = next(i for i, l in enumerate(lines) if l.startswith('if [ "$v" = APPROVE ]'))
    home = tmp_path / "home"
    (home / ".hermes" / "scripts").mkdir(parents=True)
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    (bin_ / "hermes").write_text(f'#!/bin/bash\necho "$*" >> "{tmp_path}/hermes.calls"\n')
    (bin_ / "hermes").chmod(0o755)
    pre = (f'card={CARD} engine=strands round=2 mode=build v="CHANGES REQUESTED" trc=0 PRURL="" guest=skip\n'
           f'J="{tmp_path}" T="{tmp_path}" S="{tmp_path}/s" ORIG_REVIEWER=claude; unset FACTORY_REVIEWER\n'
           f'rep(){{ echo "$*" >> "{tmp_path}/rep.log"; }}\nnext_engine(){{ echo claude; }}\n'
           f'quota_route(){{ echo "$1 $2" >> "{tmp_path}/qr.args"; echo "{quota_out}"; }}\n')
    r = subprocess.run(["bash", "-c", pre + "\n".join(lines[tail:]) + "\n"], capture_output=True, text=True,
                       env={**os.environ, "HOME": str(home), "PATH": f"{bin_}:{os.environ['PATH']}"}, timeout=30)
    assert r.returncode == 0, r.stderr
    rep = (tmp_path / "rep.log").read_text()
    return home / ".hermes" / "scripts", rep, (tmp_path / "qr.args").read_text()


def test_fix_round_escalation_to_claude_runs_on_agy_in_window(tmp_path):
    scripts, rep, args = _fix_tail(tmp_path, "agy 2026-11-21T23:00:00-08:00")
    assert args.strip() == "fix claude"
    assert [p.name for p in scripts.glob("fj-*")] == [f"fj-{CARD}-agy-r3.sh"]
    assert "export FACTORY_REVIEWER=claude" in (scripts / f"fj-{CARD}-agy-r3.sh").read_text()
    assert "queued fix round r3 escalated strands -> agy" in rep


def test_fix_round_class_p_waits(tmp_path):
    scripts, rep, _ = _fix_tail(tmp_path, "wait 2026-11-21T23:00:00-08:00")
    assert not list(scripts.glob("fj-*")) and not (tmp_path / "hermes.calls").exists()
    assert rep.startswith("needs-action") and "card waits (escalation_engine is not agy, class P, or agy not in its Engine allowlist" in rep


def test_fix_round_no_window_unchanged(tmp_path):
    scripts, rep, _ = _fix_tail(tmp_path, "claude")
    assert [p.name for p in scripts.glob("fj-*")] == [f"fj-{CARD}-claude-r3.sh"]


def test_quota_hold_branch_and_status_marker():
    s = JOB_SH.read_text()
    assert "${QUOTA_HOLD:+ hold=claude-quota}" in s
    assert s.index('elif [ -n "${QUOTA_HOLD:-}" ]') < s.index('elif [ "$mode" = build ] && [ $round -lt 4 ] && {')
    assert "${QUOTA_WINDOW:+ — reviewed by agy (Claude quota out)}" in s  # PR comment header
    # the kick CALL (not just the helper definition) runs after the fix-round queueing block
    call = "\ndeclare -F quota_rereview_kick >/dev/null && quota_rereview_kick\n"
    assert s.count(call) == 1
    assert s.index(call) > s.index('elif [ "$mode" = build ] && [ $round -lt 4 ] && {')
    assert s.index(call) > s.index('hermes cron create 1m --name "fj-$card-r$nr"')
    assert s.rstrip().endswith("true")


# --- merge gates ------------------------------------------------------------------------------

def _merge_case(tmp_path, data_class="O", route=eq.AGY_QUOTA_ROUTE, mark=True, verdict="APPROVE", allowlist=None):
    tasks = tmp_path / "tasks"
    _task(tasks, data_class, allowlist=allowlist)
    st = tmp_path / "s"
    st.write_text(f"done engine=strands tests=0 guest=skip review_route={route} verdict={verdict}\n")
    rv = tmp_path / "r"
    rv.write_text("VERDICT: APPROVE\n" + (f"factory-85: {eq.QUOTA_MARK} - window\n" if mark else ""))
    return eq.main(["merge-ok", "--status-file", str(st), "--review-file", str(rv), "--card", CARD,
                    "--tasks-dir", str(tasks)])


def test_merge_ok_only_class_o_marked_quota_window_approve(tmp_path):
    assert _merge_case(tmp_path) == 0
    assert _merge_case(tmp_path, data_class="P") == 1
    assert _merge_case(tmp_path, mark=False) == 1
    assert _merge_case(tmp_path, route="hermes-cron-agy-review") == 1
    assert _merge_case(tmp_path, verdict="CHANGES") == 1
    assert _merge_case(tmp_path, allowlist="claude, strands") == 1  # agy not allowlisted: never merges
    assert _merge_case(tmp_path, allowlist="claude, strands, agy") == 0


def test_merge_pr_script_accepts_class_o_quota_window(tmp_path):
    from tests.test_factory_71_merge_gate import _env, _gh_calls, _home, _jobs, _repo
    for dc, merged in (("O", True), ("P", False)):
        home = _home(tmp_path / dc)
        _repo(home, "def test_pr():\n    assert True\n")
        _task(home / ".hermes" / "handoffs" / "tasks", dc)
        (_jobs(home) / f"{CARD}.r2.status").write_text(
            f"done engine=agy tests=0 guest=skip review_route={eq.AGY_QUOTA_ROUTE} verdict=APPROVE\n")
        (_jobs(home) / f"{CARD}.r2.review.md").write_text(f"VERDICT: APPROVE\nfactory-85: {eq.QUOTA_MARK}\n")
        env = {**_env(home), "PYTHONPATH": str(REPO_ROOT)}
        subprocess.run(["bash", str(REPO_ROOT / "ops" / "hermes" / "factory-merge-pr.sh"), CARD], env=env,
                       capture_output=True, text=True, timeout=300)
        assert ("pr merge" in _gh_calls(home)) is merged, dc


def test_review_merge_gate_passes_quota_route_to_merge_pr(tmp_path):
    from tests.test_factory_71_merge_gate import _home, _run_gate, _status
    home = _home(tmp_path)
    _status(home, 1, f"done engine=agy tests=0 guest=skip review_route={eq.AGY_QUOTA_ROUTE} verdict=APPROVE")
    r = _run_gate(home)
    assert (home / "merge-pr-calls.log").exists(), r.stdout


# --- post-window Claude re-review -------------------------------------------------------------

class FakeRunner:
    def __init__(self, review="VERDICT: APPROVE\n", rc=0):
        self.calls, self.review, self.rc = [], review, rc

    def __call__(self, cmd, **kw):
        self.calls.append(cmd)
        if cmd[:3] == ["gh", "pr", "diff"]:
            return SimpleNamespace(returncode=0, stdout="diff --git a b\n", stderr="")
        if cmd[0] == "claude":
            return SimpleNamespace(returncode=self.rc, stdout=self.review, stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")


def _dirs(tmp_path):
    jobs, tasks = tmp_path / "jobs", tmp_path / "tasks"
    jobs.mkdir()
    _task(tasks, "O")
    return str(jobs), str(tasks)


def test_rereview_enqueue_dedupes():
    assert eq.rereview_enqueue(CARD, 2, "https://x/pull/1", "2026-11-21T23:00:00-08:00")
    assert not eq.rereview_enqueue(CARD, 2, "https://x/pull/1")
    assert eq.rereview_enqueue(CARD, 3, "https://x/pull/1")
    assert len(eq.rereview_pending()) == 2


def test_rereview_waits_while_window_active(tmp_path):
    jobs, tasks = _dirs(tmp_path)
    eq.rereview_enqueue(CARD, 2, "https://x/pull/1")
    eq.set_exhausted(eq._now() + dt.timedelta(hours=1), "operator")
    fr = FakeRunner()
    assert "window active" in eq.rereview_run(jobs, tasks, runner=fr)[0]
    assert fr.calls == [] and len(eq.rereview_pending()) == 1


def test_rereview_approve_posts_comment_and_marks_done(tmp_path):
    jobs, tasks = _dirs(tmp_path)
    eq.rereview_enqueue(CARD, 2, "https://x/pull/1")
    fr = FakeRunner()
    out = eq.rereview_run(jobs, tasks, runner=fr)
    assert out == [f"{CARD} r2: APPROVE blocking=0"]
    claude = next(c for c in fr.calls if c[0] == "claude")
    assert "READ-ONLY" in claude[2] and "Edit,Write" in claude[claude.index("--disallowedTools") + 1]
    assert any(c[:3] == ["gh", "pr", "comment"] for c in fr.calls)
    assert eq.rereview_pending() == []
    assert not (Path(tasks) / f"{CARD}-rereview-fix.md").exists()


def test_rereview_blocking_opens_fix_card(tmp_path):
    jobs, tasks = _dirs(tmp_path)
    eq.rereview_enqueue(CARD, 2, "https://x/pull/1")
    fr = FakeRunner("1. **BLOCKING** foo.py:3 drops the lock\n2. MINOR style\nVERDICT: CHANGES REQUESTED\n")
    eq.rereview_run(jobs, tasks, runner=fr)
    fc = Path(tasks) / f"{CARD}-rereview-fix.md"
    assert fc.exists() and "drops the lock" in fc.read_text() and "Data class: O" in fc.read_text()
    assert any("needs-action" in c and "BLOCKING" in " ".join(c) for c in fr.calls)
    row = json.loads((Path(eq.rereview_path())).read_text().splitlines()[0])
    assert row["status"] == "done" and row["fix_card"] == f"{CARD}-rereview-fix" and row["blocking"] == 1


def test_rereview_quota_error_stops_and_records_window(tmp_path):
    jobs, tasks = _dirs(tmp_path)
    eq.rereview_enqueue(CARD, 2, "https://x/pull/1")
    eq.rereview_enqueue(CARD, 3, "https://x/pull/2")
    fr = FakeRunner("Claude AI usage limit reached", rc=1)
    out = eq.rereview_run(jobs, tasks, runner=fr)
    assert len(out) == 1 and "left pending" in out[0]
    assert sum(1 for c in fr.calls if c[0] == "claude") == 1
    assert len(eq.rereview_pending()) == 2 and eq.is_exhausted()


def test_blocking_findings_ignores_rubric_text():
    txt = ("Produce findings (only BLOCKING/MAJOR => CHANGES REQUESTED)\nNo BLOCKING issues.\n"
           "3. BLOCKING: x.py:1 bad\n")
    assert eq.blocking_findings(txt) == ["3. BLOCKING: x.py:1 bad"]


# --- software-factory-ops skill updater -------------------------------------------------------

def test_apply_skill_backs_up_then_appends_once(tmp_path):
    hh = tmp_path / "hermes"
    base = hh / "skills" / "software-factory" / "software-factory-ops"
    (base / "references").mkdir(parents=True)
    (base / "SKILL.md").write_text("# ops\n")
    script = REPO_ROOT / "ops" / "hermes" / "apply-skill-claude-quota.py"
    env = {**os.environ, "HERMES_HOME": str(hh)}
    for _ in range(2):
        r = subprocess.run([sys.executable, str(script)], env=env, capture_output=True, text=True)
        assert r.returncode == 0, r.stderr
    text = (base / "SKILL.md").read_text()
    assert text.count("## Claude quota window (factory-85)") == 1 and "set-exhausted --until 23:00" in text
    assert len(list((hh / "backups").glob("SKILL.md.bak-before-factory85-claude-quota-*"))) == 1
    assert "factory-85" in (base / "references" / "lessons-learned.md").read_text()


# --- round 10 review: Engine allowlist, build-detection tail, no token retry on quota, fix-card policy ----

def test_route_respects_engine_allowlist(tmp_path):
    tasks = tmp_path / "tasks"
    _task(tasks, "O", "no-agy", allowlist="claude, strands")
    _task(tasks, "O", "with-agy", allowlist="claude, strands, agy")
    _task(tasks, "O", "no-list")
    eq.set_exhausted(NOW + dt.timedelta(hours=1), "operator", now=NOW)
    flags = _agy_flags(tmp_path)
    assert eq.route("claude", "no-agy", str(tasks), now=NOW, flags_path=flags).startswith("wait ")
    assert eq.route("claude", "with-agy", str(tasks), now=NOW, flags_path=flags).startswith("agy ")
    assert eq.route("claude", "no-list", str(tasks), now=NOW, flags_path=flags).startswith("agy ")  # no allowlist = no restriction
    assert eq.agy_refused("no-agy", str(tasks)) == "agy not in Engine allowlist"
    assert eq.agy_refused("with-agy", str(tasks)) is None
    assert eq.may_swap_to_agy("with-agy", str(tasks)) == "escalation_engine is not agy"
    assert eq.may_swap_to_agy("with-agy", str(tasks), flags_path=flags) is None


def test_route_cli_logs_allowlist_wait(tmp_path, capsys):
    tasks = tmp_path / "tasks"
    _task(tasks, "O", allowlist="claude, strands")
    eq.set_exhausted(eq._now() + dt.timedelta(hours=1), "operator")
    assert eq.main(["route", "--use", "build", "--engine", "claude", "--card", CARD, "--tasks-dir", str(tasks),
                    "--round", "4", "--log-decision"]) == 0
    assert capsys.readouterr().out.startswith("wait ")
    row = json.loads((tmp_path / "learn" / "decisions.jsonl").read_text().splitlines()[-1])
    assert row["row_type"] == "engine_fallback" and row["to_engine"] == ""
    assert "escalation_engine is not agy" in row["reason"] or "agy not in Engine allowlist" in row["reason"]


def test_window_class_o_default_waits_without_agy_opt_in(tmp_path):
    out, claude_calls, agy_calls, _ = _run_review(tmp_path)
    assert claude_calls == "" and agy_calls == ""
    assert "FINAL_ROUTE=claude-quota-wait" in out and "QUOTA_HOLD=1" in out and "FINAL_VERDICT=none" in out
    assert eq.rereview_pending() == []


def test_window_class_o_without_agy_in_allowlist_waits(tmp_path):
    out, claude_calls, agy_calls, rev = _run_review(tmp_path, allowlist="claude, strands")
    assert claude_calls == "" and agy_calls == ""
    assert "FINAL_ROUTE=claude-quota-wait" in out and "QUOTA_HOLD=1" in out and "FINAL_VERDICT=none" in out
    assert eq.rereview_pending() == []


def test_window_class_o_with_agy_in_allowlist_reviews_on_agy(tmp_path):
    out, claude_calls, agy_calls, _ = _run_review(tmp_path, allowlist="claude, strands, agy", opt_in_agy=True)
    assert claude_calls == "" and agy_calls and "FINAL_ROUTE=hermes-cron-agy-quota-window" in out


def test_quota_hit_skips_token_file_retry(tmp_path, quota_file):
    out, claude_calls, _, _ = _run_review(
        tmp_path, window=False, claude="echo 'Claude usage limit reached. Your limit will reset at 11pm.' ; exit 1")
    assert claude_calls.splitlines() == ["called"]  # one Claude call, no token-file retry on a quota hit
    assert "CLAUDE QUOTA: exhausted" in out and "CLAUDE_HOLD=1" in out  # advisory agy fallback, factory-71 holds
    assert json.loads(quota_file.read_text())["status"] == "exhausted"


def test_auth_failure_still_gets_token_file_retry(tmp_path, quota_file):
    out, claude_calls, _, _ = _run_review(tmp_path, window=False, claude="echo 'Error: invalid api key'; exit 1")
    assert claude_calls.splitlines() == ["called", "called"]  # native + token-file retry (not a quota hit)
    assert "CLAUDE QUOTA" not in out
    assert not quota_file.exists()


def test_build_detection_ignores_rate_limit_talk_before_final_output(quota_file):
    log = ("ENGINE START engine=claude\n"
           + "I added retry handling for the API's rate limit exceeded (429) responses.\n"
           + "".join(f"edited file {i}\n" for i in range(40))
           + "Error: tests failed\nENGINE EXIT 1 now\nSCOPE DONE x alerts=0\n")
    assert eq.observe(log, 1, "build", NOW) == "noop" and not quota_file.exists()
    log = ("ENGINE START engine=claude\n" + "".join(f"edited file {i}\n" for i in range(40))
           + "Claude AI usage limit reached|1763791200\nSCOPE DONE x alerts=0\nENGINE EXIT 1 now\n")
    assert eq.observe(log, 1, "build", NOW).startswith("exhausted")


def test_fix_card_copies_original_policy(tmp_path):
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    (tasks / f"{CARD}.md").write_text(
        f"# {CARD}\nRepo: other-repo. Data class: O. Engine allowlist: claude, strands. "
        "Reviewer: claude. Builder: hermes. Base: main. Round cap: 9.\n")
    txt = eq.fix_card_text({"card": CARD, "round": 2, "pr": "u"}, ["BLOCKING x"], "r.md", str(tasks))
    head = txt.splitlines()[1]
    assert "Repo: other-repo." in head and "Engine allowlist: claude, strands." in head and "agy" not in head
    assert "Builder: hermes." in head and "Reviewer: claude." in head and "Data class: O." in head
    (tasks / f"{CARD}.md").write_text(f"# {CARD}\nRepo: x. Data class: O. Builder: strands.\n")
    head = eq.fix_card_text({"card": CARD, "round": 2}, [], "r.md", str(tasks)).splitlines()[1]
    assert "Engine allowlist" not in head  # original had none: none added
    head = eq.fix_card_text({"card": "gone", "round": 2}, [], "r.md", str(tasks)).splitlines()[1]
    assert "Engine allowlist: claude, strands." in head  # original missing: narrow default, no agy


def _reaper(tmp_path, pending: bool, new_session: bool = False, py_delay: float = 0.0):
    home = tmp_path / "home"
    jobs = home / ".hermes" / "handoffs" / "jobs"
    jobs.mkdir(parents=True)
    # factory-107: stand in for macOS nohup without a console session (the tart exec guest): it fails before
    # exec exactly like /usr/bin/nohup's _vprocmgr_detach_from_console() error. The reaper puts
    # $HOME/.local/bin first on PATH, so this fixture is what it would get if it still used nohup.
    fakebin = home / ".local" / "bin"
    fakebin.mkdir(parents=True)
    (fakebin / "nohup").write_text("#!/bin/bash\necho \"nohup: can't detach from console: Undefined error: 0\" >&2\n"
                                   "exit 127\n")
    (fakebin / "nohup").chmod(0o755)
    q = tmp_path / "hh" / "state" / "engines" / "claude-rereview.jsonl"
    q.parent.mkdir(parents=True, exist_ok=True)
    q.write_text(json.dumps({"card": CARD, "round": 2, "status": "pending" if pending else "done"}) + "\n")
    repo = tmp_path / "repo"
    (repo / "factory").mkdir(parents=True)
    calls = tmp_path / "py.calls"
    py = tmp_path / "fakepy"
    py.write_text(f'#!/bin/bash\n{f"sleep {py_delay}" if py_delay else ""}\necho "$PWD $*" >> "{calls}"\n')
    py.chmod(0o755)
    ps = tmp_path / "fakeps"
    ps.write_text("#!/bin/bash\ntrue\n")
    ps.chmod(0o755)
    # factory-102 (now on main): pass-through nohup shim on PATH, added so the pre-107 reaper
    # test could run under tart exec. factory-107's reaper no longer uses nohup; it also
    # prepends $HOME/.local/bin, where this helper's failing nohup fixture lives, so the
    # reaper still sees the failing nohup. Keep the shim so main's test helper is preserved.
    shim_bin = tmp_path / "bin"
    shim_bin.mkdir()
    nohup = shim_bin / "nohup"
    nohup.write_text('#!/bin/bash\nexec "$@"\n')
    nohup.chmod(0o755)
    env = {**os.environ, "HOME": str(home), "HERMES_HOME": str(tmp_path / "hh"), "REAPER_PS": str(ps),
           "FACTORY_REPO": str(repo), "FACTORY_PY": str(py),
           "PATH": f"{shim_bin}{os.pathsep}{os.environ.get('PATH', '')}"}
    argv = ["bash", str(REPO_ROOT / "ops" / "hermes" / "factory-status-reaper.sh")]
    if new_session:
        # No controlling TTY, own session: the reaper is the session/process-group leader, like a cron or
        # `tart exec` child. It exits right after spawning; then the whole leader group is torn down.
        # Output goes to files, not pipes, so we see the leader exit itself, not the drain closing a pipe.
        so, se = tmp_path / "reaper.out", tmp_path / "reaper.err"
        with open(so, "w") as fo, open(se, "w") as fe:
            p = subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL, stdout=fo, stderr=fe,
                                 start_new_session=True)
            rc = p.wait(timeout=30)
        assert rc == 0 and so.read_text() == "", so.read_text() + se.read_text()
        for sig in (signal.SIGHUP, signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(p.pid, sig)
            except ProcessLookupError:
                pass
    else:
        r = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=30)
        assert r.returncode == 0 and r.stdout == "", r.stdout + r.stderr
    import time
    # The reaper detaches the drain (factory-107: perl fork/setsid/fork, no nohup); slow guest VMs can take well over 5s to spawn it, and the
    # file can exist before the line is flushed. Wait (up to 30s) for a complete line, not just the file.
    deadline = time.monotonic() + 30
    while pending and time.monotonic() < deadline:
        if calls.exists() and calls.read_text().endswith("\n"):
            break
        time.sleep(0.1)
    return calls.read_text() if calls.exists() else "", repo, jobs


def _drain_log(jobs):
    log = jobs / "claude-rereview.log"
    return "claude-rereview.log: " + (log.read_text() if log.exists() else "<missing>")


def test_reaper_tick_drains_rereview_queue(tmp_path):
    calls, repo, jobs = _reaper(tmp_path, pending=True)
    assert calls.strip() == f"{repo} -m factory.runner.engine_quota rereview run --jobs-dir {jobs}", _drain_log(jobs)


def test_reaper_drain_survives_no_tty_session_leader_exit(tmp_path):
    # factory-107: drain must still run when the reaper has no controlling TTY, is its own session leader,
    # exits immediately, and its process group is then HUP/TERM/KILLed (the drain sleeps first so it is
    # still alive at teardown time). Also covers nohup failing without a console session (fixture above).
    calls, repo, jobs = _reaper(tmp_path, pending=True, new_session=True, py_delay=1.0)
    assert calls.strip() == f"{repo} -m factory.runner.engine_quota rereview run --jobs-dir {jobs}", _drain_log(jobs)


def test_reaper_tick_no_pending_no_call(tmp_path):
    calls, _, _ = _reaper(tmp_path, pending=False)
    assert calls == ""
