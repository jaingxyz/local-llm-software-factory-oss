"""factory-89: time-window filtering of the factory metrics dashboard.

Offline: reuses the factory-58 fixture world (tmp job/task dirs, fake git runner),
a tmp token ledger, and the plugin API loaded with a fake ``fastapi``.
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from factory.metrics import collector as col
from factory.metrics import token_ledger as _tl
from factory.metrics import window as win
from tests.test_factory_58_metrics import PLUGIN, REPO, T0, world  # noqa: F401  (world is a fixture)

DAY = 86400
NOW = T0 + 8 * DAY


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _ledger(state: Path, rows: list[dict]) -> None:
    with open(state / _tl.LEDGER_FILENAME, "w") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")


@pytest.fixture
def events(world):  # noqa: F811
    _ledger(world.state, [
        {"engine": "strands", "card": "factory-01-a", "round": 1, "prompt_tokens": 1000, "completion_tokens": 100,
         "ts": _iso(T0 + 300), "id": "a1"},
        {"engine": "agy", "card": "factory-02-b", "round": 1, "prompt_tokens": 50, "completion_tokens": 5,
         "model_host": "cloud", "ts": _iso(T0 + 7 * DAY + 100), "id": "b1"},
        {"engine": "strands", "card": "factory-03-c", "round": 1, "prompt_tokens": 7, "completion_tokens": 0,
         "ts": _iso(T0 + DAY), "id": "edge"},  # exactly at the end of a [T0, T0+1d) window
    ])
    cap = next(world.tasks.glob("*cap-raise*"))
    os.utime(cap, (T0 + 50, T0 + 50))
    # factory-92 transcript backfill: never read the host's real ~/.claude/projects
    world.src.claude_projects_dir = str(world.state / "no-claude-projects")
    snap = col.refresh(world.src, runner=world.git, now=NOW)
    ev = win.load_events(world.src.events_path())
    assert ev is not None
    return ev, snap


def _view(ev, lo, hi, rng="custom"):
    return win.window_view(ev, win.Window(rng, lo, hi), now=NOW)


# --------------------------------------------------------------------------- parsing / validation

class TestParseWindow:
    def test_no_params_and_all_mean_no_window(self):
        assert win.parse_window() is None
        assert win.parse_window("", "", "") is None
        assert win.parse_window("all") is None
        assert win.parse_window("ALL") is None

    @pytest.mark.parametrize("r,span", [("1h", 3600), ("6h", 21600), ("24h", DAY), ("7d", 7 * DAY), ("30d", 30 * DAY)])
    def test_presets_end_now(self, r, span):
        w = win.parse_window(r.upper(), now=NOW)
        assert (w.range, w.lo, w.hi) == (r, NOW - span, NOW)

    def test_preset_anchored_by_to_or_from(self):
        w = win.parse_window("24h", to="2026-11-22T00:00:00Z", now=NOW)
        assert w.hi - w.lo == DAY and w.hi == datetime(2026, 11, 22, tzinfo=timezone.utc).timestamp()
        w = win.parse_window("1h", from_="2026-11-22T00:00:00Z", now=NOW)
        assert w.hi - w.lo == 3600 and w.lo == datetime(2026, 11, 22, tzinfo=timezone.utc).timestamp()

    def test_custom_from_to_and_open_ends(self):
        w = win.parse_window(None, "2026-11-20T00:00:00+00:00", "2026-11-22T00:00:00Z")
        assert w.range == "custom" and w.hi - w.lo == 2 * DAY
        assert win.parse_window(from_="2026-11-20").hi is None
        assert win.parse_window(to="2026-11-20").lo is None

    def test_naive_times_are_pacific(self):
        # datetime-local value from the UI: 09:00 PST on 22 Nov = 17:00 UTC
        w = win.parse_window(from_="2026-11-22T09:00", to="2026-11-22T10:00")
        assert w.lo == datetime(2026, 11, 22, 17, tzinfo=timezone.utc).timestamp()
        # summer: PDT (UTC-7)
        w = win.parse_window(from_="2026-07-01T09:00")
        assert w.lo == datetime(2026, 7, 1, 16, tzinfo=timezone.utc).timestamp()

    @pytest.mark.parametrize("kw", [
        {"range_": "2w"}, {"range_": "24h; rm -rf"}, {"from_": "yesterday"}, {"to": "2026-13-45T00:00"},
        {"from_": "2026-11-22T10:00", "to": "2026-11-22T10:00"},           # empty window
        {"from_": "2026-11-23T00:00", "to": "2026-11-22T00:00"},           # reversed
        {"range_": "all", "from_": "2026-11-22T00:00"},
        {"range_": "24h", "from_": "2026-11-21T00:00", "to": "2026-11-22T00:00"},
        {"from_": "1990-01-01T00:00"}, {"from_": "2" * 80},
    ])
    def test_bad_input_is_400(self, kw):
        with pytest.raises(win.WindowError) as e:
            win.parse_window(**kw)
        assert e.value.status == 400


# --------------------------------------------------------------------------- filtering

def test_in_window_is_half_open():
    assert col.in_window(10, (10, 20)) and not col.in_window(20, (10, 20))
    assert col.in_window(5, (None, 20)) and col.in_window(50, (10, None))
    assert not col.in_window(None, (None, None)) and col.in_window(None, None)


def test_last_week_window_counts_only_that_week(events):
    ev, full = events
    v = _view(ev, T0 + 7 * DAY, NOW, "7d")
    hl = v["headline"]
    assert hl["merged_prs"] == 1 and hl["cards_merged"] == 1
    assert hl["rounds_total"] == 1 and hl["approvals"] == 1 and hl["reviewed_rounds"] == 1
    assert hl["empty_rounds"] == 0 and hl["failed_rounds"] == 0
    # states stay "as of now"
    assert (hl["cards_in_progress"], hl["cards_held"], hl["cards_queued"]) == (1, 1, 1)
    assert v["cards"]["states"] == full["cards"]["states"]
    assert [r["card"] for r in v["cards"]["table"]] == ["factory-02-b"]
    assert v["cards"]["table"][0]["rounds_in_window"] == 1 and v["cards"]["table"][0]["merged_in_window"]
    assert set(v["engines"]) == {"agy"} and v["reviews"] == {"claude": {"APPROVE": 1}}
    assert v["interventions"]["round_failures"] == {} and v["interventions"]["human_requested_reruns"] == 0
    assert v["interventions"]["cap_raises"] == 0 and v["interventions"]["cloud_assist_prs"] == 0
    assert v["rounds"]["first_round"] == {"reviewed": 1, "approved": 1, "rate": 1.0}
    assert v["lines"]["total_added"] == 30 and v["lines"]["merged_cards"] == 1
    assert [t["passed"] for t in v["tests_growth"]] == [130]
    # tokens: only the agy row, plus (factory-92) the no-usage Claude reviewer row of card B r1
    tv = v["tokens"]["view"]
    assert set(tv["by_class"]) == {"agy", "claude"} and tv["by_class"]["agy"]["total"] == 55
    assert tv["by_class"]["claude"]["total"] == 0 and tv["by_class"]["claude"]["missing_calls"] == 1
    assert [c["card"] for c in tv["cards"]] == ["factory-02-b"]


def test_first_day_window(events):
    ev, _ = events
    v = _view(ev, T0, T0 + DAY)
    hl = v["headline"]
    assert hl["merged_prs"] == 2 and hl["cards_merged"] == 1  # aaa (card A) + ccc (non-card)
    assert hl["rounds_total"] == 4 and hl["approvals"] == 1 and hl["empty_rounds"] == 1 and hl["failed_rounds"] == 2
    assert v["interventions"]["round_failures"] == {"empty_round": 1, "stalled": 1}
    assert v["interventions"]["human_requested_reruns"] == 1 and v["interventions"]["cap_raises"] == 1
    assert v["interventions"]["cloud_assist_prs"] == 1
    assert v["rounds"]["first_round"] == {"reviewed": 1, "approved": 0, "rate": 0.0}
    assert hl["median_start_to_merge_h"] == 1.0
    assert {r["card"] for r in v["cards"]["table"]} == {"factory-01-a", "factory-03-c"}
    tv = v["tokens"]["view"]
    assert tv["by_class"]["local"]["total"] == 1100  # the row at exactly T0+1d is outside [T0, T0+1d)


def test_boundaries_round_end_and_merge_time(events):
    ev, _ = events
    # card A r1 ends at T0+600: in [T0+600, …), not in [… , T0+600)
    assert _view(ev, T0 + 600, T0 + 601)["headline"]["rounds_total"] == 1
    assert _view(ev, T0 + 599, T0 + 600)["headline"]["rounds_total"] == 0
    # merge aaa at T0+3600
    assert _view(ev, T0 + 3600, T0 + 3601)["headline"]["merged_prs"] == 1
    assert _view(ev, T0 + 3599, T0 + 3600)["headline"]["merged_prs"] == 0
    # token row ts boundary
    assert _view(ev, T0 + DAY, T0 + DAY + 1)["tokens"]["view"]["by_class"]["local"]["total"] == 7


def test_empty_window_has_zero_counts_not_errors(events):
    ev, _ = events
    v = _view(ev, NOW - 3600, NOW, "1h")
    hl = v["headline"]
    assert hl["merged_prs"] == 0 and hl["rounds_total"] == 0 and v["cards"]["table"] == []
    assert hl["cards_in_progress"] == 1  # as of now
    assert v["tokens"]["view"]["by_class"] == {}
    assert len(v["series"]["buckets"]) == 2 and v["series"]["granularity"] == "hour"
    assert all(b["rounds"] == 0 for b in v["series"]["buckets"])


def test_window_keeps_main_publish_and_token_sources(events, world):  # noqa: F811
    """After merging main: factory-94 publish status and factory-92 token sources survive windowing."""
    ev, full = events
    v = _view(ev, NOW - DAY, NOW, "24h")
    assert "publish" in full and v["publish"] == full["publish"]
    tv = v["tokens"]["view"]
    assert tv["sources"] == full["tokens"]["view"]["sources"] == {"jobs_dir": world.src.jobs_dir,
                                                                 "claude_projects_dir": None}
    assert tv["transcript_sessions"] == full["tokens"]["view"]["transcript_sessions"] == 0
    assert any("no Claude transcripts at" in g["detail"] for g in tv["gaps"])


def test_window_covering_everything_matches_all_time(events):
    ev, full = events
    v = _view(ev, win.MIN_TS, None)
    for k in ("merged_prs", "cards_merged", "rounds_total", "first_round_approval_rate", "median_round_wall_min",
              "median_start_to_merge_h", "latest_tests_passed", "avg_rounds_per_merged_card"):
        assert v["headline"][k] == full["headline"][k], k
    assert v["engines"] == full["engines"] and v["reviews"] == full["reviews"]
    assert v["tokens"]["view"]["by_class"] == full["tokens"]["view"]["by_class"]


# --------------------------------------------------------------------------- backward compatibility

PRE_89_KEYS = {"kind", "schema", "generated_at", "timezone", "headline", "cards", "rounds", "merges_per_week",
               "tests_growth", "reviews", "engines", "interventions", "cost", "lines", "models", "tokens", "gaps",
               "sources", "publish", "memory", "lora",
               "lessons",  # publish: factory-94, memory: factory-91, lora: factory-98, lessons: KB recall impact
               "factory_lessons",  # two-level learning-loop lessons: added, used, repeat-mistake rate
               "boards", "board"}  # factory-157 board selector list and current selection
PRE_89_HEADLINE = {"first_activity", "merged_prs", "cards_merged", "cards_in_progress", "cards_held", "cards_queued",
                   "rounds_total", "avg_rounds_per_merged_card", "first_round_approval_rate",
                   "median_start_to_merge_h", "median_round_wall_min", "latest_tests_passed"}


def test_unfiltered_snapshot_shape_unchanged(events, world):  # noqa: F811
    _, full = events
    assert set(full) == PRE_89_KEYS and set(full["headline"]) == PRE_89_HEADLINE
    assert all("rounds_in_window" not in r for r in full["cards"]["table"])
    assert set(json.loads(Path(world.src.snapshot_path()).read_text())) == PRE_89_KEYS


def test_compute_window_none_is_identical(world):  # noqa: F811
    col.refresh(world.src, runner=world.git, now=NOW)
    ev = win.load_events(world.src.events_path())
    args = (ev["rounds"], ev["tasks"], ev["kanban"], ev["merges"], ev["serve"], ev["bench"], ev["health"], 1, None,
            None, None, ev["repo_url"])
    assert col.compute(*args, [], NOW) == col.compute(*args, [], NOW, window=None)


def test_events_file_rows(events, world):  # noqa: F811
    ev, _ = events
    assert ev["kind"] == col.EVENTS_KIND and ev["generated_ts"] == NOW
    assert len(ev["rounds"]) == 5 and all(r.get("ended") for r in ev["rounds"])
    assert sorted(m["ts"] for m in ev["merges"]) == [T0 + 3600, T0 + 7200, T0 + 7 * DAY + 3600]
    # 3 ledger rows + 3 factory-92 no-usage rows backfilled from the *.review.md.claude files
    rows = ev["tokens"]["rows"]
    assert len([r for r in rows if not r["backfilled"]]) == 3
    assert sorted((r["card"], r["round"], r["engine"], r["role"], r["tokens_source"])
                  for r in rows if r["backfilled"]) == [
        ("factory-01-a", 1, "claude", "reviewer", "missing"), ("factory-01-a", 2, "claude", "reviewer", "missing"),
        ("factory-02-b", 1, "claude", "reviewer", "missing")]
    assert ev["tasks"]["cap_raise_times"] == [T0 + 50]
    assert ev["request_times"] == [T0]


# --------------------------------------------------------------------------- series / timezone

@pytest.mark.parametrize("span,gran,n", [(3600, "hour", 1), (DAY, "hour", 24), (2 * DAY, "hour", 48),
                                         (7 * DAY, "day", None), (30 * DAY, "day", None),
                                         (500 * DAY, "week", None)])
def test_granularity_from_window_length(events, span, gran, n):
    ev, _ = events
    v = _view(ev, NOW - span, NOW)
    assert v["series"]["granularity"] == gran and v["window"]["granularity"] == gran
    if n is not None:  # NOW is not on the hour, so a partial bucket at each end
        assert len(v["series"]["buckets"]) == n + 1
    assert sum(b["rounds"] for b in v["series"]["buckets"]) == v["headline"]["rounds_total"]
    assert sum(b["merges"] for b in v["series"]["buckets"]) == v["headline"]["merged_prs"]


def test_day_buckets_are_pacific_dates(events):
    ev, _ = events
    v = _view(ev, T0 - DAY, T0 + 2 * DAY)
    days = [b["bucket"] for b in v["series"]["buckets"]]
    assert days == sorted(days) and all(len(d) == 10 for d in days)
    first_round_day = datetime.fromtimestamp(T0 + 400, col.TZ).date().isoformat()
    assert next(b for b in v["series"]["buckets"] if b["bucket"] == first_round_day)["rounds"] >= 1


def test_window_block_labels_timezone(events):
    ev, _ = events
    v = _view(ev, NOW - DAY, NOW, "24h")
    w = v["window"]
    assert w["range"] == "24h" and w["timezone"] == "America/Los_Angeles" and w["half_open"] is True
    assert w["from"].endswith(("-07:00", "-08:00")) and w["to"].endswith(("-07:00", "-08:00"))
    assert w["from_utc"].endswith("+00:00")
    assert w["label"].startswith("Last 24 hours: ") and ("PST" in w["label"] or "PDT" in w["label"])
    assert any(g["source"] == "window" for g in v["gaps"])
    open_end = _view(ev, NOW - DAY, None)["window"]
    assert open_end["to"] is None and open_end["label"].endswith("to now")


# --------------------------------------------------------------------------- CLI

def test_cli(events, world, capsys):  # noqa: F811
    path = world.src.events_path()
    assert win.main(["--events", path, "--range", "bogus"]) == 2
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == 400 and "range" in out["error"]
    assert win.main(["--events", str(world.tmp / "nope.json"), "--range", "24h"]) == 3
    assert json.loads(capsys.readouterr().out)["status"] == 404
    assert win.main(["--events", path, "--range", "all"]) == 0
    assert json.loads(capsys.readouterr().out) == {"window": None}
    assert win.main(["--events", path, "--from", _iso(T0), "--to", _iso(T0 + DAY)]) == 0
    v = json.loads(capsys.readouterr().out)
    assert v["window"]["range"] == "custom" and v["headline"]["rounds_total"] == 4


# --------------------------------------------------------------------------- plugin API

@pytest.fixture
def api(monkeypatch, events, world):  # noqa: F811
    from tests.test_factory_58_metrics import _load_plugin_api
    mod = _load_plugin_api(monkeypatch)
    cfg = world.tmp / "factory-metrics.json"
    cfg.write_text(json.dumps({"repo_dir": str(REPO), "python": sys.executable, "state_dir": str(world.state),
                               "snapshot_path": world.src.snapshot_path()}))
    monkeypatch.setattr(mod, "CONFIG_FILE", cfg)
    for v in ("FACTORY_METRICS_SNAPSHOT", "FACTORY_METRICS_REPO", "FACTORY_METRICS_PYTHON",
              "FACTORY_METRICS_STATE_DIR"):
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setattr(mod, "start_refresh", lambda cfg: (False, "fresh"))
    mod._window_cache.clear()
    return mod


def test_api_no_params_is_unchanged_snapshot(api, events):
    _, full = events
    d = api.snapshot()
    assert d["status"] == "ok" and "window" not in d and "window_cache" not in d["_served"]
    assert d["headline"] == full["headline"]
    assert api.snapshot(range="all")["headline"] == full["headline"]


@pytest.mark.parametrize("kw", [{"range": "2w"}, {"from_": "x; rm"}, {"range": "all", "to": "2026-11-22T00:00"},
                                {"from_": "2026-13-45T00:00"}, {"from_": "2026-11-23T00:00", "to": "2026-11-22T00:00"}])
def test_api_bad_params_400(api, kw):
    with pytest.raises(api.HTTPException) as e:
        api.snapshot(**kw)
    assert e.value.status_code == 400


def test_api_window_runs_once_and_caches(api, monkeypatch, world):  # noqa: F811
    real_run = api.subprocess.run
    calls = []
    monkeypatch.setattr(api.subprocess, "run", lambda cmd, **kw: calls.append(cmd) or real_run(cmd, **kw))
    q = {"from_": _iso(T0), "to": _iso(T0 + DAY)}
    d = api.snapshot(**q)
    assert d["status"] == "ok" and d["window"]["range"] == "custom" and d["headline"]["rounds_total"] == 4
    assert d["_served"]["window_cache"] == "miss"
    assert calls[0][1:5] == ["-m", "factory.metrics.window", "--events", world.src.events_path()]
    assert api.snapshot(**q)["_served"]["window_cache"] == "hit" and len(calls) == 1
    # a collector refresh (new events file) invalidates the cache
    ev = Path(world.src.events_path())
    os.utime(ev, (ev.stat().st_mtime + 5, ev.stat().st_mtime + 5))
    assert api.snapshot(**q)["_served"]["window_cache"] == "miss" and len(calls) == 2


def test_api_window_without_events_or_config(api, monkeypatch, world):  # noqa: F811
    os.unlink(world.src.events_path())
    d = api.snapshot(range="24h")
    assert d["status"] == "missing" and "no events file" in d["gaps"][0]["detail"]
    monkeypatch.setattr(api, "load_config", lambda: {"snapshot_path": world.src.snapshot_path()})
    d = api.snapshot(range="24h")
    assert d["status"] == "missing" and "python/repo_dir" in d["gaps"][0]["detail"]


# --------------------------------------------------------------------------- UI bundle and docs

def test_bundle_time_range_ui():
    js = (PLUGIN / "dashboard" / "dist" / "index.js").read_text()
    for needle in ('["1h", "Last 1h"]', '["6h", "Last 6h"]', '["24h", "Last 24h"]', '["7d", "Last 7d"]',
                   '["30d", "Last 30d"]', '["all", "All"]', 'type: "datetime-local"', "history.pushState",
                   '"popstate"', 'const WINDOW_KEYS = ["range", "from", "to"]', "wnd.label",
                   "America/Los_Angeles (PT)", "series.buckets"):
        assert needle in js, needle


def test_docs_cover_time_windows():
    doc = (REPO / "docs" / "factory-metrics-dashboard.md").read_text()
    for needle in ("?range=", "from=", "factory-metrics-events.json", "factory.metrics.window", "400",
                   "America/Los_Angeles", "half-open"):
        assert needle in doc, needle
