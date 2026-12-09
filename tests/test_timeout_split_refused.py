"""A refused timeout split keeps its proposal, gets one revision pass, and never dead-ends the parent.

Also: a split run without a worktree argument (the orchestrator tick) resolves the card's
worktree like factory-job.sh, skips the path check when it cannot, and does not re-hold a
parent whose split for the same round was already refused.
Mocked Claude callable, temp dirs and a stub cron runner; no network, no host state.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from factory.inbox.processor import load_queue
from factory.runner import coder_fallback, timeout_split
from tests.test_timeout_split import PARENT, SPLIT_PLAN
from tests.test_timeout_split_wip import _init_repo, env  # noqa: F401  (env fixture)

WIP = f"wip/timeout-split/{PARENT}-r1"


def _plan(line: str) -> str:
    return f"""VERDICT: SPLIT

### {PARENT}-a
Title: Finish the existing module
Order: 1
Depends on: none
Scope:
- Finish `factory/vm_ondemand.py`
Tests:
- pytest

### {PARENT}-b
Title: Billing helper
Order: 2
Depends on: {PARENT}-a
Scope:
- {line}
Tests:
- pytest
"""


UNMARKED = _plan("Put the billing mode switch in `factory/billing_mode.py`")
MARKED = _plan("Create `factory/billing_mode.py` with the billing mode switch")


class FakeClaude:
    def __init__(self, *answers):
        self.answers = list(answers)
        self.prompts = []

    def __call__(self, prompt):
        self.prompts.append(prompt)
        return self.answers.pop(0) if self.answers else None


@pytest.fixture
def parent_wt(tmp_path, env):  # noqa: F811
    repo = _init_repo(tmp_path / "parent-wt")
    (repo / "factory" / "vm_ondemand.py").write_text("# parent partial\n")
    return repo


def _apply(env, wt, claude, rnd=1, **kw):  # noqa: F811
    return timeout_split.apply(
        card=PARENT, rnd=rnd, status="aborted watchdog-timeout",
        tasks_dir=env["tasks"], jobs_dir=env["jobs"], worktree=str(wt) if wt else None,
        inbox_dir=env["inbox"], flags_path=env["flags"], claude_fn=claude,
        worktree_root=str(Path(env["tasks"]).parent / "children"), **kw,
    )


def _cap_line(env):  # noqa: F811
    return re.search(r"Round cap:\s*\d+", Path(env["tasks"], f"{PARENT}.md").read_text()).group(0)


def test_refused_split_writes_the_proposal_with_the_reason(env, parent_wt):  # noqa: F811
    claude = FakeClaude(UNMARKED, UNMARKED)
    result = _apply(env, parent_wt, claude)
    assert result.ok is False
    assert not Path(env["tasks"], f"{PARENT}-b.md").exists()
    text = Path(result.proposal_path).read_text()
    assert "REFUSED" in text
    assert "factory/billing_mode.py" in text and "does not exist in the worktree" in text
    assert "## Proposed sub-cards" in text and "Billing helper" in text


def test_revision_marks_the_path_new_and_the_split_goes_ahead(env, parent_wt):  # noqa: F811
    claude = FakeClaude(UNMARKED, MARKED)
    result = _apply(env, parent_wt, claude)
    assert result.ok is True, result.reason
    assert len(claude.prompts) == 2
    assert "factory/billing_mode.py" in claude.prompts[1] and "mark it as new" in claude.prompts[1]
    assert result.written == [f"{PARENT}-a", f"{PARENT}-b"]
    b = Path(env["tasks"], f"{PARENT}-b.md").read_text()
    assert f"Base: {WIP}." in b
    assert "Create `factory/billing_mode.py`" in b
    assert Path(env["tasks"], f"{PARENT}.hold").exists()
    assert [e["card"] for e in load_queue(env["inbox"])][:2] == [f"{PARENT}-a", f"{PARENT}-b"]
    assert "accepted after one revision pass" in Path(result.proposal_path).read_text()


def test_only_one_revision_call_and_a_typo_stays_refused(env, parent_wt):  # noqa: F811
    claude = FakeClaude(UNMARKED, UNMARKED, MARKED)
    result = _apply(env, parent_wt, claude)
    assert len(claude.prompts) == 2
    assert result.ok is False
    assert "factory/billing_mode.py" in result.reason


def test_accepted_split_makes_a_single_call(env, parent_wt):  # noqa: F811
    claude = FakeClaude(SPLIT_PLAN, SPLIT_PLAN)
    result = _apply(env, parent_wt, claude)
    assert result.ok is True
    assert len(claude.prompts) == 1


def _coder_fallback(env, rnd, monkeypatch, claude, worktree=None, rc=0):  # noqa: F811
    Path(env["scripts"]).mkdir(exist_ok=True)
    Path(env["learn"]).mkdir(exist_ok=True)
    Path(env["jobs"], f"{PARENT}.r{rnd}.log").write_text("ENGINE START engine=hermes\nWATCHDOG timeout 3480s\n")
    monkeypatch.setattr(timeout_split, "call_claude_cli", claude)
    d = coder_fallback.decide(
        card=PARENT, round=rnd, engine="hermes", status="aborted watchdog-timeout",
        jobs_dir=env["jobs"], tasks_dir=env["tasks"], scripts_dir=env["scripts"],
        active_crons=set(), agent_running=lambda: False,
        state_dir=env["learn"], flags_path=env["flags"],
    )
    assert d.action == "timeout-split"
    calls = []

    def runner(cmd):
        calls.append(cmd)
        if rc and cmd[:3] == ["hermes", "cron", "create"]:
            raise OSError("cron create failed")
        return 0

    queued = coder_fallback.apply(
        d, env["jobs"], env["scripts"], runner=runner, state_dir=env["learn"],
        tasks_dir=env["tasks"], worktree=str(worktree) if worktree else None, flags_path=env["flags"],
    )
    return d, queued, [c for c in calls if c[:3] == ["hermes", "cron", "create"]]


def test_still_refused_queues_one_parent_continuation_on_hermes_from_the_wip(env, parent_wt, monkeypatch):  # noqa: F811
    cap = _cap_line(env)
    d, queued, crons = _coder_fallback(env, 1, monkeypatch, FakeClaude(UNMARKED, UNMARKED), parent_wt)
    assert queued is True
    assert len(crons) == 1 and crons[0][5] == f"fj-{PARENT}-r2"
    assert d.to_engine == "hermes" and d.next_round == 2
    assert [p.name for p in Path(env["scripts"]).glob(f"fj-{PARENT}-*-r2.sh")] == [f"fj-{PARENT}-hermes-r2.sh"]
    task = Path(env["tasks"], f"{PARENT}.md").read_text()
    assert f"Base: {WIP}." in task
    assert _cap_line(env) == cap  # no cap raise
    assert not Path(env["tasks"], f"{PARENT}.hold").exists()
    assert not Path(env["tasks"], f"{PARENT}.failed").exists()
    assert list(Path(env["tasks"]).glob(f"{PARENT}.md.bak-before-timeout-split-continue-*"))
    # card_base reads the WIP base from the parent header, so the next worktree is not clean main.
    from factory.runner.card_base import parse_base
    assert parse_base(task) == WIP


def test_failed_continuation_queue_lets_a_later_tick_retry(env, parent_wt, monkeypatch):  # noqa: F811
    d, queued, _ = _coder_fallback(env, 1, monkeypatch, FakeClaude(UNMARKED, UNMARKED), parent_wt, rc=1)
    assert queued is False and d.action == "needs-action"
    assert not Path(timeout_split._refusal_record_path(env["tasks"], PARENT, 1)).exists()
    Path(env["tasks"], f"{PARENT}.failed").unlink()
    again = FakeClaude(UNMARKED, UNMARKED)
    d, queued, crons = _coder_fallback(env, 1, monkeypatch, again, parent_wt)
    assert again.prompts  # retried, not "already refused"
    assert queued is True and len(crons) == 1


def test_refusal_reason_does_not_claim_missing_paths_for_id_errors(env, parent_wt):  # noqa: F811
    res = timeout_split._refuse(PARENT, 1, env["tasks"], "", str(parent_wt), "", "", [],
                                ["x-a already exists"], None, [], "k")
    assert res.reason.startswith("refused split: x-a already exists")
    assert "missing paths" not in res.reason


def test_still_refused_at_the_round_cap_holds_and_reports(env, parent_wt, monkeypatch):  # noqa: F811
    cap = _cap_line(env)
    assert cap.endswith("3")
    d, queued, crons = _coder_fallback(env, 3, monkeypatch, FakeClaude(UNMARKED, UNMARKED), parent_wt)
    assert queued is False and crons == []
    assert d.action == "needs-action" and "round cap 3 reached" in d.reason
    assert Path(env["tasks"], f"{PARENT}.hold").exists()
    assert Path(env["tasks"], f"{PARENT}.failed").exists()
    assert _cap_line(env) == cap
    assert "Base: wip/" not in Path(env["tasks"], f"{PARENT}.md").read_text()


def test_released_hold_is_not_recreated_for_the_same_round(env, parent_wt, monkeypatch):  # noqa: F811
    _coder_fallback(env, 3, monkeypatch, FakeClaude(UNMARKED, UNMARKED), parent_wt)
    Path(env["tasks"], f"{PARENT}.hold").unlink()  # released by request
    Path(env["tasks"], f"{PARENT}.failed").unlink()
    again = FakeClaude(UNMARKED, UNMARKED)
    d, queued, crons = _coder_fallback(env, 3, monkeypatch, again, parent_wt)
    assert queued is False and crons == []
    assert again.prompts == []  # not re-run
    assert d.action == "blocked" and "already refused" in d.reason
    assert not Path(env["tasks"], f"{PARENT}.hold").exists()
    assert not Path(env["tasks"], f"{PARENT}.failed").exists()
    # Changed inputs (the card text) run the split again.
    p = Path(env["tasks"], f"{PARENT}.md")
    p.write_text(p.read_text() + "- clarified scope\n")
    third = FakeClaude(UNMARKED, UNMARKED)
    _coder_fallback(env, 3, monkeypatch, third, parent_wt)
    assert len(third.prompts) == 2


# --- worktree resolution when the caller passes none (orchestrator tick) ------------------

def _targets(tmp_path, monkeypatch):
    root = tmp_path / "wt-root"
    cfg = tmp_path / "targets.yaml"
    cfg.write_text(
        "default: local-llm-software-factory\n"
        f"worktree_root: {root}\n"
        "targets:\n"
        "  local-llm-software-factory:\n"
        "    path: /nonexistent/factory\n"
        "    gh: example/local-llm-software-factory\n"
        "    test_command: pytest -q tests\n"
        "  plumerize:\n"
        "    path: /nonexistent/plumerize\n"
        "    gh: example/plumerize\n"
        "    test_command: npm test\n"
    )
    monkeypatch.setattr(timeout_split, "TARGETS_CONFIG", str(cfg))
    return root


APP_PLAN = f"""VERDICT: SPLIT

### {PARENT}-a
Title: Wire the app shell
Order: 1
Depends on: none
Scope:
- Update `src/App.tsx` to mount the billing page
Tests:
- vitest
"""


def _set_repo(env, repo):  # noqa: F811
    p = Path(env["tasks"], f"{PARENT}.md")
    p.write_text(p.read_text().replace("Repo: local-llm-software-factory.", f"Repo: {repo}."))


@pytest.mark.parametrize("repo,nested", [("plumerize", True), ("local-llm-software-factory", False)])
def test_orchestrator_split_resolves_the_cards_worktree(env, tmp_path, monkeypatch, repo, nested):  # noqa: F811
    root = _targets(tmp_path, monkeypatch)
    wt = (root / repo / PARENT) if nested else (root / PARENT)
    (wt / "src").mkdir(parents=True)
    (wt / "src" / "App.tsx").write_text("export default 1\n")
    _set_repo(env, repo)
    assert timeout_split.resolve_worktree(PARENT, Path(env["tasks"], f"{PARENT}.md").read_text()) == str(wt)
    claude = FakeClaude(APP_PLAN)
    result = _apply(env, None, claude)
    assert result.ok is True, result.reason
    assert len(claude.prompts) == 1


def test_unknown_worktree_skips_the_path_check_and_logs_it(env, tmp_path, monkeypatch, capsys):  # noqa: F811
    _targets(tmp_path, monkeypatch)  # root exists in config only; no worktree on disk
    claude = FakeClaude(APP_PLAN)
    result = _apply(env, None, claude)
    assert result.ok is True, result.reason
    assert "path check skipped: worktree not found" in capsys.readouterr().err
    assert "path check skipped: worktree not found" in Path(result.proposal_path).read_text()


def test_unlisted_repo_or_unsafe_card_resolves_to_none(tmp_path, monkeypatch):
    root = _targets(tmp_path, monkeypatch)
    (root / "other" / PARENT).mkdir(parents=True)
    assert timeout_split.resolve_worktree(PARENT, "Repo: other.\n") is None
    assert timeout_split.resolve_worktree("../escape", "") is None
