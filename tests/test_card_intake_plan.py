import json
import os
from pathlib import Path

import pytest

from factory.s0 import card_intake_plan


@pytest.fixture(autouse=True)
def _no_live_claude(monkeypatch):
    """Fail loudly on any live claude call attempt in the fixture suite."""
    def _boom(*a, **kw):
        raise AssertionError("live Claude call attempted in fixture tests")
    monkeypatch.setattr(card_intake_plan.subprocess, "run", _boom)
    # Tests that pass no call_fn fall back to _claude_invocation; stub it so the
    # suite never depends on whether `claude` is on PATH (r2-f1).
    monkeypatch.setattr(card_intake_plan, "_claude_invocation", lambda prompt: None)


def _write_flags(tmp_path, value):
    p = tmp_path / "flags.yaml"
    p.write_text(f"card_intake_plan: {value}\nworker_kb: off\n")
    return str(p)


def _setup(tmp_path, flags_value):
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    (tasks / "factory-x.md").write_text("# card\n\n- a bullet\n")
    state = tmp_path / "state"
    (state / "learn").mkdir(parents=True)
    flags = _write_flags(tmp_path, flags_value)
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "docs").mkdir()
    (repo / "docs" / "engine-scope.md").write_text(
        "## Hermes coding launch — learnings\n\n* lesson one\n* lesson two\n"
    )
    return tasks, state, flags, repo


def test_flag_off_no_op(tmp_path):
    tasks, state, flags, repo = _setup(tmp_path, "off")
    line = card_intake_plan.gather_and_log(
        "factory-x", tasks_dir=str(tasks), state_dir=str(state),
        flags_path=flags, repo_root=str(repo),
    )
    assert line is None
    assert not (state / "intake-plan.jsonl").exists()


def test_flag_shadow_and_on_log_same_way(tmp_path):
    for flag in ("shadow", "on"):
        sub = tmp_path / flag
        sub.mkdir()
        tasks, state, flags, repo = _setup(sub, flag)
        line = card_intake_plan.gather_and_log(
            "factory-x", tasks_dir=str(tasks), state_dir=str(state),
            flags_path=flags, repo_root=str(repo),
        )
        assert line is not None
        assert line["flag"] == flag
        assert line["card"] == "factory-x"
        log = (state / "intake-plan.jsonl").read_text().strip().splitlines()
        assert len(log) == 1
        row = json.loads(log[0])
        assert row["flag"] == flag
        assert row["engine_scope_learnings"] == ["lesson one", "lesson two"]
        assert "size_estimate" in row


def test_missing_key_reads_as_on(tmp_path):
    tasks = tmp_path / "tasks"; tasks.mkdir()
    (tasks / "factory-y.md").write_text("# card\n")
    state = tmp_path / "state"; state.mkdir()
    flags = tmp_path / "flags.yaml"
    flags.write_text("worker_kb: off\n")
    repo = tmp_path / "repo"; repo.mkdir()
    (repo / "docs").mkdir()
    (repo / "docs" / "engine-scope.md").write_text("## Hermes coding launch — learnings\n\n* lesson\n")
    line = card_intake_plan.gather_and_log(
        "factory-y", tasks_dir=str(tasks), state_dir=str(state),
        flags_path=str(flags), repo_root=str(repo),
    )
    assert line is not None
    assert line["flag"] == "on"
    assert (state / "intake-plan.jsonl").exists()


def test_bad_value_reads_as_on(tmp_path):
    tasks, state, flags, repo = _setup(tmp_path, "garbage")
    line = card_intake_plan.gather_and_log(
        "factory-x", tasks_dir=str(tasks), state_dir=str(state),
        flags_path=flags, repo_root=str(repo),
    )
    assert line is not None
    assert line["flag"] == "on"


def test_log_appends_and_queue_untouched(tmp_path):
    tasks, state, flags, repo = _setup(tmp_path, "on")
    card_intake_plan.gather_and_log(
        "factory-x", tasks_dir=str(tasks), state_dir=str(state),
        flags_path=flags, repo_root=str(repo),
    )
    card_intake_plan.gather_and_log(
        "factory-x", tasks_dir=str(tasks), state_dir=str(state),
        flags_path=flags, repo_root=str(repo),
    )
    log = (state / "intake-plan.jsonl").read_text().strip().splitlines()
    assert len(log) == 2
    # no inbox/queue mutation
    assert not (tmp_path / "inbox").exists()


def test_lessons_used_today(tmp_path):
    tasks, state, flags, repo = _setup(tmp_path, "on")
    (state / "learn" / "lessons.json").write_text(json.dumps({"lessons": [
        {"id": "lesson-a", "text": "text-a", "status": "approved", "theme": "t",
         "evidence": {"count": 2, "source_cards": ["c1", "c2"]}},
    ]}))
    import datetime
    today = datetime.datetime.now(datetime.timezone.utc).date().isoformat()
    with open(state / "learn" / "decisions.jsonl", "w") as f:
        f.write(json.dumps({
            "row_type": "advice", "card": "factory-x", "lesson_ids": ["lesson-a"],
            "lessons": ["text-a"], "ts": today + "T00:00:00+00:00",
        }) + "\n")
    line = card_intake_plan.gather_and_log(
        "factory-x", tasks_dir=str(tasks), state_dir=str(state),
        flags_path=flags, repo_root=str(repo),
    )
    assert line["lesson_ids"] == ["lesson-a"]
    assert line["lessons"] == ["text-a"]


def test_default_state_layout_uses_learn_dir(tmp_path):
    """Default state_dir is <repo>/state; lessons live in <repo>/state/learn."""
    repo = tmp_path / "repo"
    (repo / "tasks").mkdir(parents=True)
    (repo / "tasks" / "factory-z.md").write_text("# Factory Z\n\n- bullet\n")
    (repo / "state" / "learn").mkdir(parents=True)
    (repo / "state" / "learn" / "lessons.json").write_text(json.dumps({"lessons": [
        {"id": "lesson-a", "text": "text-a", "status": "approved", "theme": "t",
         "evidence": {"count": 2, "source_cards": ["c1", "c2"]}},
    ]}))
    import datetime
    today = datetime.datetime.now(datetime.timezone.utc).date().isoformat()
    with open(repo / "state" / "learn" / "decisions.jsonl", "w") as f:
        f.write(json.dumps({"row_type": "advice", "card": "factory-z",
                            "lesson_ids": ["lesson-a"], "lessons": ["text-a"],
                            "ts": today + "T00:00:00+00:00"}) + "\n")
    flags = tmp_path / "flags.yaml"
    flags.write_text("card_intake_plan: on\nworker_kb: off\n")
    line = card_intake_plan.gather_and_log(
        "factory-z", flags_path=str(flags), repo_root=str(repo),
    )
    assert line is not None
    assert line["lesson_ids"] == ["lesson-a"]
    assert (repo / "state" / "intake-plan.jsonl").exists()


def test_engine_scope_learnings_keep_full_bullet(tmp_path):
    repo = tmp_path / "repo"
    (repo / "docs").mkdir(parents=True)
    (repo / "docs" / "engine-scope.md").write_text(
        "## Hermes coding launch — learnings\n\n"
        "* First bullet title\n"
        "  with a continuation line\n"
        "* Second bullet\n\n"
        "* **agy**: other\n"
    )
    bullets = card_intake_plan._engine_scope_learnings(str(repo))
    assert bullets[0] == "First bullet title with a continuation line"
    assert bullets[1] == "Second bullet"


def test_kb_query_uses_card_title(tmp_path):
    text = "# Factory Title Here\n\n- a bullet\n"
    assert card_intake_plan._kb_query("factory-x", text) == "Factory Title Here"


def test_kb_query_without_heading_skips_blank_lines():
    text = "\n\n  Repo: something useful\nmore\n"
    assert card_intake_plan._kb_query("factory-x", text) == "Repo: something useful"


def test_kb_query_empty_text_falls_back_to_id():
    assert card_intake_plan._kb_query("factory-x", "") == "factory-x"
    assert card_intake_plan._kb_query("factory-x", "\n  \n") == "factory-x"


def test_breakdown_ok_and_split(tmp_path):
    tasks, state, flags, repo = _setup(tmp_path, "on")
    line = card_intake_plan.gather_and_log(
        "factory-x", tasks_dir=str(tasks), state_dir=str(state),
        flags_path=flags, repo_root=str(repo), call_fn=lambda p: "VERDICT: OK\nok\n",
    )
    assert line["breakdown"]["verdict"] == "OK"
    assert not line["breakdown"]["skipped"]

    line = card_intake_plan.gather_and_log(
        "factory-x", tasks_dir=str(tasks), state_dir=str(state),
        flags_path=flags, repo_root=str(repo),
        call_fn=lambda p: "VERDICT: SPLIT\n### factory-x-a\nTitle: a\n",
    )
    assert line["breakdown"]["verdict"] == "SPLIT"
    assert "factory-x-a" in line["breakdown"]["split_plan"]


def test_grill_approve_and_changes(tmp_path):
    tasks, state, flags, repo = _setup(tmp_path, "on")
    line = card_intake_plan.gather_and_log(
        "factory-x", tasks_dir=str(tasks), state_dir=str(state),
        flags_path=flags, repo_root=str(repo), plan="do the thing",
        call_fn=lambda p: "VERDICT: APPROVE\nno challenges\n",
    )
    assert line["grill"]["verdict"] == "APPROVE"

    line = card_intake_plan.gather_and_log(
        "factory-x", tasks_dir=str(tasks), state_dir=str(state),
        flags_path=flags, repo_root=str(repo), plan="do the thing",
        call_fn=lambda p: "VERDICT: CHANGES REQUESTED\n- risk\n",
    )
    assert line["grill"]["verdict"] == "CHANGES REQUESTED"


def test_skip_when_kill_switch_on(tmp_path):
    tasks, state, flags, repo = _setup(tmp_path, "on")
    (tmp_path / "flags.yaml").write_text("card_intake_plan: on\nkill_switch: on\n")
    line = card_intake_plan.gather_and_log(
        "factory-x", tasks_dir=str(tasks), state_dir=str(state),
        flags_path=str(tmp_path / "flags.yaml"), repo_root=str(repo),
        call_fn=lambda p: "VERDICT: OK\n",
    )
    assert line["breakdown"]["skipped"]
    assert "kill switch" in line["breakdown"]["skip_reason"]


def test_skip_when_breaker_open(tmp_path):
    tasks, state, flags, repo = _setup(tmp_path, "on")
    import json as _json
    (state / "engine_health.json").write_text(_json.dumps({"claude": {"state": "open"}}))
    line = card_intake_plan.gather_and_log(
        "factory-x", tasks_dir=str(tasks), state_dir=str(state),
        flags_path=flags, repo_root=str(repo),
        call_fn=lambda p: "VERDICT: OK\n",
    )
    assert line["breakdown"]["skipped"]
    assert line["breakdown"]["skip_reason"] == "claude breaker open"


def test_unparseable_reply_fail_open(tmp_path):
    tasks, state, flags, repo = _setup(tmp_path, "on")
    line = card_intake_plan.gather_and_log(
        "factory-x", tasks_dir=str(tasks), state_dir=str(state),
        flags_path=flags, repo_root=str(repo),
        call_fn=lambda p: "I have no verdict\n",
    )
    assert line["breakdown"]["skipped"]
    assert line["breakdown"]["verdict"] is None


def test_breakdown_missing_reply_fail_open(tmp_path):
    tasks, state, flags, repo = _setup(tmp_path, "on")
    line = card_intake_plan.gather_and_log(
        "factory-x", tasks_dir=str(tasks), state_dir=str(state),
        flags_path=flags, repo_root=str(repo), call_fn=lambda p: None,
    )
    assert line["breakdown"]["skipped"]
    assert line["breakdown"]["verdict"] is None


def test_breakdown_split_without_children_is_unparseable(tmp_path):
    tasks, state, flags, repo = _setup(tmp_path, "on")
    line = card_intake_plan.gather_and_log(
        "factory-x", tasks_dir=str(tasks), state_dir=str(state),
        flags_path=flags, repo_root=str(repo), call_fn=lambda p: "VERDICT: SPLIT\n",
    )
    assert line["breakdown"]["skipped"]
    assert line["breakdown"]["verdict"] is None


def test_kill_switch_and_breaker_skip_grill_and_no_call(tmp_path):
    calls = []
    def fake(p):
        calls.append(p)
        return "VERDICT: OK\n"
    tasks, state, flags, repo = _setup(tmp_path, "on")
    (tmp_path / "flags.yaml").write_text("card_intake_plan: on\nkill_switch: on\n")
    line = card_intake_plan.gather_and_log(
        "factory-x", tasks_dir=str(tasks), state_dir=str(state),
        flags_path=str(tmp_path / "flags.yaml"), repo_root=str(repo),
        plan="do the thing", call_fn=fake,
    )
    assert line["breakdown"]["skipped"]
    assert line["grill"]["skipped"]
    assert line["grill"]["verdict"] is None
    assert calls == []

    import json as _json
    (state / "engine_health.json").write_text(_json.dumps({"claude": {"state": "open"}}))
    (tmp_path / "flags.yaml").write_text("card_intake_plan: on\nkill_switch: off\n")
    line = card_intake_plan.gather_and_log(
        "factory-x", tasks_dir=str(tasks), state_dir=str(state),
        flags_path=str(tmp_path / "flags.yaml"), repo_root=str(repo),
        plan="do the thing", call_fn=fake,
    )
    assert line["breakdown"]["skipped"]
    assert line["grill"]["skipped"]
    assert line["breakdown"]["skip_reason"] == "claude breaker open"
    assert line["grill"]["skip_reason"] == "claude breaker open"
    assert calls == []


def test_unparseable_grill_reply_fail_open(tmp_path):
    tasks, state, flags, repo = _setup(tmp_path, "on")
    line = card_intake_plan.gather_and_log(
        "factory-x", tasks_dir=str(tasks), state_dir=str(state),
        flags_path=flags, repo_root=str(repo), plan="do the thing",
        call_fn=lambda p: "no verdict here\n",
    )
    assert line["grill"]["skipped"]
    assert line["grill"]["verdict"] is None
    assert "no parseable VERDICT" in line["grill"]["skip_reason"]


def test_default_caller_is_stubbed_without_call_fn(tmp_path):
    """No call_fn -> default caller; the autouse stub keeps it offline anywhere."""
    tasks, state, flags, repo = _setup(tmp_path, "on")
    line = card_intake_plan.gather_and_log(
        "factory-x", tasks_dir=str(tasks), state_dir=str(state),
        flags_path=flags, repo_root=str(repo),
    )
    assert line["breakdown"]["skipped"]
    assert line["breakdown"]["verdict"] is None
    assert "caller missing" in line["breakdown"]["skip_reason"]
