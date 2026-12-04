"""Tests: card sizing review gate (factory-43g).

Tests cover:
  - flag off -> no call;
  - flag on + OK -> proceeds;
  - flag on + SPLIT -> card held and proposal written;
  - never auto-released.
  - Claude call is mocked.
"""
import os
import textwrap
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import pytest

from factory.kanban.orchestrator import tick
from factory.s0 import card_sizing_review


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _setup_env(tmp_path: Path) -> Dict[str, str]:
    """Create a minimal test environment and return paths dict."""
    tasks_dir = str(tmp_path / "tasks")
    jobs_dir = str(tmp_path / "jobs")
    scripts_dir = str(tmp_path / "scripts")
    flags_path = str(tmp_path / "flags.yaml")
    state_dir = str(tmp_path / "learn")
    for d in (tasks_dir, jobs_dir, scripts_dir, state_dir):
        os.makedirs(d, exist_ok=True)
    return {
        "tasks_dir": tasks_dir,
        "jobs_dir": jobs_dir,
        "scripts_dir": scripts_dir,
        "flags_path": flags_path,
        "state_dir": state_dir,
    }


def _write_flags(flags_path: str, content: str) -> None:
    with open(flags_path, "w") as f:
        f.write(content)


def _write_card(tasks_dir: str, card: str, body: str) -> None:
    os.makedirs(tasks_dir, exist_ok=True)
    with open(os.path.join(tasks_dir, f"{card}.md"), "w") as f:
        f.write(body)


def _fake_runner(cmd: List[str]) -> Any:
    """Minimal fake runner for orchestrator tests."""
    if "boards" in cmd and "list" in cmd:
        return type("P", (), {"stdout": "software-factory\n", "returncode": 0})()
    if "list" in cmd:
        return type("P", (), {"stdout": "[]", "returncode": 0})()
    if "pgrep" in cmd:
        return type("P", (), {"stdout": "", "returncode": 1})()
    return type("P", (), {"stdout": "ok", "returncode": 0})


class _Spy:
    """Mock Claude CLI that records calls."""

    def __init__(self, output: Optional[str]):
        self.output = output
        self.calls: List[str] = []

    def __call__(self, text: str) -> Optional[str]:
        self.calls.append(text)
        return self.output


SPLIT_OUTPUT = textwrap.dedent("""
    The card mixes UI, API and DB work.
    VERDICT: SPLIT
    ### factory-10-a: login API endpoint
    - scope: app/api/auth.ts
    - order: 1, depends-on: none
    ### factory-10-b: login screen
    - scope: app/ui/Login.tsx
    - order: 2, depends-on: factory-10-a
""").strip()


def _default_claude_fn(text: str) -> str:
    """Default Claude review: always OK (used when card_sizing_review is on
    but no specific claude_fn is provided in tests)."""
    return "OK"


# ---------------------------------------------------------------------------
# Unit tests for review_card
# ---------------------------------------------------------------------------

def test_review_card_flag_off(tmp_path: Path):
    """When flag is off, review_card returns 'skipped'."""
    flags_path = str(tmp_path / "flags.yaml")
    _write_flags(flags_path, "kanban_orchestrator: on\n")
    _write_card(str(tmp_path / "tasks"), "factory-10", "# factory-10\nOrder: 10\n")

    spy = _Spy("VERDICT: SPLIT")
    result = card_sizing_review.review_card(
        "factory-10",
        str(tmp_path / "tasks"),
        flags_path,
        claude_fn=spy,
    )
    assert result["status"] == "skipped"
    assert result["card"] == "factory-10"
    assert spy.calls == []


def test_review_card_flag_on_ok(tmp_path: Path):
    """When flag is on and Claude says OK, review passes."""
    flags_path = str(tmp_path / "flags.yaml")
    _write_flags(flags_path, "kanban_orchestrator: on\ncard_sizing_review: on\n")
    _write_card(str(tmp_path / "tasks"), "factory-10", "# factory-10\nOrder: 10\nFix a typo.\n")

    result = card_sizing_review.review_card(
        "factory-10",
        str(tmp_path / "tasks"),
        flags_path,
        claude_fn=lambda text: "OK",
    )
    assert result["status"] == "ok"
    assert result["card"] == "factory-10"


def test_review_card_flag_on_split(tmp_path: Path):
    """When flag is on and Claude says SPLIT, card is held and proposal written."""
    tasks_dir = str(tmp_path / "tasks")
    flags_path = str(tmp_path / "flags.yaml")
    _write_flags(flags_path, "kanban_orchestrator: on\ncard_sizing_review: on\n")
    _write_card(tasks_dir, "factory-10", textwrap.dedent("""
        # factory-10
        Order: 10
        Build login screen, API endpoint, DB migration and tests.
        - edit app/ui/Login.tsx
        - edit app/api/auth.ts
        - add db/migrations/001.sql
        - add tests/test_auth.py
        - update README.md
        - wire CI workflow
        - handle oauth token refresh
    """).strip())

    result = card_sizing_review.review_card(
        "factory-10",
        tasks_dir,
        flags_path,
        claude_fn=lambda text: SPLIT_OUTPUT,
    )
    assert result["status"] == "split"
    assert result["card"] == "factory-10"
    assert result["held"] is True
    assert os.path.exists(os.path.join(tasks_dir, "factory-10.hold"))
    # Proposal carries Claude's sub-card drafts (order + depends-on)
    proposal_path = result.get("proposal_path")
    assert proposal_path is not None
    text = Path(proposal_path).read_text()
    assert "### factory-10-a: login API endpoint" in text
    assert "depends-on: factory-10-a" in text
    assert "VERDICT" not in text.split("## Proposed sub-cards (Claude)")[1].split("##")[0]
    assert "Heuristic estimate (advisory only)" in text


def test_review_card_missing_card_file(tmp_path: Path):
    """When the card file doesn't exist, returns error."""
    flags_path = str(tmp_path / "flags.yaml")
    _write_flags(flags_path, "card_sizing_review: on\n")

    result = card_sizing_review.review_card(
        "factory-99",
        str(tmp_path / "tasks"),
        flags_path,
    )
    assert result["status"] == "error"


def test_review_card_heuristic_split_alone(tmp_path: Path):
    """When the heuristic alone triggers a split (even without Claude SPLIT),
    the card is NOT held. The heuristic is advisory only."""
    tasks_dir = str(tmp_path / "tasks")
    flags_path = str(tmp_path / "flags.yaml")
    _write_flags(flags_path, "card_sizing_review: on\n")
    _write_card(tasks_dir, "factory-10", textwrap.dedent("""
        # factory-10
        Order: 10
        Build login screen, API endpoint, DB migration and tests.
        - edit app/ui/Login.tsx
        - edit app/api/auth.ts
        - add db/migrations/001.sql
        - add tests/test_auth.py
        - update README.md
        - wire CI workflow
        - handle oauth token refresh
    """).strip())

    result = card_sizing_review.review_card(
        "factory-10",
        tasks_dir,
        flags_path,
        claude_fn=lambda text: "OK",  # Claude says OK, heuristic may flag
    )
    assert result["status"] == "ok"
    assert result.get("held") is not True  # ok status has no held key


# ---------------------------------------------------------------------------
# Integration tests: tick with card_sizing_review
# ---------------------------------------------------------------------------

def test_tick_flag_off_no_review(tmp_path: Path):
    """When card_sizing_review flag is off, tick proceeds and never calls Claude."""
    env = _setup_env(tmp_path)
    _write_flags(env["flags_path"], "kanban_orchestrator: true\n")
    _write_card(env["tasks_dir"], "factory-05", "# factory-05\nOrder: 5\n")
    spy = _Spy("VERDICT: SPLIT")

    res = tick(
        tasks_dir=env["tasks_dir"],
        jobs_dir=env["jobs_dir"],
        scripts_dir=env["scripts_dir"],
        flags_path=env["flags_path"],
        state_dir=env["state_dir"],
        runner=_fake_runner,
        merged_cards_override={"factory-22"},
        claude_fn=spy,
    )
    assert spy.calls == []
    assert res.get("status") == "started"
    assert res.get("card") == "factory-05"


def test_tick_flag_on_ok_proceeds(tmp_path: Path):
    """When card_sizing_review is on and Claude says OK, tick proceeds."""
    env = _setup_env(tmp_path)
    _write_flags(env["flags_path"], "kanban_orchestrator: true\ncard_sizing_review: on\n")
    _write_card(env["tasks_dir"], "factory-05", "# factory-05\nOrder: 5\nFix a typo.\n")

    res = tick(
        tasks_dir=env["tasks_dir"],
        jobs_dir=env["jobs_dir"],
        scripts_dir=env["scripts_dir"],
        flags_path=env["flags_path"],
        state_dir=env["state_dir"],
        runner=_fake_runner,
        merged_cards_override={"factory-22"},
        claude_fn=_default_claude_fn,
    )
    assert res.get("status") == "started"


def test_tick_flag_on_split_holds_card(tmp_path: Path):
    """When card_sizing_review is on and Claude says SPLIT, the card is held."""
    env = _setup_env(tmp_path)
    _write_flags(env["flags_path"], "kanban_orchestrator: true\ncard_sizing_review: on\n")
    _write_card(env["tasks_dir"], "factory-05", textwrap.dedent("""
        # factory-05
        Order: 5
        Build login screen, API endpoint, DB migration and tests.
        - edit app/ui/Login.tsx
        - edit app/api/auth.ts
        - add db/migrations/001.sql
        - add tests/test_auth.py
        - update README.md
        - wire CI workflow
        - handle oauth token refresh
    """).strip())

    res = tick(
        tasks_dir=env["tasks_dir"],
        jobs_dir=env["jobs_dir"],
        scripts_dir=env["scripts_dir"],
        flags_path=env["flags_path"],
        state_dir=env["state_dir"],
        runner=_fake_runner,
        merged_cards_override={"factory-22"},
        claude_fn=lambda text: "SPLIT",
    )
    assert res.get("status") == "held"
    assert res.get("card") == "factory-05"
    assert os.path.exists(os.path.join(env["tasks_dir"], "factory-05.hold"))


def test_tick_held_card_never_auto_released(tmp_path: Path):
    """After a SPLIT hold, later ticks neither dispatch nor re-review the card."""
    env = _setup_env(tmp_path)
    _write_flags(env["flags_path"], "kanban_orchestrator: true\ncard_sizing_review: on\n")
    _write_card(env["tasks_dir"], "factory-05", "# factory-05\nOrder: 5\nBig card.\n")
    spy = _Spy(SPLIT_OUTPUT)
    kwargs = dict(
        tasks_dir=env["tasks_dir"],
        jobs_dir=env["jobs_dir"],
        scripts_dir=env["scripts_dir"],
        flags_path=env["flags_path"],
        state_dir=env["state_dir"],
        runner=_fake_runner,
        merged_cards_override={"factory-22"},
        claude_fn=spy,
    )
    assert tick(**kwargs).get("status") == "held"
    assert len(spy.calls) == 1

    for _ in range(2):
        res = tick(**kwargs)
        assert res.get("status") != "started"
        assert res.get("card") != "factory-05"
    assert len(spy.calls) == 1  # held card is not reviewed again
    assert os.path.exists(os.path.join(env["tasks_dir"], "factory-05.hold"))


def test_tick_hold_write_failure_does_not_report_held(tmp_path: Path, monkeypatch):
    """If the proposal/hold write fails, tick does not claim 'held'."""
    env = _setup_env(tmp_path)
    _write_flags(env["flags_path"], "kanban_orchestrator: true\ncard_sizing_review: on\n")
    _write_card(env["tasks_dir"], "factory-05", "# factory-05\nOrder: 5\nBig card.\n")
    monkeypatch.setattr(card_sizing_review, "_write_proposal", lambda *a, **k: None)

    res = tick(
        tasks_dir=env["tasks_dir"],
        jobs_dir=env["jobs_dir"],
        scripts_dir=env["scripts_dir"],
        flags_path=env["flags_path"],
        state_dir=env["state_dir"],
        runner=_fake_runner,
        merged_cards_override={"factory-22"},
        claude_fn=lambda text: SPLIT_OUTPUT,
    )
    assert res.get("status") != "held"
    assert not os.path.exists(os.path.join(env["tasks_dir"], "factory-05.hold"))


@pytest.mark.parametrize("output", [None, "", "I think it is fine."])
def test_review_card_unavailable_is_marked_unreviewed(tmp_path: Path, output):
    """No parseable verdict -> fail open, but reported as not reviewed."""
    flags_path = str(tmp_path / "flags.yaml")
    _write_flags(flags_path, "card_sizing_review: on\n")
    _write_card(str(tmp_path / "tasks"), "factory-10", "# factory-10\n")

    result = card_sizing_review.review_card(
        "factory-10", str(tmp_path / "tasks"), flags_path,
        claude_fn=lambda text: output,
    )
    assert result["status"] == "ok"
    assert result["reviewed"] is False
    assert "unavailable" in result["reason"]
    assert not os.path.exists(str(tmp_path / "tasks" / "factory-10.hold"))


def test_parse_review():
    assert card_sizing_review.parse_review("VERDICT: OK") == ("OK", "")
    assert card_sizing_review.parse_review("SPLIT") == ("SPLIT", "")
    verdict, rest = card_sizing_review.parse_review(SPLIT_OUTPUT)
    assert verdict == "SPLIT"
    assert rest.startswith("### factory-10-a")
    assert card_sizing_review.parse_review("VERDICT: MAYBE") == (None, "")


def test_claude_cli_runs_with_tools_disabled(monkeypatch):
    """The real CLI call disables all tools and returns raw output."""
    seen = {}

    def fake_run(cmd, **kw):
        seen["cmd"] = cmd
        seen["input"] = kw["input"]
        return type("P", (), {"stdout": "VERDICT: OK\n", "returncode": 0})()

    monkeypatch.setattr(card_sizing_review.subprocess, "run", fake_run)
    out = card_sizing_review._claude_review_card("# factory-10\n")
    assert out == "VERDICT: OK\n"
    assert seen["cmd"] == ["claude", "-p", "--tools", ""]
    assert seen["input"].endswith("# factory-10\n")

    def boom(cmd, **kw):
        raise FileNotFoundError("claude")

    monkeypatch.setattr(card_sizing_review.subprocess, "run", boom)
    assert card_sizing_review._claude_review_card("x") is None


def test_review_card_missing_tasks_dir(tmp_path: Path):
    """When tasks_dir doesn't exist, review_card handles gracefully."""
    flags_path = str(tmp_path / "flags.yaml")
    _write_flags(flags_path, "card_sizing_review: on\n")

    result = card_sizing_review.review_card(
        "factory-10",
        str(tmp_path / "nonexistent"),
        flags_path,
    )
    assert result["status"] == "error"


def test_review_card_empty_text(tmp_path: Path):
    """An empty card text should not trigger a split."""
    flags_path = str(tmp_path / "flags.yaml")
    _write_flags(flags_path, "card_sizing_review: on\n")
    _write_card(str(tmp_path / "tasks"), "factory-10", "# factory-10\n")

    result = card_sizing_review.review_card(
        "factory-10",
        str(tmp_path / "tasks"),
        flags_path,
        claude_fn=lambda text: "OK",
    )
    assert result["status"] == "ok"
