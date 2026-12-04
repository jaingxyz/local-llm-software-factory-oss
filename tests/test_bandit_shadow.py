"""factory-48b (L1b): BanditPolicy filters/pick and the bandit shadow hook.

Covers the data-class / kill-switch / budget / breaker / headroom filters, the
epsilon-greedy pick, the off no-op, the live refusal, row persistence under
state/learn/bandit-shadow.jsonl and the decider_shadow CLI wiring (routing and
exit code unchanged).
"""
from __future__ import annotations

import json
import random
from pathlib import Path

import pytest

from factory.flags import bandit_mode
from factory.learn import bandit_shadow
from factory.learn.bandit_shadow import BanditLiveRefused, run_bandit_shadow, shadow_path
from factory.runner import decider_shadow
from factory.selftune.tuner import BanditContext, BanditPolicy

O = "O"


def _ctx(**kw) -> BanditContext:
    base = dict(data_class=O, breaker_states={}, killed=False, paid_budget_usd=0.0,
                antigravity_enabled=False, headroom_ok=None)
    base.update(kw)
    return BanditContext(**base)


def _hist(engine: str, ok: int, bad: int, data_class: str = O) -> list:
    rows = [{"engine": engine, "data_class": data_class, "tests_rc": 0,
             "claude_verdict": "APPROVE"} for _ in range(ok)]
    rows += [{"engine": engine, "data_class": data_class, "tests_rc": 1,
              "claude_verdict": "CHANGES_REQUESTED"} for _ in range(bad)]
    return rows


# ── policy filters ────────────────────────────────────────────────────────

class TestFilters:
    @pytest.mark.parametrize("dc", ["P", "p", "", None, "class-P", "typo"])
    def test_non_class_o_gets_no_pick(self, dc):
        c = BanditPolicy(epsilon=0).choose(_hist("strands", 5, 0), _ctx(data_class=dc))
        assert c.engine is None and c.filtered == "class-P" and c.pool == ()

    @pytest.mark.parametrize("dc", ["O", "o", "class-O", "class_o"])
    def test_class_o_spellings_pass(self, dc):
        assert BanditPolicy(epsilon=0).choose([], _ctx(data_class=dc)).engine == "hermes"

    def test_kill_switch_keeps_only_local_engines(self):
        pool, excluded, _ = BanditPolicy().eligible(
            _ctx(killed=True, paid_budget_usd=5, antigravity_enabled=True))
        assert pool == ("hermes", "strands")
        assert excluded == {"agy": "kill switch", "claude": "kill switch"}

    def test_zero_budget_excludes_paid_agy(self):
        pool, excluded, _ = BanditPolicy().eligible(_ctx(antigravity_enabled=True))
        assert "agy" not in pool and excluded["agy"] == "budget $0"

    def test_budget_and_antigravity_admit_agy(self):
        pool, _, _ = BanditPolicy().eligible(_ctx(antigravity_enabled=True, paid_budget_usd=1))
        assert "agy" in pool

    def test_antigravity_off_excludes_agy_even_with_budget(self):
        pool, excluded, _ = BanditPolicy().eligible(_ctx(paid_budget_usd=1))
        assert "agy" not in pool and excluded["agy"] == "antigravity off"

    @pytest.mark.parametrize("state", ["open", "half_open"])
    def test_breaker_excludes_engine(self, state):
        pool, excluded, _ = BanditPolicy().eligible(_ctx(breaker_states={"strands": state}))
        assert "strands" not in pool and excluded["strands"] == f"breaker {state}"

    def test_closed_breaker_keeps_engine(self):
        pool, _, _ = BanditPolicy().eligible(_ctx(breaker_states={"strands": "closed"}))
        assert "strands" in pool

    def test_antigravity_breaker_alias(self):
        pool, _, _ = BanditPolicy().eligible(_ctx(
            antigravity_enabled=True, paid_budget_usd=1, breaker_states={"antigravity": "open"}))
        assert "agy" not in pool

    def test_low_headroom_excludes_local_coders(self):
        pool, _, _ = BanditPolicy().eligible(_ctx(headroom_ok=False))
        assert pool == ("claude",)

    def test_everything_excluded_is_empty_pool(self):
        c = BanditPolicy().choose([], _ctx(killed=True, headroom_ok=False))
        assert c.engine is None and c.filtered == "empty-pool"


# ── policy pick ───────────────────────────────────────────────────────────

class TestPick:
    def test_greedy_picks_best_smoothed_rate(self):
        hist = _hist("hermes", 1, 4) + _hist("strands", 4, 1)
        c = BanditPolicy(epsilon=0).choose(hist, _ctx())
        assert c.engine == "strands" and not c.explored

    def test_greedy_respects_filters(self):
        hist = _hist("strands", 9, 0)
        c = BanditPolicy(epsilon=0).choose(hist, _ctx(breaker_states={"strands": "open"}))
        assert c.engine != "strands"

    def test_class_p_history_is_not_learned(self):
        hist = _hist("strands", 9, 0, data_class="P") + _hist("hermes", 1, 0)
        assert BanditPolicy().stats(hist)["strands"].n == 0
        assert BanditPolicy(epsilon=0).choose(hist, _ctx()).engine == "hermes"

    def test_explore_stays_in_pool(self):
        for seed in range(20):
            c = BanditPolicy(epsilon=1).choose([], _ctx(killed=True), rng=random.Random(seed))
            assert c.explored and c.engine in ("hermes", "strands")

    def test_seeded_rng_is_reproducible(self):
        p = BanditPolicy(epsilon=0.5)
        a = [p.choose([], _ctx(), rng=random.Random(7)).engine for _ in range(5)]
        b = [p.choose([], _ctx(), rng=random.Random(7)).engine for _ in range(5)]
        assert a == b

    def test_stats_are_not_accumulated_across_calls(self):
        p, hist = BanditPolicy(), _hist("hermes", 2, 1)
        p.choose(hist, _ctx())
        p.choose(hist, _ctx())
        assert p.stats(hist)["hermes"].n == 3


# ── flag ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("text,want", [
    ("", "off"), ("bandit: off\n", "off"), ("bandit: shadow\n", "shadow"),
    ("bandit: live\n", "live"), ("bandit: on\n", "off"), ("bandit: yes\n", "off"),
])
def test_bandit_mode(tmp_path, text, want):
    f = tmp_path / "flags.yaml"
    f.write_text(text)
    assert bandit_mode(str(f)) == want


def test_committed_flag_is_off():
    assert bandit_mode(str(Path(__file__).resolve().parents[1] / "config" / "factory-flags.yaml")) == "off"


# ── hook ──────────────────────────────────────────────────────────────────

@pytest.fixture
def root(tmp_path, monkeypatch):
    """A data root with config/, state/, tasks/ and no kill file."""
    monkeypatch.setenv("FACTORY_KILL_FILE", str(tmp_path / "no-KILL"))
    monkeypatch.delenv("FACTORY_LEARN_STATE_DIR", raising=False)
    (tmp_path / "config").mkdir()
    (tmp_path / "state").mkdir()
    (tmp_path / "tasks").mkdir()
    (tmp_path / "config" / "cost-caps.yaml").write_text(
        "kill_switch: off\ncaps: {per_card: {max_paid_usd: 0}}\n"
        "paid_paths: {antigravity_ai_credits_overage: off}\n")
    (tmp_path / "tasks" / "c-o.md").write_text("# c-o\nRepo: x. Data class: O. Engine: hermes\n")
    (tmp_path / "tasks" / "c-p.md").write_text("# c-p\nRepo: x. Data class: P.\n")
    return tmp_path


def _flags(root: Path, **kv) -> str:
    kv.setdefault("kill_switch", "off")
    p = root / "config" / "factory-flags.yaml"
    p.write_text("".join(f"{k}: {v}\n" for k, v in kv.items()))
    return str(p)


def _shadow_rows(root: Path) -> list:
    p = root / "state" / "learn" / "bandit-shadow.jsonl"
    return [json.loads(l) for l in p.read_text().splitlines()] if p.exists() else []


def _run(root, card="c-o", engine="hermes", **kw):
    return run_bandit_shadow(card, engine, flags_path=kw.pop("flags_path"),
                             tasks_dir=str(root / "tasks"), **kw)


class TestHook:
    def test_off_is_a_noop(self, root, monkeypatch):
        fp = _flags(root)  # no bandit key => off
        monkeypatch.setattr(bandit_shadow, "_read_history",
                            lambda *_: pytest.fail("off must not read history"))
        assert _run(root, flags_path=fp) is None
        assert not (root / "state" / "learn").exists()

    def test_live_is_refused_without_a_row(self, root):
        fp = _flags(root, bandit="live")
        with pytest.raises(BanditLiveRefused):
            _run(root, flags_path=fp)
        assert _shadow_rows(root) == []

    def test_shadow_class_o_writes_row_and_keeps_routing(self, root):
        fp = _flags(root, bandit="shadow")
        row = _run(root, engine="hermes", flags_path=fp, rng=random.Random(0))
        assert row["applied_engine"] == "hermes" and row["routing_changed"] is False
        assert row["bandit_engine"] in row["pool"]
        assert row["excluded"]["agy"] == "budget $0"
        assert _shadow_rows(root) == [row]

    def test_shadow_class_p_logs_ids_only(self, root):
        fp = _flags(root, bandit="shadow")
        row = _run(root, card="c-p", flags_path=fp)
        assert row["filtered"] == "class-P" and row["bandit_engine"] is None
        assert set(row) == {"ts", "card", "mode", "data_class", "applied_engine",
                            "bandit_engine", "filtered", "routing_changed"}

    def test_missing_task_file_fails_closed(self, root):
        fp = _flags(root, bandit="shadow")
        assert _run(root, card="unknown", flags_path=fp)["filtered"] == "class-P"

    def test_kill_switch_from_flags(self, root):
        fp = _flags(root, bandit="shadow", kill_switch="on")
        row = _run(root, flags_path=fp)
        assert row["killed"] is True and set(row["pool"]) <= {"hermes", "strands"}

    def test_kill_file(self, root, monkeypatch):
        (root / "KILL").write_text("")
        monkeypatch.setenv("FACTORY_KILL_FILE", str(root / "KILL"))
        row = _run(root, flags_path=_flags(root, bandit="shadow"))
        assert row["killed"] is True and "claude" not in row["pool"]

    def test_breakers_read_from_engine_health(self, root):
        (root / "state" / "engine_health.json").write_text(
            json.dumps({"claude": {"state": "open"}, "strands": {"state": "half_open"}}))
        row = _run(root, flags_path=_flags(root, bandit="shadow"))
        assert row["pool"] == ["hermes"]

    def test_paid_budget_read_from_cost_caps(self, root):
        (root / "config" / "cost-caps.yaml").write_text(
            "kill_switch: off\ncaps: {per_card: {max_paid_usd: 2}}\n"
            "paid_paths: {antigravity_ai_credits_overage: on}\n")
        row = _run(root, flags_path=_flags(root, bandit="shadow", antigravity="trial"))
        assert row["paid_budget_usd"] == 2.0 and "agy" in row["pool"]

    def test_history_read_from_l0_decisions(self, root):
        learn = root / "state" / "learn"
        learn.mkdir()
        lines = []
        for i in range(4):
            lines.append({"row_type": "routing_decision", "id": f"d{i}", "card": f"k{i}",
                          "data_class": "O", "engine": "claude"})
            lines.append({"row_type": "outcome", "decision_id": f"d{i}", "card": f"k{i}",
                          "data_class": "O", "tests_rc": 0, "claude_verdict": "APPROVE",
                          "provisional": False})
        (learn / "decisions.jsonl").write_text("\n".join(json.dumps(l) for l in lines) + "\nnot json\n")
        row = run_bandit_shadow("c-o", "hermes", flags_path=_flags(root, bandit="shadow"),
                                tasks_dir=str(root / "tasks"), epsilon=0)
        assert row["bandit_engine"] == "claude" and row["arms"]["claude"]["n"] == 4
        assert row["applied_engine"] == "hermes"

    def test_learn_dir_env_overrides_flags_root(self, root, tmp_path_factory, monkeypatch):
        main_learn = tmp_path_factory.mktemp("main") / "state" / "learn"
        monkeypatch.setenv("FACTORY_LEARN_STATE_DIR", str(main_learn))
        row = _run(root, flags_path=_flags(root, bandit="shadow"), rng=random.Random(0))
        assert shadow_path(_flags(root, bandit="shadow")) == main_learn / "bandit-shadow.jsonl"
        assert [json.loads(l) for l in (main_learn / "bandit-shadow.jsonl").read_text().splitlines()] == [row]
        assert _shadow_rows(root) == []  # nothing in the card worktree

    def test_explicit_state_dir_beats_env(self, root, tmp_path_factory, monkeypatch):
        monkeypatch.setenv("FACTORY_LEARN_STATE_DIR", str(tmp_path_factory.mktemp("env")))
        explicit = root / "explicit"
        _run(root, flags_path=_flags(root, bandit="shadow"), state_dir=str(explicit))
        assert (explicit / "bandit-shadow.jsonl").exists()


def test_factory_job_points_bandit_learn_dir_at_main_checkout():
    job = (Path(__file__).resolve().parents[1] / "ops" / "hermes" / "factory-job.sh").read_text()
    line = next(l for l in job.splitlines() if "-m factory.runner.decider_shadow" in l)
    assert '--learn-state-dir "${FACTORY_LEARN_STATE_DIR:-$R/state/learn}"' in line


def test_decider_cli_passes_learn_state_dir_to_bandit(root):
    main_learn = root / "main-learn"
    rc = decider_shadow.main(["--card", "c-o", "--engine", "hermes",
                              "--flags-path", _flags(root, bandit="shadow"),
                              "--tasks-dir", str(root / "tasks"),
                              "--learn-state-dir", str(main_learn)])
    assert rc == 0
    assert (main_learn / "bandit-shadow.jsonl").exists()
    assert _shadow_rows(root) == []


# ── decider_shadow CLI wiring ─────────────────────────────────────────────

def _cli(root, fp, engine="strands", card="c-o"):
    return decider_shadow.main(["--card", card, "--engine", engine, "--flags-path", fp,
                                "--tasks-dir", str(root / "tasks")])


class TestDeciderWiring:
    def test_bandit_shadow_runs_with_decider_off(self, root, capsys):
        rc = _cli(root, _flags(root, bandit="shadow", decider="off"))
        assert rc == 0
        assert "BANDIT SHADOW applied=strands" in capsys.readouterr().out
        rows = _shadow_rows(root)
        assert len(rows) == 1 and rows[0]["applied_engine"] == "strands"

    def test_bandit_off_writes_nothing(self, root, capsys):
        assert _cli(root, _flags(root, decider="off")) == 0
        assert "BANDIT" not in capsys.readouterr().out
        assert _shadow_rows(root) == []

    def test_bandit_live_refused_rc_unchanged(self, root, capsys):
        assert _cli(root, _flags(root, bandit="live", decider="off")) == 0
        assert "BANDIT SHADOW REFUSED" in capsys.readouterr().out
        assert _shadow_rows(root) == []

    def test_decider_refusal_rc_kept_and_bandit_still_runs(self, root):
        assert _cli(root, _flags(root, bandit="shadow", decider="on")) == 2
        assert len(_shadow_rows(root)) == 1

    def test_hook_error_is_swallowed(self, root, monkeypatch, capsys):
        def boom(*a, **k):
            raise RuntimeError("boom")
        monkeypatch.setattr(bandit_shadow, "run_bandit_shadow", boom)
        assert _cli(root, _flags(root, bandit="shadow", decider="off")) == 0
        assert "bandit shadow: skipped (boom)" in capsys.readouterr().err
