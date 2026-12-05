"""t-ref: hermes watchdog-timeout reviews partial work and splits onto hermes sub-cards.

Never queues a Claude coding round when the flag is on (default). No real Claude CLI.
"""
import subprocess
from pathlib import Path

import pytest

from factory.inbox.processor import load_queue
from factory.runner import coder_fallback, timeout_split

PARENT = "factory-127-vm-on-demand-guest-gate"

SPLIT_PLAN = f"""
VERDICT: SPLIT

### {PARENT}-a
Title: Host helper to start the VM on demand
Order: 1
Depends on: none
Scope:
- Add factory/vm_ondemand.py ensure-up
- Wire the lease file
Tests:
- Fake tart: stopped VM launches once

### {PARENT}-b
Title: Idle-stop and docs
Order: 2
Depends on: {PARENT}-a
Scope:
- idle-stop report-only path
- Docs for on-demand VM
Tests:
- idle-stop never SIGKILL
"""

DONE_PLAN = "VERDICT: DONE\nNothing left; the commits already cover the card.\n"


def _parent_text():
    return (
        f"# {PARENT} — start the offline factory VM on demand\n"
        "Repo: local-llm-software-factory. Data class: O. "
        "Engine allowlist: strands, hermes, agy, claude. Reviewer: claude. Base: main. Round cap: 3.\n"
        "Engine: hermes (fallback: claude).\n"
        "Depends: none.\n"
        "Never force-push. Never touch ~/.hermes/config.yaml. Do not modify the MLX server on :8000.\n"
        "\n## Scope\n- Too much work for one watchdog window\n"
    )


@pytest.fixture
def env(tmp_path):
    tasks, jobs, inbox, flags, wt = (tmp_path / n for n in ("tasks", "jobs", "inbox", "flags", "wt"))
    for p in (tasks, jobs, inbox, flags, wt):
        p.mkdir()
    (inbox / "state").mkdir()
    (inbox / "state" / "queue.json").write_text('{"cards": [], "updated": "2026-12-01 00:00:00"}\n')
    (flags / "factory-flags.yaml").write_text("hermes_timeout_split: on\nengine: hermes\n")
    (tasks / f"{PARENT}.md").write_text(_parent_text())
    (jobs / f"{PARENT}.r1.log").write_text("ENGINE START engine=hermes\nWATCHDOG timeout 3480s\n")
    (wt / "README").write_text("worktree\n")
    return {
        "tasks": str(tasks), "jobs": str(jobs), "inbox": str(inbox),
        "flags": str(flags / "factory-flags.yaml"), "worktree": str(wt),
        "scripts": str(tmp_path / "scripts"),
        "learn": str(tmp_path / "learn"),
    }


def test_should_split_only_for_hermes_timeout_or_stall(env):
    assert timeout_split.should_split("hermes", "timeout", env["flags"]) is True
    assert timeout_split.should_split("hermes", "stalled", env["flags"]) is True
    assert timeout_split.should_split("claude", "timeout", env["flags"]) is False
    assert timeout_split.should_split("claude", "stalled", env["flags"]) is False
    assert timeout_split.should_split("strands", "timeout", env["flags"]) is False
    assert timeout_split.should_split("strands", "stalled", env["flags"]) is False


def test_flag_off_disables_split(tmp_path):
    flags = tmp_path / "flags.yaml"
    flags.write_text("hermes_timeout_split: off\n")
    assert timeout_split.should_split("hermes", "timeout", str(flags)) is False
    assert timeout_split.should_split("hermes", "stalled", str(flags)) is False


def test_flag_missing_defaults_on(tmp_path):
    flags = tmp_path / "flags.yaml"
    flags.write_text("engine: hermes\n")
    assert timeout_split.should_split("hermes", "timeout", str(flags)) is True


def test_parse_subcards_order_and_depends():
    subs = timeout_split.parse_subcards(SPLIT_PLAN, PARENT)
    assert [s.card_id for s in subs] == [f"{PARENT}-a", f"{PARENT}-b"]
    assert subs[0].title.startswith("Host helper")
    assert subs[0].depends == []
    assert subs[1].depends == [f"{PARENT}-a"]
    assert "Add factory/vm_ondemand.py ensure-up" in subs[0].scope
    assert "idle-stop never SIGKILL" in subs[1].tests


def test_apply_writes_subcards_holds_parent_queues_hermes(env):
    result = timeout_split.apply(
        card=PARENT, rnd=1, status="aborted watchdog-timeout",
        tasks_dir=env["tasks"], jobs_dir=env["jobs"], worktree=env["worktree"],
        inbox_dir=env["inbox"], flags_path=env["flags"],
        claude_fn=lambda prompt: SPLIT_PLAN,
    )
    assert result.ok is True
    assert result.verdict == "SPLIT"
    assert result.written == [f"{PARENT}-a", f"{PARENT}-b"]
    a = Path(env["tasks"], f"{PARENT}-a.md").read_text()
    b = Path(env["tasks"], f"{PARENT}-b.md").read_text()
    assert "Engine: hermes (fallback: claude)." in a
    assert "Engine: hermes (fallback: claude)." in b
    assert "Do not hand coding to Claude; stay on engine hermes." not in a
    assert "Never touch ~/.hermes/config.yaml" in a
    assert Path(env["tasks"], f"{PARENT}.hold").exists()
    queue = load_queue(env["inbox"])
    ids = [e["card"] for e in queue]
    assert ids[:2] == [f"{PARENT}-a", f"{PARENT}-b"]
    assert queue[0]["order"] == "sequential"
    assert queue[1]["after"] == f"{PARENT}-a"
    assert PARENT not in ids  # parent held and dropped from the queue
    assert result.proposal_path and Path(result.proposal_path).is_file()


def test_apply_done_holds_parent_and_does_not_queue(env):
    result = timeout_split.apply(
        card=PARENT, rnd=1, status="aborted watchdog-timeout",
        tasks_dir=env["tasks"], jobs_dir=env["jobs"],
        inbox_dir=env["inbox"], flags_path=env["flags"],
        claude_fn=lambda prompt: DONE_PLAN,
    )
    assert result.ok is False
    assert result.verdict == "DONE"
    assert not list(Path(env["tasks"]).glob(f"{PARENT}-*.md"))
    assert Path(env["tasks"], f"{PARENT}.hold").exists()
    assert load_queue(env["inbox"]) == []


def test_apply_unavailable_review_does_not_queue_claude(env):
    result = timeout_split.apply(
        card=PARENT, rnd=1, status="aborted watchdog-timeout",
        tasks_dir=env["tasks"], jobs_dir=env["jobs"],
        inbox_dir=env["inbox"], flags_path=env["flags"],
        claude_fn=lambda prompt: None,
    )
    assert result.ok is False
    assert "unavailable" in result.reason
    assert load_queue(env["inbox"]) == []
    assert not Path(env["tasks"], f"{PARENT}-a.md").exists()


def test_render_subcard_uses_hermes_with_claude_fallback():
    sub = timeout_split.SubCard(card_id=f"{PARENT}-a", title="Helper", order=1, scope=["one"])
    text = timeout_split.render_subcard(sub, PARENT, _parent_text(), 1, "review")
    assert "Engine: hermes (fallback: claude).\n" in text
    assert "Split from" in text
    assert "Base: main." in text


def _decide(env, engine="hermes", status="aborted watchdog-timeout", flags_path=None):
    Path(env["scripts"]).mkdir(exist_ok=True)
    Path(env["learn"]).mkdir(exist_ok=True)
    return coder_fallback.decide(
        card=PARENT, round=1, engine=engine, status=status,
        jobs_dir=env["jobs"], tasks_dir=env["tasks"], scripts_dir=env["scripts"],
        active_crons=set(), agent_running=lambda: False,
        state_dir=env["learn"], flags_path=flags_path or env["flags"],
    )


def test_coder_fallback_hermes_timeout_is_timeout_split_not_claude(env):
    d = _decide(env)
    assert d.action == "timeout-split"
    assert d.to_engine == ""
    assert d.failure == "timeout"
    assert "splits into sub-cards queued on hermes" in d.reason
    assert "claude" not in d.reason.lower() or "Claude reviews" in d.reason


def test_coder_fallback_flag_off_keeps_claude_engine_line_fallback(env):
    Path(env["flags"]).write_text("hermes_timeout_split: off\nengine: hermes\n")
    # Need the Engine-line fallback in the task (already in parent text).
    d = _decide(env)
    assert d.action == "queue"
    assert d.to_engine == "claude"
    assert "Engine line fallback" in d.reason or "fallback: claude" in d.reason.lower() or "claude" in d.reason.lower()


def test_coder_fallback_flag_off_stalled_keeps_claude_engine_line_fallback(env):
    Path(env["flags"]).write_text("hermes_timeout_split: off\nengine: hermes\n")
    d = _decide(env, status="aborted stalled")
    assert d.action != "timeout-split"
    assert d.action == "queue"
    assert d.to_engine == "claude"


def test_coder_fallback_apply_timeout_split_does_not_create_claude_wrapper(env, monkeypatch):
    Path(env["scripts"]).mkdir(exist_ok=True)
    Path(env["learn"]).mkdir(exist_ok=True)
    # apply() derives inbox_dir as sibling of jobs_dir
    inbox = Path(env["jobs"]).parent / "inbox"
    # env already has inbox under tmp_path/inbox, jobs under tmp_path/jobs — siblings. Good.
    d = _decide(env)
    assert d.action == "timeout-split"
    calls = []

    def runner(cmd):
        calls.append(cmd)
        return 0

    monkeypatch.setattr(timeout_split, "apply", lambda **kw: timeout_split.SplitResult(
        ok=True, reason="split ok", written=[f"{PARENT}-a"], proposal_path="x",
    ))
    queued = coder_fallback.apply(
        d, env["jobs"], env["scripts"], runner=runner,
        state_dir=env["learn"], tasks_dir=env["tasks"],
        worktree=env["worktree"], flags_path=env["flags"],
    )
    assert queued is True
    assert not any(c[:3] == ["hermes", "cron", "create"] for c in calls)


def test_collect_partial_work_uses_runner_and_log(env):
    def runner(cmd, cwd):
        if cmd[:2] == ["git", "log"]:
            return 0, "abc1234 feat"
        if cmd[:3] == ["git", "diff", "--stat"]:
            return 0, "file.py | 2 ++"
        if cmd[:3] == ["git", "diff", "--name-only"]:
            return 0, "file.py"
        if cmd[:2] == ["git", "status"]:
            return 0, ""
        return 1, "unexpected"

    blob = timeout_split.collect_partial_work(
        env["worktree"], env["jobs"], PARENT, 1, runner=runner,
    )
    assert "abc1234 feat" in blob
    assert "file.py" in blob
    assert "WATCHDOG timeout" in blob


def test_should_split_accepts_timeout_quota_and_oom_suffixes(env):
    assert timeout_split.should_split("hermes", "timeout (quota)", env["flags"]) is True
    assert timeout_split.should_split("hermes", "timeout (oom)", env["flags"]) is True
    assert timeout_split.should_split("hermes", "stalled (oom)", env["flags"]) is True
    assert timeout_split.failure_kind("timeout (quota)") == "timeout"
    assert timeout_split.failure_kind("stalled (oom)") == "stalled"


def test_coder_fallback_hermes_stalled_is_timeout_split_not_claude(env):
    d = _decide(env, status="aborted stalled")
    assert d.action == "timeout-split"
    assert d.to_engine == ""
    assert d.failure == "stalled"
    assert "splits" in d.reason


def test_coder_fallback_timeout_quota_suffix_still_splits(env):
    # classify_failure can add " (quota)" from a log-tail false positive; must not
    # fall through to the Engine-line Claude coder.
    Path(env["jobs"], f"{PARENT}.r1.log").write_text(
        "ENGINE START engine=hermes\nquota exceeded in a test name\n"
    )
    d = _decide(env, status="aborted watchdog-timeout")
    assert d.action == "timeout-split"
    assert d.to_engine == ""
    assert d.failure.startswith("timeout")


def test_coder_fallback_plain_hermes_engine_line_still_splits(env):
    Path(env["tasks"], f"{PARENT}.md").write_text(
        f"# {PARENT}\nData class: O. Engine allowlist: hermes, claude. Engine: hermes.\n"
    )
    d = _decide(env)
    assert d.action == "timeout-split"
    assert d.to_engine == ""


def test_valid_subcard_id_rejects_paths_and_parent():
    assert timeout_split.valid_subcard_id(PARENT, f"{PARENT}-a") is True
    assert timeout_split.valid_subcard_id(PARENT, PARENT) is False
    assert timeout_split.valid_subcard_id(PARENT, f"../inbox/{PARENT}-a") is False
    assert timeout_split.valid_subcard_id(PARENT, f"{PARENT}/x") is False
    assert timeout_split.valid_subcard_id(PARENT, "unrelated-a") is False


def test_apply_refuses_parent_id_and_path_traversal(env):
    bad = f"VERDICT: SPLIT\n\n### {PARENT}\nTitle: overwrite parent\nOrder: 1\nDepends on: none\nScope:\n- x\nTests:\n- y\n"
    result = timeout_split.apply(
        card=PARENT, rnd=1, status="aborted watchdog-timeout",
        tasks_dir=env["tasks"], jobs_dir=env["jobs"],
        inbox_dir=env["inbox"], flags_path=env["flags"],
        claude_fn=lambda prompt: bad,
    )
    assert result.ok is False
    assert "unsafe" in result.reason or "safe id" in result.reason
    assert Path(env["tasks"], f"{PARENT}.hold").exists()
    # parent card text is unchanged
    assert "overwrite parent" not in Path(env["tasks"], f"{PARENT}.md").read_text()


def test_apply_unavailable_holds_parent(env):
    result = timeout_split.apply(
        card=PARENT, rnd=1, status="aborted watchdog-timeout",
        tasks_dir=env["tasks"], jobs_dir=env["jobs"],
        inbox_dir=env["inbox"], flags_path=env["flags"],
        claude_fn=lambda prompt: None,
    )
    assert result.ok is False
    assert Path(env["tasks"], f"{PARENT}.hold").exists()


def test_header_bits_skips_parent_engine_line_and_sets_fallback():
    parent = (
        f"# {PARENT}\n"
        "Repo: local-llm-software-factory. Also Engine: hermes (fallback: agy) in a note.\n"
        "Never force-push.\n"
    )
    sub = timeout_split.SubCard(card_id=f"{PARENT}-a", title="X", order=1, scope=["one"])
    text = timeout_split.render_subcard(sub, PARENT, parent, 1, "review")
    assert "Engine: hermes (fallback: claude).\n" in text
    assert "Also Engine:" not in text
    assert "Never force-push." in text


class _Proc:
    def __init__(self, rc=0, stdout="", stderr=""):
        self.returncode = rc
        self.stdout = stdout
        self.stderr = stderr


def test_call_claude_cli_uses_native_stdout_when_ok(tmp_path):
    calls = []

    def run(prompt, env):
        calls.append(env)
        return _Proc(0, stdout="VERDICT: DONE\n")

    out = timeout_split.call_claude_cli("review this", run_fn=run, token_file=str(tmp_path / "missing"))
    assert out == "VERDICT: DONE\n"
    assert calls == [None]


def test_call_claude_cli_retries_with_tokenfile_on_auth_failure(tmp_path):
    token = tmp_path / "claude-token"
    token.write_text("secret-oauth-tok\n")
    calls = []

    def run(prompt, env):
        calls.append(env)
        if env is None:
            return _Proc(1, stdout="", stderr="Failed to authenticate: OAuth session expired and could not be refreshed")
        assert env.get("CLAUDE_CODE_OAUTH_TOKEN") == "secret-oauth-tok"
        return _Proc(0, stdout="VERDICT: SPLIT\n")

    out = timeout_split.call_claude_cli("review this", run_fn=run, token_file=str(token))
    assert out == "VERDICT: SPLIT\n"
    assert len(calls) == 2
    assert calls[0] is None
    assert calls[1] is not None


def test_call_claude_cli_no_retry_on_quota_or_timeout(tmp_path):
    token = tmp_path / "claude-token"
    token.write_text("secret-oauth-tok\n")
    calls = []

    def run(prompt, env):
        calls.append(env)
        return _Proc(1, stderr="You've hit your usage limit. Please try again later.")

    assert timeout_split.call_claude_cli("review this", run_fn=run, token_file=str(token)) is None
    assert calls == [None]

    def boom(prompt, env):
        raise subprocess.TimeoutExpired(cmd=["claude"], timeout=1)

    assert timeout_split.call_claude_cli("review this", run_fn=boom, token_file=str(token)) is None


def test_call_claude_cli_auth_failure_without_token_returns_none(tmp_path):
    def run(prompt, env):
        return _Proc(1, stderr="not logged in")

    assert timeout_split.call_claude_cli("review this", run_fn=run, token_file=str(tmp_path / "missing")) is None


def test_claude_token_file_honors_env_override(monkeypatch, tmp_path):
    path = tmp_path / "custom-token"
    monkeypatch.setenv("FACTORY_CLAUDE_TOKEN_FILE", str(path))
    assert timeout_split.claude_token_file() == str(path)


def test_read_claude_token_strips_internal_whitespace(tmp_path):
    path = tmp_path / "claude-token"
    path.write_text("secret-o\nauth-tok\n")
    assert timeout_split.read_claude_token(str(path)) == "secret-oauth-tok"


def test_call_claude_cli_retries_when_native_exits_zero_with_auth_text(tmp_path):
    token = tmp_path / "claude-token"
    token.write_text("secret-o\nauth-tok\n")
    calls = []

    def run(prompt, env):
        calls.append(env)
        if env is None:
            return _Proc(0, stdout="Failed to authenticate: OAuth session expired and could not be refreshed\n")
        assert env.get("CLAUDE_CODE_OAUTH_TOKEN") == "secret-oauth-tok"
        return _Proc(0, stdout="VERDICT: SPLIT\n")

    out = timeout_split.call_claude_cli("review this", run_fn=run, token_file=str(token))
    assert out == "VERDICT: SPLIT\n"
    assert len(calls) == 2
    assert calls[0] is None
