"""Two-level lessons (lesson_levels sub-setting of learning_loop): store, capture, merge,
prune, injection, artifact, metrics. Fixture dirs under tmp_path only."""
import json
import os
from pathlib import Path
from datetime import datetime, timedelta, timezone

import pytest

from factory.learn import lesson_levels as ll
from factory.metrics import factory_lessons_view
from factory.runner.hooks import main
from test_factory_58_metrics import T0, world  # noqa: F401 - fixture reuse

TARGET = "local-llm-software-factory"
NOW = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)

REVIEW_CR = """## Review
VERDICT: CHANGES_REQUESTED

1. **MAJOR**: factory/learn/advisor.py reads the jobs dir twice per call; cache the parse in one place.
2. **MAJOR**: Write a clear commit message for each logical change rather than one squashed commit.
3. **MINOR**: typo in a docstring.
4. **BLOCKING**: Tests write into real state instead of tmp_path.
"""

THEME_LESSON = {"id": "lesson-tests-writing-into-real-state",
                "text": "Do not write tests into real state; always use isolated temporary directories (tmp_path).",
                "theme": "tests writing into real state",
                "evidence": {"count": 3, "source_cards": ["c-a", "c-b", "c-c"]}, "status": "approved"}


@pytest.fixture
def env(tmp_path_factory, monkeypatch):
    tmp_path = tmp_path_factory.mktemp("ll")
    targets = tmp_path / "targets.yaml"
    targets.write_text(
        "default: local-llm-software-factory\nworktree_root: /tmp/wt\ntargets:\n"
        "  local-llm-software-factory:\n    path: /tmp/r1\n    gh: owner/local-llm-software-factory\n"
        "    base: main\n    test_command: pytest -q tests\n"
        "  other-app:\n    path: /tmp/r2\n    gh: owner/other-app\n    base: main\n    test_command: npx vitest run\n")
    monkeypatch.setenv("FACTORY_TARGETS_CONFIG", str(targets))
    handoffs = tmp_path / "handoffs"
    d = {k: handoffs / k for k in ("jobs", "tasks", "reports")}
    for p in d.values():
        p.mkdir(parents=True)
    (handoffs / "inbox" / "processed").mkdir(parents=True)
    d["inbox"] = handoffs / "inbox"
    d["state"] = tmp_path / "state" / "learn"
    d["state"].mkdir(parents=True)
    d["targets"] = targets
    d["flags_on"] = tmp_path / "flags-on.yaml"
    d["flags_on"].write_text("learning_loop: on\nlesson_levels: on\nlesson_auto_approve: off\n")
    d["flags_off"] = tmp_path / "flags-off.yaml"
    d["flags_off"].write_text("learning_loop: on\nlesson_auto_approve: off\n")
    return d


def _task(env, card, repo=TARGET, extra=""):
    head = f"Repo: {repo}. Data class: O.\n" if repo else ""
    (env["tasks"] / f"{card}.md").write_text(f"# {card} — test card\n{head}\nDo the thing.\n{extra}")


def _hook(env, phase, card, flags, rnd=1, *extra):
    return main([phase, "--card", card, "--round", str(rnd), "--flags-path", str(flags),
                 "--jobs-dir", str(env["jobs"]), "--tasks-dir", str(env["tasks"]),
                 "--state-dir", str(env["state"]), *extra])


def _store(path):
    return json.loads(path.read_text())["lessons"] if path.exists() else []


def _write_store(path, lessons):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"lessons": lessons}))


# (a) flag off ────────────────────────────────────────────────────────────

def test_flag_off_keeps_todays_behaviour(env, capsys):
    _task(env, "c-off")
    (env["jobs"] / "c-off.r1.review.md").write_text(REVIEW_CR)
    (env["jobs"] / "c-off.r1.status").write_text("aborted stalled engine=hermes")
    _write_store(env["state"] / "lessons.json", [dict(THEME_LESSON)])

    assert _hook(env, "capture-lessons", "c-off", env["flags_off"]) == 0
    assert capsys.readouterr().out == ""
    assert _hook(env, "record-outcome", "c-off", env["flags_off"]) == 0
    assert _hook(env, "advise", "c-off", env["flags_off"]) == 0
    adv = json.loads(capsys.readouterr().out)
    assert adv["prompt_addition"] == "## Lessons from past cards\n- " + THEME_LESSON["text"]

    lessons = _store(env["state"] / "lessons.json")
    assert all(set(l) == {"id", "text", "theme", "evidence", "status"} for l in lessons)
    assert not (env["state"] / "projects").exists()
    assert not list(env["jobs"].glob("*.lessons.json"))
    rows = [json.loads(x) for x in (env["state"] / "decisions.jsonl").read_text().splitlines()]
    assert "lesson_levels" not in [k for r in rows for k in r]
    block = factory_lessons_view.build(str(env["state"]), str(env["jobs"]))
    assert block["used"] is None and block["repeat_mistakes"] is None


def test_lesson_levels_is_noop_when_learning_loop_off(env, tmp_path):
    flags = tmp_path / "f.yaml"
    flags.write_text("learning_loop: off\nlesson_levels: on\n")
    assert not ll.is_on(str(flags))
    assert ll.is_on(str(env["flags_on"]))
    assert not ll.is_on(str(env["flags_off"]))  # missing key reads as off


# (b) review findings ─────────────────────────────────────────────────────

def test_changes_requested_major_finding_becomes_proposed_lesson_at_right_level(env):
    _task(env, "c-rev")
    (env["jobs"] / "c-rev.r1.review.md").write_text(REVIEW_CR)
    assert _hook(env, "capture-lessons", "c-rev", env["flags_on"]) == 0

    project = _store(env["state"] / "projects" / TARGET / "lessons.json")
    glob_ = _store(env["state"] / "lessons.json")
    assert [l["level"] for l in project] == ["project"]
    assert "advisor.py" in project[0]["text"] and project[0]["target"] == TARGET
    assert project[0]["status"] == "proposed" and project[0]["source"] == "c-rev r1"
    assert project[0]["source_kind"] == "review"
    texts = [l["text"] for l in glob_]
    assert any("commit message" in t for t in texts)
    assert all(l["level"] == "global" and l["status"] == "proposed" for l in glob_)
    # MINOR and known-theme findings are not captured as new lessons
    assert not any("typo" in t or "tmp_path" in t for t in texts + [l["text"] for l in project])
    for l in project + glob_:
        assert {"id", "text", "level", "source_kind", "source", "evidence", "status",
                "created", "updated", "last_used"} <= set(l)


def test_approved_review_is_not_captured(env):
    _task(env, "c-ok")
    (env["jobs"] / "c-ok.r1.review.md").write_text(REVIEW_CR.replace("CHANGES_REQUESTED", "APPROVE"))
    ll.capture("c-ok", 1, str(env["jobs"]), str(env["tasks"]), str(env["state"]), now=NOW)
    assert _store(env["state"] / "lessons.json") == []


# (c) aborted / failed causes ──────────────────────────────────────────────

@pytest.mark.parametrize("status,cause", [
    ("aborted oom-resumable engine=hermes", "oom"),
    ("aborted stalled engine=hermes", "stall"),
    ("aborted watchdog-timeout", "stall"),
    ("failed empty round engine=hermes (no commits)", "empty_round"),
    ("done engine=hermes tests=1 guest=skip verdict=CHANGES_REQUESTED", "test_failure"),
])
def test_abort_cause_is_captured(env, status, cause):
    _task(env, "c-ab")
    (env["jobs"] / "c-ab.r2.status").write_text(status)
    res = ll.capture("c-ab", 2, str(env["jobs"]), str(env["tasks"]), str(env["state"]), now=NOW)
    [lesson] = _store(env["state"] / "lessons.json")
    assert lesson["cause"] == cause and lesson["level"] == "global" and lesson["status"] == "proposed"
    assert lesson["source_kind"] == "abort" and lesson["source"] == "c-ab r2"
    assert res["captured"][0]["change"] == "added"


def test_clean_done_status_captures_nothing(env):
    _task(env, "c-done")
    (env["jobs"] / "c-done.r1.status").write_text("done engine=hermes tests=0 guest=skip verdict=APPROVE")
    ll.capture("c-done", 1, str(env["jobs"]), str(env["tasks"]), str(env["state"]), now=NOW)
    assert _store(env["state"] / "lessons.json") == []


# (d) fix notes and human notes ───────────────────────────────────────────

def test_fix_rule_and_lesson_notes_are_captured(env):
    card = "factory-t-note"  # inbox decision files only accept factory-* card ids
    _task(env, card, extra="Fix/rule: Rebase onto main before the second fix round to avoid stale conflicts.\n")
    (env["reports"] / f"{card}-taskfree.md").write_text(
        f"Report for {card}\n- lesson: Check the inbox queue state after every release before reporting it.\n")
    (env["reports"] / f"{card}book.md").write_text("lesson: Unrelated card note that must not be captured.\n")
    (env["inbox"] / "processed" / "rel.yaml").write_text(
        f'release: [{card}]\nnote: "lesson: Keep held cards held when releasing a batch of cards."\n')
    (env["inbox"] / "processed" / "plain.yaml").write_text(f'release: [{card}]\nnote: "release after the merge"\n')

    ll.capture(card, 1, str(env["jobs"]), str(env["tasks"]), str(env["state"]), now=NOW)
    lessons = _store(env["state"] / "lessons.json")
    by_kind = {l["source_kind"]: l["text"] for l in lessons}
    assert "Rebase onto main" in by_kind["fix_note"]
    kinds = sorted(l["source_kind"] for l in lessons)
    assert kinds == ["fix_note", "human_note", "human_note"]
    texts = " ".join(l["text"] for l in lessons)
    assert "inbox queue state" in texts and "held cards held" in texts
    assert "Unrelated" not in texts and "release after" not in texts

    # Re-reading the same notes in a later round is not new evidence.
    ll.capture(card, 2, str(env["jobs"]), str(env["tasks"]), str(env["state"]), now=NOW)
    assert all(l["evidence"]["count"] == 1 for l in _store(env["state"] / "lessons.json"))


# (e) merge and prune ─────────────────────────────────────────────────────

def test_similar_lessons_merge_and_stale_ones_retire(env):
    for card in ("c-m1", "c-m2"):
        _task(env, card)
        (env["jobs"] / f"{card}.r1.status").write_text("aborted stalled engine=hermes")
    ll.capture("c-m1", 1, str(env["jobs"]), str(env["tasks"]), str(env["state"]), now=NOW)
    ll.capture("c-m2", 1, str(env["jobs"]), str(env["tasks"]), str(env["state"]), now=NOW)
    [lesson] = _store(env["state"] / "lessons.json")
    assert lesson["sources"] == ["c-m1 r1", "c-m2 r1"]
    assert lesson["evidence"] == {"count": 2, "source_cards": ["c-m1", "c-m2"]}

    # Two near-identical stored lessons merge into one; combined sources; approved wins.
    old = (NOW - timedelta(days=5)).isoformat()
    a = {"id": "lg-a", "text": "Run the full test suite before pushing a fix round.", "level": "global",
         "sources": ["x r1"], "status": "proposed", "created": old, "updated": old}
    b = {"id": "lg-b", "text": "Run the full test suite before pushing any fix round.", "level": "global",
         "sources": ["y r2"], "status": "approved", "created": old, "updated": old}
    stale_ts = (NOW - timedelta(days=90)).isoformat()
    stale = {"id": "lg-s", "text": "An old lesson nobody used in months.", "level": "global",
             "sources": ["z r1"], "status": "approved", "created": stale_ts, "updated": stale_ts,
             "last_used": stale_ts}
    _write_store(env["state"] / "lessons.json", [a, b, stale, dict(THEME_LESSON)])
    _task(env, "c-m3")
    ll.capture("c-m3", 1, str(env["jobs"]), str(env["tasks"]), str(env["state"]), now=NOW)
    lessons = {l["id"]: l for l in _store(env["state"] / "lessons.json")}
    assert "lg-b" not in lessons
    assert lessons["lg-a"]["sources"] == ["x r1", "y r2"] and lessons["lg-a"]["status"] == "approved"
    assert lessons["lg-s"]["status"] == "retired"
    # A lesson written before two-level lessons gets a timestamp instead of retiring at once.
    assert lessons[THEME_LESSON["id"]]["status"] == "approved" and lessons[THEME_LESSON["id"]]["updated"]
    log = (env["state"] / "lesson-status.log").read_text()
    assert "stale" in log and "merged similar lesson lg-b" in log


def test_stale_window_comes_from_config(env, tmp_path):
    cfg = tmp_path / "ll.yaml"
    cfg.write_text("stale_days: 10\ntoken_budget: 99999\n")
    conf = ll.load_config(str(cfg))
    assert conf["stale_days"] == 10 and conf["token_budget"] == 600  # out-of-range -> default
    ts = (NOW - timedelta(days=11)).isoformat()
    lessons = [{"id": "x", "text": "t", "status": "proposed", "updated": ts}]
    assert ll.prune_stale(lessons, NOW, conf["stale_days"])[0]["new_status"] == "retired"
    assert ll.load_config()["stale_days"] == 60 and ll.load_config()["token_budget"] == 600


# (f) injection, budget and artifact ──────────────────────────────────────

def _approved_stores(env, n_global=3):
    ts = NOW.isoformat()
    proj = [{"id": "lp-1", "text": "Run pytest -q tests from the repo root for this repo.", "level": "project",
             "target": TARGET, "status": "approved", "evidence": {"count": 2, "source_cards": ["a", "b"]},
             "created": ts, "updated": ts, "last_used": None},
            {"id": "lp-2", "text": "Proposed lessons are never injected into prompts.", "level": "project",
             "target": TARGET, "status": "proposed", "created": ts, "updated": ts}]
    glob_ = [dict(THEME_LESSON)] + [
        {"id": f"lg-{i}", "text": f"General way of working rule number {i} with several extra words here.",
         "level": "global", "status": "approved", "evidence": {"count": 1, "source_cards": ["a"]},
         "created": ts, "updated": ts} for i in range(n_global)]
    _write_store(env["state"] / "projects" / TARGET / "lessons.json", proj)
    _write_store(env["state"] / "lessons.json", glob_)


def test_injection_lists_project_then_global_and_logs_ids(env, capsys):
    _task(env, "c-inj")
    _approved_stores(env)
    assert _hook(env, "advise", "c-inj", env["flags_on"], 3) == 0
    adv = json.loads(capsys.readouterr().out)
    prompt = adv["prompt_addition"]
    assert prompt.startswith(f"## Lessons for {TARGET}\n- Run pytest")
    assert "\n## General lessons\n" in prompt and "Lessons from past cards" not in prompt
    assert "Proposed lessons" not in prompt
    assert ll.estimate_tokens(prompt) <= 600

    art = json.loads((env["jobs"] / "c-inj.r3.lessons.json").read_text())
    assert art["mode"] == "two-level" and art["target"] == TARGET and art["round"] == 3
    assert art["budget_tokens"] == 600 and art["token_count"] == ll.estimate_tokens(prompt)
    assert art["lessons"][0] == {"id": "lp-1", "level": "project", "tokens": art["lessons"][0]["tokens"]}
    assert {x["level"] for x in art["lessons"]} == {"project", "global"}
    row = [json.loads(x) for x in (env["state"] / "decisions.jsonl").read_text().splitlines()][-1]
    assert row["lesson_ids"] == [x["id"] for x in art["lessons"]]
    assert row["lesson_levels"]["lp-1"] == "project" and row["target"] == TARGET
    assert _store(env["state"] / "projects" / TARGET / "lessons.json")[0]["last_used"]


def test_injection_never_exceeds_budget(env):
    _task(env, "c-b")
    _approved_stores(env, n_global=12)
    for budget in (40, 60, 120, 600):
        sel = ll.select_for_prompt("c-b", str(env["state"]), str(env["tasks"]), budget=budget)
        assert sel.token_count <= budget and ll.estimate_tokens(sel.prompt) == sel.token_count
    small = ll.select_for_prompt("c-b", str(env["state"]), str(env["tasks"]), budget=60)
    big = ll.select_for_prompt("c-b", str(env["state"]), str(env["tasks"]), budget=600)
    assert len(small.lessons) < len(big.lessons) <= 8


# (g) unlisted or missing Repo ─────────────────────────────────────────────

def test_unlisted_repo_gets_its_own_project_store(env):
    """A target repo that is not in config/targets.yaml still gets state/learn/projects/<repo-name>/,
    keyed by the repo name in its Repo: line, with no extra setup."""
    _task(env, "c-new", repo="jaingxyz/some-new-app")
    assert ll.resolve_target_id("c-new", str(env["tasks"])) == "some-new-app"
    (env["jobs"] / "c-new.r1.review.md").write_text(REVIEW_CR)
    ll.capture("c-new", 1, str(env["jobs"]), str(env["tasks"]), str(env["state"]), now=NOW)
    project = _store(env["state"] / "projects" / "some-new-app" / "lessons.json")
    assert project, "project store should be created on first write"
    assert all(l["level"] == "project" and l["target"] == "some-new-app" for l in project)
    # a bare repo name (no owner) keys the same way
    _task(env, "c-bare", repo="some-new-app")
    assert ll.resolve_target_id("c-bare", str(env["tasks"])) == "some-new-app"
    # injection: approved lessons from that project store reach the prompt
    store = env["state"] / "projects" / "some-new-app" / "lessons.json"
    data = json.loads(store.read_text())
    for l in data["lessons"]:
        l["status"] = "approved"
    store.write_text(json.dumps(data))
    sel = ll.select_for_prompt("c-new", str(env["state"]), str(env["tasks"]))
    assert sel.target == "some-new-app"
    assert "project" in {x["level"] for x in sel.lessons}
    assert "Lessons for some-new-app" in sel.prompt


def test_listed_target_under_another_owner_is_global_only(env):
    """Repo: someone-else/other-app must not be mixed into the listed owner/other-app project store."""
    _task(env, "c-wrong-owner", repo="someone-else/other-app")
    assert ll.resolve_target_id("c-wrong-owner", str(env["tasks"])) is None


def test_capture_for_target_repo_card_reads_factory_flags(env, tmp_path):
    """factory-job.sh runs the learn hooks with FACTORY_DATA_ROOT = card worktree. A target-repo worktree has no
    config/, but lesson_levels must still read the factory checkout's flags (on) and capture the project lesson."""
    import subprocess
    import sys
    import re
    repo = Path(__file__).resolve().parents[1]
    target_wt = tmp_path / "target-wt"  # like ~/code/factory-wt/<target>/<card>: no config/
    target_wt.mkdir()
    factory = tmp_path / "factory"  # fixture factory checkout ($R) with its own flags, independent of live config
    (factory / "config").mkdir(parents=True)
    (factory / "config" / "factory-flags.yaml").write_text("learning_loop: on\nlesson_levels: on\n")
    _task(env, "c-tgt", repo="jaingxyz/some-new-app")
    (env["jobs"] / "c-tgt.r1.review.md").write_text(REVIEW_CR)
    # the flags path factory-job.sh gives its learn hooks, with R = the factory checkout and WT = the target worktree
    job = (repo / "ops" / "hermes" / "factory-job.sh").read_text()
    learn_def = next(l for l in job.splitlines() if "learn(){" in l)
    flags_expr = re.search(r'--flags-path "([^"]+)"', learn_def).group(1)
    flags_path = flags_expr.replace("$R", str(factory)).replace("$WT", str(target_wt))
    assert flags_path == str(factory / "config" / "factory-flags.yaml")
    proc = subprocess.run(
        [sys.executable, "-m", "factory.runner.hooks", "capture-lessons", "--card", "c-tgt", "--round", "1",
         "--flags-path", flags_path,
         "--jobs-dir", str(env["jobs"]), "--tasks-dir", str(env["tasks"]), "--state-dir", str(env["state"])],
        cwd=repo, capture_output=True, text=True, timeout=60,
        env=dict(os.environ, PYTHONPATH=str(repo), PYTHONSAFEPATH="1", FACTORY_DATA_ROOT=str(target_wt)))
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert out["target"] == "some-new-app", out
    assert (env["state"] / "projects" / "some-new-app" / "lessons.json").exists()


def test_unsafe_repo_name_is_global_only(env):
    _task(env, "c-bad", repo="owner/..")
    assert ll.resolve_target_id("c-bad", str(env["tasks"])) is None


def test_missing_repo_line_uses_default_target(env):
    _task(env, "c-norepo", repo=None)
    assert ll.resolve_target_id("c-norepo", str(env["tasks"])) == TARGET
    assert ll.resolve_target_id("no-task-file", str(env["tasks"])) == TARGET
    _task(env, "c-other", repo="owner/other-app")
    assert ll.resolve_target_id("c-other", str(env["tasks"])) == "other-app"


# (h) metrics block ───────────────────────────────────────────────────────

def test_metrics_block_reports_added_used_and_repeat_mistake(env):
    day = datetime(2026, 12, 5, 20, 0, tzinfo=timezone.utc).isoformat()
    _write_store(env["state"] / "lessons.json", [
        dict(THEME_LESSON),
        {"id": "lg-oom", "text": ll.CAUSE_LESSONS["oom"], "level": "global", "cause": "oom",
         "status": "approved", "created": day}])
    _write_store(env["state"] / "projects" / TARGET / "lessons.json", [
        {"id": "lp-x", "text": "Keep factory/learn/advisor.py parsing in one place.", "level": "project",
         "target": TARGET, "status": "approved", "created": day}])
    art = {"kind": "factory-lessons", "card": "c-r", "target": TARGET, "mode": "two-level",
           "ts": day, "token_count": 50, "budget_tokens": 600,
           "lessons": [{"id": THEME_LESSON["id"], "level": "global"}, {"id": "lg-oom", "level": "global"},
                       {"id": "lp-x", "level": "project"}]}
    (env["jobs"] / "c-r.r1.lessons.json").write_text(json.dumps({**art, "round": 1}))
    (env["jobs"] / "c-r.r2.lessons.json").write_text(json.dumps({**art, "round": 2}))
    # r1: Claude raised the injected theme again -> repeat. r2: clean approve -> not a repeat.
    (env["jobs"] / "c-r.r1.review.md").write_text("VERDICT: CHANGES_REQUESTED\n- MAJOR: tests write into real state, not tmp_path\n")
    (env["jobs"] / "c-r.r2.review.md").write_text("VERDICT: APPROVE\n")
    (env["jobs"] / "c-r.r2.status").write_text("done engine=hermes tests=0 verdict=APPROVE")

    block = factory_lessons_view.build(str(env["state"]), str(env["jobs"]))
    assert block["added_by_day"] == [{"date": "2026-12-05", "global": 1, "project": 1}]
    assert block["added_total"]["global"] == 2 and block["added_total"]["project"] == 1
    assert block["added_total"]["undated"] == 1
    assert block["used"] == {"rounds": 2, "rounds_with_lessons": 2, "lesson_uses": 6, "global": 4, "project": 2}
    rep = block["repeat_mistakes"]
    assert rep["evaluated_rounds"] == 2 and rep["repeat_rounds"] == 1 and rep["rate"] == 0.5
    assert rep["examples"][0]["lesson_id"] == THEME_LESSON["id"] and rep["examples"][0]["round"] == 1
    assert "text" not in json.dumps(block["top_used"])


def test_metrics_block_gaps_when_no_sources(tmp_path):
    block = factory_lessons_view.build(str(tmp_path / "none"), str(tmp_path / "none-jobs"))
    assert block["added_total"] is None and block["used"] is None and block["repeat_mistakes"] is None
    assert len(block["gaps"]) == 2


def test_collector_snapshot_and_window_have_factory_lessons_block(env, world):  # noqa: F811
    from factory.metrics import collector, window
    _approved_stores(env)
    world.src.learn_dir = str(env["state"])
    snap = collector.refresh(world.src, runner=world.git, now=T0 + 86400 * 8)
    assert snap["factory_lessons"]["added_total"]["project"] == 2
    assert "lessons" in snap  # the KB-recall lessons block stays
    events = json.loads(open(world.src.events_path()).read())
    assert events["factory_lessons"]["added_total"]["project"] == 2
    assert str(world.tmp) in world.src.events_path()  # temp metrics tree only
    view = window.window_view(events, window.parse_window(range_="30d", now=T0 + 86400 * 8), now=T0 + 86400 * 8)
    assert view["factory_lessons"] == events["factory_lessons"]


# (i) no secrets or host paths ─────────────────────────────────────────────

def test_secrets_and_host_paths_are_dropped(env):
    secret = "ghp_" + "A" * 30
    _task(env, "c-sec", extra=(f"lesson: Use the token={secret} when pushing.\n"
                               "lesson: Read config from $HOME/.hermes/config.yaml first.\n"
                               "Fix/rule: Keep each lesson short and in plain words.\n"))
    (env["jobs"] / "c-sec.r1.review.md").write_text(
        "VERDICT: CHANGES_REQUESTED\n- MAJOR: leaked sk-" + "b" * 20 + " in the log output of the job\n")
    res = ll.capture("c-sec", 1, str(env["jobs"]), str(env["tasks"]), str(env["state"]), now=NOW)
    assert res["dropped_unsafe"] == 3
    blob = (env["state"] / "lessons.json").read_text()
    assert secret not in blob and "/Users/" not in blob and "sk-bbbb" not in blob
    assert "Keep each lesson short" in blob

    _approved_stores(env)
    sel = ll.select_for_prompt("c-sec", str(env["state"]), str(env["tasks"]))
    ll.write_artifact(str(env["jobs"]), "c-sec", 1, sel, now=NOW)
    art = (env["jobs"] / "c-sec.r1.lessons.json").read_text()
    assert "/Users/" not in art and "~/" not in art and '"text"' not in art


def test_class_p_card_captures_nothing(env):
    (env["tasks"] / "c-p.md").write_text("# c-p\nRepo: local-llm-software-factory. Data class: P.\n"
                                         "lesson: Private detail that must never be stored.\n")
    (env["jobs"] / "c-p.r1.status").write_text("aborted stalled")
    res = ll.capture("c-p", 1, str(env["jobs"]), str(env["tasks"]), str(env["state"]), now=NOW)
    assert "class-P" in res["skipped"]
    assert not (env["state"] / "lessons.json").exists()


def test_bad_card_or_target_ids_are_refused(env):
    assert ll.write_artifact(str(env["jobs"]), "../evil", 1, ll.Selection(None, [], "", 0, 600)) is None
    with pytest.raises(ValueError):
        ll.project_path(str(env["state"]), "../x")
    assert ll.capture("../evil", 1, str(env["jobs"]), str(env["tasks"]), str(env["state"]))["skipped"]


def test_lesson_id_prefix_is_unchanged_for_a_sample():
    """Stored lesson ids are the SHA-1 prefix of the level key. That prefix must stay byte-identical."""
    assert ll._lesson_id("global", None, "Keep each lesson short and in plain words.") == "lg-9f99307d2a"
    assert ll._lesson_id(
        "project",
        "local-llm-software-factory",
        "factory/learn/advisor.py reads the jobs dir twice per call.",
    ) == "lp-1e004ccb36"
