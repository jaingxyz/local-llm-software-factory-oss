"""Tests for factory/selftune/tuner.py — per-engine cap tuner and policy classes.

Covers:
  - percentile (nearest-rank), margin, OOM clamp
  - min-sample fallback to static cap
  - ranking (approval rate desc, OOM rate asc, median duration asc,
    insufficient-sample engines last)
  - BanditPolicy EnginePolicy interface (factory-48b)
  - RulesPolicy.rank() / recommend()
"""
from __future__ import annotations

import pytest

from factory.selftune.telemetry import build_row
from factory.selftune.tuner import (
    BanditPolicy,
    EnginePolicy,
    EngineRecommendation,
    RulesPolicy,
    _compute_learned_cap,
    _median,
    _percentile,
    learn,
)


# ── helpers ──────────────────────────────────────────────────────────────

_STATUS = {"ok": "done", "failed": "failed engine=strands rc=137"}


def _row(
    engine: str = "hermes",
    status: str = "ok",
    prompt_tokens_peak: int | None = None,
    duration_s: float | None = None,
    crash_class: str | None = None,
    verdict: str | None = None,
) -> dict:
    """Build a schema-v1 row via telemetry.build_row with real vocabulary.

    ``status="ok"`` maps to ``done`` + ``APPROVE``; ``"failed"`` maps to a
    ``failed engine=…`` status with verdict ``NONE``.  Any other status is
    passed through verbatim.
    """
    if verdict is None:
        verdict = "APPROVE" if status == "ok" else "NONE"
    return build_row(
        card="factory-x", round=1, engine=engine,
        status=_STATUS.get(status, status), verdict=verdict,
        duration_s=duration_s, prompt_tokens_peak=prompt_tokens_peak,
        crash_class=crash_class,
    )


# ── _percentile ──────────────────────────────────────────────────────────

class TestPercentile:
    """Nearest-rank percentile tests."""

    def test_single_value(self):
        assert _percentile([4096], 90) == 4096

    def test_even_list_p50(self):
        vals = [1000, 2000, 3000, 4000]
        assert _percentile(vals, 50) == 2000  # rank = ceil(0.5*4) = 2, index 1

    def test_even_list_p90(self):
        vals = [1000, 2000, 3000, 4000]
        assert _percentile(vals, 90) == 4000  # rank = ceil(0.9*4) = 4

    def test_odd_list_p90(self):
        vals = [1000, 2000, 3000, 4000, 5000]
        assert _percentile(vals, 90) == 5000  # rank = ceil(0.9*5) = 5

    def test_empty(self):
        assert _percentile([], 90) == 0

    def test_p100(self):
        assert _percentile([100, 200, 300], 100) == 300

    def test_p10(self):
        vals = [1000, 2000, 3000, 4000, 5000]
        assert _percentile(vals, 10) == 1000  # rank = ceil(0.1*5) = 1


# ── _median ──────────────────────────────────────────────────────────────

class TestMedian:
    def test_odd(self):
        assert _median([1.0, 2.0, 3.0]) == 2.0

    def test_even(self):
        assert _median([1.0, 2.0, 3.0, 4.0]) == 2.5

    def test_single(self):
        assert _median([42.0]) == 42.0

    def test_empty(self):
        assert _median([]) == 0.0


# ── _compute_learned_cap ─────────────────────────────────────────────────

class TestComputeLearnedCap:
    """Test the core cap computation logic."""

    def test_basic_p90_with_margin(self):
        """p90 of [1000, 2000, 3000, 4000, 5000] = 5000, margin 0.10 => 4500."""
        rec = _compute_learned_cap(
            "test",
            [1000, 2000, 3000, 4000, 5000],
            [],
            90.0,
            0.10,
            5,
        )
        assert rec.cap == 4500  # floor(5000 * 0.9) = 4500
        assert rec.n == 5
        assert rec.cap_source == "learned"
        assert "p90=5000" in rec.why
        assert "n=5" in rec.why

    def test_floored_to_1024(self):
        """When p90 * (1-margin) < 1024, cap is 1024."""
        rec = _compute_learned_cap(
            "test",
            [500, 600, 700],
            [],
            90.0,
            0.10,
            5,
        )
        # p90 of [500, 600, 700] = 700, 700*0.9 = 630, floored to 1024
        assert rec.cap == 1024
        assert "floored to 1024" in rec.why

    def test_oom_clamp(self):
        """Cap is clamped DOWN to 0.9 * lowest OOM peak when OOMs exist."""
        rec = _compute_learned_cap(
            "test",
            [1000, 2000, 10000],
            [8000, 10000],
            90.0,
            0.10,
            5,
        )
        # p90 of [1000, 2000, 10000] = 10000, 10000*0.9 = 9000
        # lowest OOM = 8000, 0.9*8000 = 7200
        # cap = min(9000, 7200) = 7200 (clamped down)
        assert rec.cap == 7200
        assert "clamped to 0.9*8000=7200" in rec.why

    def test_oom_clamp_not_triggered(self):
        """When learned cap < 0.9 * lowest OOM, no clamping."""
        rec = _compute_learned_cap(
            "test",
            [1000, 2000, 3000, 4000, 5000],
            [10000, 12000],
            90.0,
            0.10,
            5,
        )
        # p90 = 5000, 5000*0.9 = 4500
        # lowest OOM = 10000, 0.9*10000 = 9000
        # cap = min(4500, 9000) = 4500 (no clamping needed)
        assert rec.cap == 4500
        assert "clamped" not in rec.why

    def test_no_oom_tokens(self):
        """No OOM tokens => no clamping."""
        rec = _compute_learned_cap(
            "test",
            [4096, 8192, 16384],
            [],
            90.0,
            0.10,
            5,
        )
        # p90 of [4096, 8192, 16384] = 16384, 16384*0.9 = 14745
        assert rec.cap == 14745
        assert "clamped" not in rec.why

    def test_empty_success_tokens(self):
        """No successful tokens => cap 0."""
        rec = _compute_learned_cap(
            "test",
            [],
            [8000],
            90.0,
            0.10,
            5,
        )
        assert rec.cap == 0
        assert rec.n == 0

    def test_oom_clamp_with_floor(self):
        """When floor(1024) > 0.9*lowest_oom, the floor wins."""
        rec = _compute_learned_cap(
            "test",
            [100, 200, 300],
            [1000],
            90.0,
            0.10,
            5,
        )
        # p90=300, 300*0.9=270, floor to 1024
        # 0.9*1000=900, 1024 > 900 => clamped to 900
        assert rec.cap == 900
        assert "clamped" in rec.why

    def test_why_reports_raw_p90(self):
        """The why string reports the raw p90 before floor/clamp."""
        rec = _compute_learned_cap(
            "test",
            [1000, 2000, 3000, 4000, 5000],
            [],
            90.0,
            0.10,
            5,
        )
        assert "p90=5000" in rec.why
        # The raw value before floor/clamp is 4500
        assert "4500" in rec.why


# ── learn() ──────────────────────────────────────────────────────────────

class TestLearn:
    """Integration tests for the learn() function."""

    def test_empty_rows(self):
        assert learn([], {}) == []

    def test_single_engine_success(self):
        """One engine, enough successful samples => learned cap."""
        rows = [_row("hermes", "ok", prompt_tokens_peak=pt) for pt in [1000, 2000, 3000, 4000, 5000]]
        recs = learn(rows, {})
        assert len(recs) == 1
        assert recs[0].engine == "hermes"
        assert recs[0].cap_source == "learned"
        assert recs[0].n == 5

    def test_min_sample_fallback_static(self):
        """Fewer than min_samples successful samples => static cap."""
        rows = [_row("hermes", "ok", prompt_tokens_peak=pt) for pt in [1000, 2000]]
        recs = learn(rows, {"hermes": 8192}, min_samples=5)
        assert len(recs) == 1
        assert recs[0].engine == "hermes"
        assert recs[0].cap == 8192
        assert recs[0].cap_source == "static"
        assert "static cap" in recs[0].why
        assert "only 2 successful samples" in recs[0].why

    def test_static_cap_missing_engine_has_no_cap(self):
        """Engine with no static cap and insufficient samples => cap None, source none."""
        rows = [_row("hermes", "ok", prompt_tokens_peak=1000)]
        recs = learn(rows, {})
        assert len(recs) == 1
        assert recs[0].engine == "hermes"
        assert recs[0].cap is None
        assert recs[0].cap_source == "none"

    def test_multiple_engines_ranking(self):
        """Engines ranked by approval rate desc, OOM rate asc, median duration asc."""
        rows = (
            _row("hermes", "ok", prompt_tokens_peak=pt) for pt in [1000, 2000, 3000, 4000]
        )
        rows = list(rows) + [_row("hermes", "failed", prompt_tokens_peak=8000, crash_class="oom")]
        rows += [
            # claude: 5/5 ok (100% approval), 0 OOM
            _row("claude", "ok", prompt_tokens_peak=pt) for pt in [1000, 2000, 3000, 4000, 5000]
        ]
        recs = learn(rows, {"hermes": 8192, "claude": 16384})
        # claude should be first (higher approval rate)
        assert recs[0].engine == "claude"
        assert recs[1].engine == "hermes"

    def test_oom_rate_breaks_tie(self):
        """Same approval rate => lower OOM rate wins."""
        rows = (
            _row("a", "ok", prompt_tokens_peak=pt) for pt in [1000, 2000, 3000, 4000, 5000]
        )
        rows = list(rows) + [
            _row("a", "failed", prompt_tokens_peak=8000, crash_class="oom"),
        ]
        rows += [
            _row("b", "ok", prompt_tokens_peak=pt) for pt in [1000, 2000, 3000, 4000, 5000]
        ]
        rows += [
            _row("b", "failed", prompt_tokens_peak=8000, crash_class="oom"),
            _row("b", "failed", prompt_tokens_peak=9000, crash_class="oom"),
        ]
        recs = learn(rows, {})
        # Both have 5/6 = 83.3% approval, but a has 1/6 OOM vs b 2/6 OOM
        assert recs[0].engine == "a"
        assert recs[1].engine == "b"

    def test_insufficient_sample_engines_last(self):
        """Engines with < min_samples successful samples appear last in static order."""
        rows = (
            _row("good", "ok", prompt_tokens_peak=pt) for pt in [1000, 2000, 3000, 4000, 5000]
        )
        rows = list(rows) + [
            _row("bad", "ok", prompt_tokens_peak=1000),
        ]
        recs = learn(rows, {"good": 8192, "bad": 4096}, min_samples=5)
        assert recs[0].engine == "good"
        assert recs[0].cap_source == "learned"
        assert recs[1].engine == "bad"
        assert recs[1].cap_source == "static"

    def test_insufficient_engines_partitioned_correctly(self):
        """An insufficient engine with 100% approval must not outrank a
        sufficient engine with 80% approval."""
        # insuf: 4/4 approved (100%) but only 4 samples (< min_samples)
        rows = [_row("insuf", "ok", prompt_tokens_peak=pt) for pt in [1000, 2000, 3000, 4000]]
        # suf: 5/6 approved (83%), 1 OOM, 5 samples (sufficient)
        rows += [_row("suf", "ok", prompt_tokens_peak=pt) for pt in [1000, 2000, 3000, 4000, 5000]]
        rows += [_row("suf", "failed", prompt_tokens_peak=8000, crash_class="oom")]
        recs = learn(rows, {"insuf": 4096, "suf": 8192}, min_samples=5)
        assert [r.engine for r in recs] == ["suf", "insuf"]
        assert recs[0].cap_source == "learned"
        assert recs[1].cap_source == "static"

    def test_insufficient_tail_in_static_order(self):
        """Low-sample engines follow static_caps key order, not alphabetical;
        unknown engines come after, by name; engines with no rows still appear."""
        rows = [_row("strands", "ok", prompt_tokens_peak=1000)]
        rows += [_row("hermes", "ok", prompt_tokens_peak=1000)]
        rows += [_row("zeta", "ok", prompt_tokens_peak=1000)]
        rows += [_row("beta", "ok", prompt_tokens_peak=1000)]
        static = {"strands": 16384, "hermes": 8192, "agy": 4096}
        recs = learn(rows, static, min_samples=5)
        assert [r.engine for r in recs] == ["strands", "hermes", "agy", "beta", "zeta"]
        agy = recs[2]
        assert (agy.cap, agy.cap_source, agy.n) == (4096, "static", 0)
        assert recs[3].cap is None and recs[3].cap_source == "none"

    def test_static_engine_without_rows_in_policy_rank(self):
        """RulesPolicy.rank() includes static_caps engines that have no rows."""
        rows = [_row("hermes", "ok", prompt_tokens_peak=pt) for pt in [1000, 2000, 3000, 4000, 5000]]
        policy = RulesPolicy(static_caps={"strands": 16384, "hermes": 8192})
        assert policy.rank(rows) == ["hermes", "strands"]

    def test_window_truncation(self):
        """Only the last *window* rows are considered."""
        rows = [_row("hermes", "ok", prompt_tokens_peak=pt) for pt in range(1, 301)]
        recs = learn(rows, {}, window=100)
        # Only last 100 rows (101-300) => 100 samples, learned
        assert len(recs) == 1
        assert recs[0].cap_source == "learned"
        assert recs[0].n == 100

    def test_non_ok_status_not_counted_as_success(self):
        """Non-oom failures (failed/timeout) do NOT count as success."""
        rows = [_row("hermes", "ok", prompt_tokens_peak=pt) for pt in [1000, 2000, 3000, 4000, 5000]]
        rows += [_row("hermes", "failed", prompt_tokens_peak=6000, crash_class="timeout")]
        recs = learn(rows, {})
        assert recs[0].n == 5  # only 5 ok samples, timeout failure excluded

    def test_oom_fails_count_only_as_oom(self):
        """OOM failures count as OOM, not success."""
        rows = [_row("hermes", "ok", prompt_tokens_peak=pt) for pt in [1000, 2000, 3000, 4000, 5000]]
        rows += [_row("hermes", "failed", prompt_tokens_peak=4800, crash_class="oom")]
        recs = learn(rows, {})
        assert recs[0].n == 5  # only 5 successful (approved) samples
        # p90=5000, 5000*0.9=4500, 0.9*4800=4320, cap=min(4500,4320)=4320
        assert recs[0].cap == 4320
        assert "clamped" in recs[0].why

    def test_oom_counted_for_any_status(self):
        """crash_class oom counts as OOM for aborted/failed-engine statuses too,
        including classify_failure's "... (oom)" form, and even if approved."""
        rows = [_row("hermes", "ok", prompt_tokens_peak=pt) for pt in [1000, 2000, 3000, 4000, 5000]]
        rows += [_row("hermes", "aborted watchdog-timeout", prompt_tokens_peak=4800,
                      crash_class="timeout (oom)")]
        rows += [_row("hermes", "done", verdict="APPROVE", prompt_tokens_peak=4000,
                      crash_class="oom")]
        recs = learn(rows, {})
        assert recs[0].n == 5
        assert recs[0].cap == 3600  # 0.9 * lowest OOM peak 4000

    def test_changes_requested_not_success(self):
        """CHANGES REQUESTED / NONE verdicts are not approvals."""
        rows = [_row("hermes", "ok", prompt_tokens_peak=pt) for pt in [1000, 2000, 3000, 4000, 5000]]
        rows += [_row("hermes", "done", verdict="CHANGES REQUESTED", prompt_tokens_peak=9000)]
        rows += [_row("hermes", "failed empty round", verdict="NONE", prompt_tokens_peak=9000)]
        recs = learn(rows, {})
        assert recs[0].n == 5
        assert recs[0].cap == 4500

    def test_lower_approve_rate_ranks_lower(self):
        """CHANGES REQUESTED rounds lower the approve rate."""
        rows = [_row("a", "ok", prompt_tokens_peak=pt) for pt in [1000, 2000, 3000, 4000, 5000]]
        rows += [_row("a", "done", verdict="CHANGES REQUESTED") for _ in range(3)]
        rows += [_row("b", "ok", prompt_tokens_peak=pt) for pt in [1000, 2000, 3000, 4000, 5000]]
        assert [r.engine for r in learn(rows, {})] == ["b", "a"]

    def test_verdict_case_insensitive(self):
        """Lower-case 'approve' still counts as an approval."""
        rows = [_row("hermes", "done", verdict="approve", prompt_tokens_peak=pt)
                for pt in [1000, 2000, 3000, 4000, 5000]]
        recs = learn(rows, {})
        assert recs[0].cap_source == "learned"
        assert recs[0].n == 5

    def test_no_engine_field_skipped(self):
        """Rows without an 'engine' field are skipped."""
        rows = [{"status": "done", "verdict": "APPROVE"}]
        assert learn(rows, {}) == []

    def test_null_prompt_tokens_peak_ignored(self):
        """Rows with null prompt_tokens_peak don't contribute to success_tokens."""
        rows = [_row("hermes", "ok", prompt_tokens_peak=pt) for pt in [1000, 2000, 3000, 4000, 5000]]
        rows += [_row("hermes", "ok", prompt_tokens_peak=None)]  # no peak data
        recs = learn(rows, {})
        assert recs[0].n == 5  # only 5 with valid peaks

    def test_different_percentile(self):
        """Test with pct=50 (median)."""
        rows = [_row("hermes", "ok", prompt_tokens_peak=pt) for pt in [1000, 2000, 3000, 4000, 5000]]
        recs = learn(rows, {}, pct=50.0)
        # p50 of [1000, 2000, 3000, 4000, 5000] = 3000, 3000*0.9 = 2700
        assert recs[0].cap == 2700
        assert "p50=3000" in recs[0].why

    def test_different_margin(self):
        """Test with margin=0.20 (20%)."""
        rows = [_row("hermes", "ok", prompt_tokens_peak=pt) for pt in [1000, 2000, 3000, 4000, 5000]]
        recs = learn(rows, {}, margin=0.20)
        # p90 = 5000, 5000*0.8 = 4000
        assert recs[0].cap == 4000
        assert "p90=5000" in recs[0].why
        assert "20%" in recs[0].why

    def test_margin_not_rounded_in_why(self):
        rows = [_row("hermes", "ok", prompt_tokens_peak=pt) for pt in [1000, 2000, 3000, 4000, 5000]]
        recs = learn(rows, {}, margin=0.125)
        assert "12.5%" in recs[0].why

    def test_margin_zero(self):
        """margin=0 => no reduction."""
        rows = [_row("hermes", "ok", prompt_tokens_peak=pt) for pt in [1000, 2000, 3000, 4000, 5000]]
        recs = learn(rows, {}, margin=0.0)
        # p90 = 5000, 5000*1.0 = 5000
        assert recs[0].cap == 5000

    def test_recommendation_has_why_string(self):
        """Every recommendation has a descriptive why string."""
        rows = [_row("hermes", "ok", prompt_tokens_peak=pt) for pt in [1000, 2000, 3000, 4000, 5000]]
        recs = learn(rows, {})
        assert recs[0].why  # non-empty
        assert "p90=" in recs[0].why
        assert "n=" in recs[0].why

    def test_min_samples_checks_tokens_not_rows(self):
        """min_samples checks len(success_tokens), not total success count."""
        # 5 ok rows but only 2 have prompt_tokens_peak
        rows = [
            _row("hermes", "ok", prompt_tokens_peak=pt) for pt in [1000, 2000]
        ]
        rows += [_row("hermes", "ok", prompt_tokens_peak=None) for _ in range(3)]
        recs = learn(rows, {"hermes": 8192}, min_samples=5)
        # Only 2 successful tokens < 5 => static fallback
        assert recs[0].cap_source == "static"
        assert recs[0].n == 2

    def test_all_null_peaks_falls_back_to_static(self):
        """Approved rows with null peaks (non-strands) => static cap, n=0."""
        rows = [_row("hermes", "ok", prompt_tokens_peak=None) for _ in range(10)]
        recs = learn(rows, {"hermes": 8192})
        assert len(recs) == 1
        assert recs[0].cap == 8192
        assert recs[0].cap_source == "static"
        assert recs[0].n == 0


# ── EnginePolicy abstract base ───────────────────────────────────────────

class TestEnginePolicy:
    def test_abstract_methods_raise(self):
        policy = EnginePolicy()
        with pytest.raises(NotImplementedError):
            policy.name
        with pytest.raises(NotImplementedError):
            policy.rank([])
        with pytest.raises(NotImplementedError):
            policy.recommend([])


# ── RulesPolicy ──────────────────────────────────────────────────────────

class TestRulesPolicy:
    """Tests for the RulesPolicy concrete implementation."""

    def test_name(self):
        assert RulesPolicy().name == "rules"

    def test_rank_returns_engine_names(self):
        rows = [_row("hermes", "ok", prompt_tokens_peak=pt) for pt in [1000, 2000, 3000, 4000, 5000]]
        rows += [_row("claude", "ok", prompt_tokens_peak=pt) for pt in [1000, 2000, 3000, 4000, 5000]]
        policy = RulesPolicy(static_caps={"hermes": 8192, "claude": 16384})
        names = policy.rank(rows)
        assert isinstance(names, list)
        assert "hermes" in names
        assert "claude" in names

    def test_recommend_returns_recommendations(self):
        rows = [_row("hermes", "ok", prompt_tokens_peak=pt) for pt in [1000, 2000, 3000, 4000, 5000]]
        policy = RulesPolicy(static_caps={"hermes": 8192})
        recs = policy.recommend(rows)
        assert len(recs) == 1
        assert recs[0].engine == "hermes"
        assert recs[0].cap_source == "learned"

    def test_custom_parameters(self):
        """Custom min_samples, pct, margin, window."""
        rows = [_row("hermes", "ok", prompt_tokens_peak=pt) for pt in [1000, 2000, 3000, 4000, 5000]]
        policy = RulesPolicy(
            min_samples=3,
            pct=50.0,
            margin=0.20,
            window=100,
            static_caps={"hermes": 8192},
        )
        recs = policy.recommend(rows)
        assert len(recs) == 1
        assert recs[0].cap_source == "learned"
        # p50 of [1000, 2000, 3000, 4000, 5000] = 3000, 3000*0.8 = 2400
        assert recs[0].cap == 2400

    def test_empty_rows(self):
        policy = RulesPolicy()
        assert policy.rank([]) == []
        assert policy.recommend([]) == []


# ── BanditPolicy (factory-48b; filters + pick in tests/test_bandit_shadow.py) ──

class TestBanditPolicy:
    """BanditPolicy implements the EnginePolicy interface (no longer a stub)."""

    def test_name(self):
        assert BanditPolicy().name == "bandit"
        assert isinstance(BanditPolicy(), EnginePolicy)

    def test_rank_empty_history_keeps_arm_order(self):
        assert BanditPolicy().rank([]) == ["hermes", "strands", "agy", "claude"]

    def test_recommend_never_proposes_a_cap(self):
        recs = BanditPolicy().recommend([])
        assert [r.engine for r in recs] == ["hermes", "strands", "agy", "claude"]
        assert all(r.cap is None and r.cap_source == "none" for r in recs)
