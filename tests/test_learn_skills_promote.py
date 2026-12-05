"""Tests for factory/learn/skills_promote.py (factory-48a, L1a)."""
import json
from pathlib import Path

import pytest

from factory.learn import skills_promote as sp

CARD = "demo-1-widget"

TASK_SPEC = f"""# {CARD} — add a widget cache
Repo: local-llm-software-factory. Data class: O.
## Scope
1. Add a widget cache in factory/widget.py.
2. Tests.
## Out of scope
No eviction policy.
"""

PR_DIFF = """diff --git a/factory/widget.py b/factory/widget.py
+x
diff --git a/tests/test_widget.py b/tests/test_widget.py
+y
"""

GREEN_LOG = "....\n3745 passed, 11 skipped, 4 warnings in 301.68s (0:05:01)\n"


def _flags(tmp_path: Path, mode: str) -> str:
    p = tmp_path / "flags.yaml"
    p.write_text(f"kill_switch: off\nskills_autopromote: {mode}\n")
    return str(p)


@pytest.fixture
def env(tmp_path):
    jobs = tmp_path / "jobs"
    tasks = tmp_path / "tasks"
    cands = tmp_path / "cands"
    skills = tmp_path / "skills"
    for d in (jobs, tasks, skills):
        d.mkdir()
    return {"jobs_dir": jobs, "tasks_dir": tasks, "candidates_dir": cands, "skills_dir": skills}


def _card(env, card=CARD, *, spec=TASK_SPEC, merged=True,
          final="done engine=claude tests=0 review_route=hermes-cron-claude-native verdict=APPROVE",
          log=GREEN_LOG, claude_file=False, agy_advisory=False):
    jobs, tasks = env["jobs_dir"], env["tasks_dir"]
    if spec is not None:
        (tasks / f"{card}.md").write_text(spec)
    if merged:
        (jobs / f"{card}.merged").write_text("")
    (jobs / f"{card}.r1.status").write_text(
        "done engine=strands tests=1 review_route=hermes-cron-claude-native verdict=CHANGES REQUESTED\n")
    final_line = final
    if agy_advisory:
        final_line += " agy_advisory=APPROVE"
    (jobs / f"{card}.r2.status").write_text(final_line + "\n")
    (jobs / f"{card}.r2.pr.diff").write_text(PR_DIFF)
    if claude_file:
        (jobs / f"{card}.r2.review.md.claude").write_text(
            "## Claude review\n\nVERDICT: APPROVE\n")
    if log is not None:
        (jobs / f"{card}.merge-20261121-201536.tests.log").write_text(log)


def _run(env, tmp_path, mode, cards=None):
    return sp.promote(cards, flags_path=_flags(tmp_path, mode), **env)


# ── flag ──────────────────────────────────────────────────────────────

def test_flag_default_off_and_unknown_is_off(tmp_path):
    p = tmp_path / "f.yaml"
    p.write_text("kill_switch: off\n")
    assert sp.skills_autopromote_mode(str(p)) == "off"
    p.write_text("kill_switch: off\nskills_autopromote: yes-please\n")
    assert sp.skills_autopromote_mode(str(p)) == "off"


def test_repo_flag_file_ships_off():
    assert sp.skills_autopromote_mode() == "off"


def test_off_is_noop(env, tmp_path):
    _card(env)
    r = _run(env, tmp_path, "off")
    assert r == {"mode": "off", "candidates": [], "promoted": [], "refused": [], "skipped": []}
    assert not env["candidates_dir"].exists()
    assert list(env["skills_dir"].iterdir()) == []


def test_promote_has_no_mode_override():
    import inspect
    params = inspect.signature(sp.promote).parameters
    assert "mode" not in params


# ── shadow / on ───────────────────────────────────────────────────────

def test_shadow_writes_candidate_only(env, tmp_path):
    _card(env)
    r = _run(env, tmp_path, "shadow")
    assert [c["card"] for c in r["candidates"]] == [CARD]
    assert r["promoted"] == []
    d = env["candidates_dir"] / CARD
    skill = (d / "SKILL.md").read_text()
    assert f"name: factory-{CARD}" in skill
    assert "add a widget cache" in skill
    assert "Add a widget cache in factory/widget.py." in skill
    assert "No eviction policy." in skill
    assert "- `factory/widget.py`" in skill
    assert "engines: [strands, claude]" in skill
    diff = (d / "skill.diff").read_text()
    assert diff.startswith("--- /dev/null")
    assert f"+++ b/factory-learned/{CARD}/SKILL.md" in diff
    meta = json.loads((d / "meta.json").read_text())
    assert meta["status"] == "candidate" and meta["mode"] == "shadow"
    # Hermes skills dir untouched in shadow.
    assert list(env["skills_dir"].iterdir()) == []


def test_on_writes_hermes_skill(env, tmp_path):
    _card(env)
    r = _run(env, tmp_path, "on")
    target = env["skills_dir"] / "factory-learned" / CARD / "SKILL.md"
    assert target.exists()
    assert r["promoted"] == [{"card": CARD, "path": str(target)}]
    meta = json.loads((env["candidates_dir"] / CARD / "meta.json").read_text())
    assert meta["status"] == "promoted"
    # A rerun diffs against the existing skill: no change -> empty diff.
    _run(env, tmp_path, "on")
    assert (env["candidates_dir"] / CARD / "skill.diff").read_text() == ""


def test_home_paths_normalized(env, tmp_path):
    spec = TASK_SPEC.replace("factory/widget.py.", "/Users" "/someone/code/factory/widget.py.")
    _card(env, spec=spec)
    _run(env, tmp_path, "shadow")
    skill = (env["candidates_dir"] / CARD / "SKILL.md").read_text()
    assert "/Users" "/someone" not in skill
    assert "~/code/factory/widget.py" in skill


# ── eligibility ───────────────────────────────────────────────────────

@pytest.mark.parametrize("kwargs,reason", [
    ({"merged": False}, "not merged"),
    ({"final": "done engine=claude tests=0 review_route=hermes-cron-claude-native verdict=CHANGES REQUESTED"},
     "final verdict CHANGES REQUESTED"),
    ({"final": "done engine=claude tests=0 review_route=grok verdict=APPROVE"}, "approval not from Claude"),
    ({"final": "done engine=claude tests=1 review_route=hermes-cron-claude-native verdict=APPROVE"},
     "final round tests not green"),
    ({"log": None}, "no merge-gate test log"),
    ({"log": "1 failed, 3744 passed in 300.1s\n"}, "merge-gate tests failed"),
    ({"log": "3744 passed, 2 errors in 300.1s\n"}, "merge-gate tests failed"),
    ({"log": "collection aborted\n"}, "no pass summary"),
])
def test_ineligible_cards_skipped(env, tmp_path, kwargs, reason):
    _card(env, **kwargs)
    r = _run(env, tmp_path, "shadow", cards=[CARD])
    assert r["candidates"] == []
    assert len(r["skipped"]) == 1 and reason in r["skipped"][0]["reason"]
    assert not (env["candidates_dir"] / CARD).exists()


def test_claude_review_file_counts_as_claude(env, tmp_path):
    _card(env, final="done engine=claude tests=0 review_route=cron verdict=APPROVE", claude_file=True)
    assert sp.check_eligibility(CARD, env["jobs_dir"])["eligible"]


@pytest.mark.parametrize("body", [
    "## Claude review\n\nVERDICT: CHANGES REQUESTED\n",
    "## Claude review\n\nno verdict here\n",
    "",
    "VERDICT: APPROVE\n\nlater...\n**VERDICT: CHANGES REQUESTED**\n",
])
def test_claude_review_file_without_approve_verdict_does_not_count(env, tmp_path, body):
    _card(env, final="done engine=claude tests=0 review_route=cron verdict=APPROVE")
    (env["jobs_dir"] / f"{CARD}.r2.review.md.claude").write_text(body)
    r = sp.check_eligibility(CARD, env["jobs_dir"])
    assert not r["eligible"] and r["reason"] == "approval not from Claude"


def test_claude_review_file_bold_verdict_approve_counts(env, tmp_path):
    _card(env, final="done engine=claude tests=0 review_route=cron verdict=APPROVE")
    (env["jobs_dir"] / f"{CARD}.r2.review.md.claude").write_text("x\n**VERDICT: APPROVE**\n")
    assert sp.check_eligibility(CARD, env["jobs_dir"])["eligible"]


def test_failure_text_in_captured_output_does_not_block(env, tmp_path):
    log = "captured: expected '2 failed' in message\n" + GREEN_LOG
    _card(env, log=log)
    assert sp.check_eligibility(CARD, env["jobs_dir"])["eligible"]


def test_invalid_card_id(env):
    assert sp.check_eligibility("../etc", env["jobs_dir"])["reason"] == "invalid card id"


def test_default_scans_all_merged_cards(env, tmp_path):
    _card(env)
    _card(env, card="demo-2-other", spec=TASK_SPEC.replace(CARD, "demo-2-other"))
    r = _run(env, tmp_path, "shadow")
    assert sorted(c["card"] for c in r["candidates"]) == [CARD, "demo-2-other"]


# ── Finding #2: verdict= followed by other tokens (agy_advisory) ──────

def test_verdict_agy_advisory_does_not_block(env, tmp_path):
    """Finding #2: ``verdict=APPROVE agy_advisory=APPROVE`` on the same line."""
    _card(env, agy_advisory=True)
    result = sp.check_eligibility(CARD, env["jobs_dir"])
    assert result["eligible"], f"should be eligible, got: {result}"


# ── Finding #1: exact CLAUDE_ROUTES allowlist ─────────────────────────

def test_exact_claude_route_matched(env, tmp_path):
    """Finding #1: the route must exactly match an entry in the merge-gate allowlist."""
    # Exact match on the second allowed route.
    _card(env, final="done engine=claude tests=0 review_route=hermes-cron-claude-tokenfile-fallback verdict=APPROVE")
    assert sp.check_eligibility(CARD, env["jobs_dir"])["eligible"]

    # A substring route that doesn't exactly match should fail (unless claude_file).
    _card(env, final="done engine=claude tests=0 review_route=groklace-claude-something verdict=APPROVE")
    result = sp.check_eligibility(CARD, env["jobs_dir"])
    assert not result["eligible"]


def test_substring_route_rejected_by_exact_match(env, tmp_path):
    """Finding #1: ``review_route`` must be in the exact allowlist, not a substring."""
    _card(env, final="done engine=claude tests=0 review_route=my-claude-route verdict=APPROVE")
    result = sp.check_eligibility(CARD, env["jobs_dir"])
    assert not result["eligible"]


# ── class-P refusal ───────────────────────────────────────────────────

def test_class_p_card_refused(env, tmp_path):
    _card(env, spec=TASK_SPEC.replace("Data class: O", "Data class: P"))
    r = _run(env, tmp_path, "on")
    assert r["refused"] == [{"card": CARD, "reason": "card data class P"}]
    d = env["candidates_dir"] / CARD
    assert sorted(p.name for p in d.iterdir()) == ["meta.json"]
    assert list(env["skills_dir"].iterdir()) == []


def test_class_p_markdown_bold_refused(env, tmp_path):
    """Finding #3: **Data class:** P and Data class: **P** are also caught."""
    spec_p1 = TASK_SPEC.replace("Data class: O", "**Data class:** P")
    _card(env, spec=spec_p1)
    r = _run(env, tmp_path, "on")
    assert r["refused"] == [{"card": CARD, "reason": "card data class P"}]

    spec_p2 = TASK_SPEC.replace("Data class: O", "Data class: **P**")
    _card(env, spec=spec_p2)
    r = _run(env, tmp_path, "on")
    assert r["refused"] == [{"card": CARD, "reason": "card data class P"}]


def test_missing_task_spec_refused(env, tmp_path):
    _card(env, spec=None)
    r = _run(env, tmp_path, "shadow")
    assert r["refused"][0]["reason"].startswith("no task spec")


@pytest.mark.parametrize("leak", [
    "email: someone@example.com",
    "call (415) 555-1234 later",
    "api_key = abc123",
    "read from garvis-memory/notes",
    "stores personal data for the user",
])
def test_class_p_markers_refused_without_echo(env, tmp_path, leak):
    spec = TASK_SPEC.replace("2. Tests.", f"2. Tests. {leak}")
    _card(env, spec=spec)
    # Leave stale content from an earlier pass to prove it is removed.
    d = env["candidates_dir"] / CARD
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text("old")
    (d / "skill.diff").write_text("old")
    r = _run(env, tmp_path, "on")
    assert r["candidates"] == [] and r["promoted"] == []
    assert r["refused"][0]["reason"] == "class-P markers in candidate"
    assert sorted(p.name for p in d.iterdir()) == ["meta.json"]
    meta_text = (d / "meta.json").read_text()
    assert leak not in meta_text
    assert list(env["skills_dir"].iterdir()) == []


def test_scan_ignores_coauthor_trailer():
    assert sp.scan_class_p("Co-Authored-By: Bot <noreply@example.com>") == []
    assert sp.scan_class_p("ok line\nData class: P\n") == [{"line": 2, "marker": len(sp.CLASS_P_MARKERS) - 1}]


def test_cli_off_prints_report(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sp, "skills_autopromote_mode", lambda flags_path=None: "off")
    assert sp.main(["--jobs-dir", str(tmp_path)]) == 0
    assert json.loads(capsys.readouterr().out)["mode"] == "off"
