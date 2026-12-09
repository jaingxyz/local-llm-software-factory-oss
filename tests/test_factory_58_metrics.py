"""factory-58: live metrics collector, Hermes dashboard plugin, install helper, docs.

Fixtures only: fake job/task dirs in tmp, a real serve.log excerpt, a fake git runner,
a tmp sqlite board.  No network, no launchd, no writes outside tmp_path.
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

from factory.metrics import collector as col

REPO = Path(__file__).resolve().parent.parent
FIX = REPO / "tests" / "fixtures" / "factory58"
PLUGIN = REPO / "ops" / "hermes" / "plugins" / "factory-metrics"
INSTALL = REPO / "ops" / "hermes" / "install-factory-metrics-plugin.sh"

T0 = 1793000000  # 2026-10-26 ~ PT


# --------------------------------------------------------------------------- helpers

def _touch(path: Path, text: str, mtime: float) -> None:
    path.write_text(text)
    os.utime(path, (mtime, mtime))


def _round(jobs: Path, card: str, n: int, status: str, start: float, end: float, tests: str | None = None,
           reviewer: str | None = "claude") -> None:
    _touch(jobs / f"{card}.r{n}.prompt", "prompt", start)
    _touch(jobs / f"{card}.r{n}.status", status + "\n", end)
    if tests is not None:
        _touch(jobs / f"{card}.r{n}.tests.log", tests, end)
    if reviewer and "verdict=" in status:
        _touch(jobs / f"{card}.r{n}.review.md.{reviewer}", "review", end)


DONE = "done engine={e} tests=1 review_route=hermes-cron-claude-native verdict={v}"


class FakeGit:
    """Fake runner for git log / diff --shortstat / config; records calls."""

    def __init__(self, merges: list[tuple[str, int, str]], shortstats: dict[str, str], fail_log: bool = False):
        self.merges, self.shortstats, self.fail_log = merges, shortstats, fail_log
        self.calls: list[list[str]] = []

    def __call__(self, cmd: list[str]):
        self.calls.append(cmd)
        if "log" in cmd:
            if self.fail_log:
                return SimpleNamespace(returncode=128, stdout="", stderr="fatal")
            out = "\n".join(f"{s}\t{t}\t{subj}" for s, t, subj in self.merges)
            return SimpleNamespace(returncode=0, stdout=out + "\n")
        if "diff" in cmd:
            return SimpleNamespace(returncode=0, stdout=self.shortstats.get(cmd[-1], ""))
        if "config" in cmd:
            return SimpleNamespace(returncode=0, stdout="git@github.com:acme/factory.git\n")
        return SimpleNamespace(returncode=1, stdout="")

    def diff_calls(self) -> int:
        return sum(1 for c in self.calls if "diff" in c)


def _kanban(path: Path, rows: list[tuple[str, str]]) -> None:
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT NOT NULL, status TEXT NOT NULL)")
    con.executemany("INSERT INTO tasks VALUES (?,?,?)", [(f"t{i}", t, s) for i, (t, s) in enumerate(rows)])
    con.commit()
    con.close()


@pytest.fixture
def world(tmp_path: Path):
    jobs, tasks, state = tmp_path / "jobs", tmp_path / "tasks", tmp_path / "state"
    for d in (jobs, tasks, state):
        d.mkdir()
    # card A: strands r1 changes requested, claude r2 approve, merged as PR #10
    _round(jobs, "factory-01-a", 1, DONE.format(e="strands", v="CHANGES REQUESTED"), T0, T0 + 600,
           "3 failed, 100 passed, 2 skipped in 9.1s\n")
    _round(jobs, "factory-01-a", 2, DONE.format(e="claude", v="APPROVE"), T0 + 1200, T0 + 2400,
           "120 passed, 2 skipped in 9.9s\n")
    # card B: agy r1 approve (first-round approval), merged as PR #11
    _round(jobs, "factory-02-b", 1, DONE.format(e="agy", v="APPROVE"), T0 + 86400 * 7, T0 + 86400 * 7 + 900,
           "130 passed in 10.0s\n")
    # card C: strands empty round, then stall; in progress
    _round(jobs, "factory-03-c", 1, "failed empty round engine=strands rc=5", T0 + 100, T0 + 400, reviewer=None)
    _round(jobs, "factory-03-c", 2, "aborted stalled", T0 + 500, T0 + 800, reviewer=None)
    _touch(jobs / "req-20261101-03-fix-round-r3.pid", "1", T0)
    for card in ("factory-01-a", "factory-02-b", "factory-03-c", "factory-04-d", "factory-05-e"):
        (tasks / f"{card}.md").write_text("spec")
    (tasks / "factory-04-d.hold-note").write_text("held")
    (tasks / "factory-01-a.md.bak-before-cap-raise-20261101").write_text("x")
    _kanban(tmp_path / "kanban.db", [("factory-01-a", "done"), ("factory-02-b", "done"), ("factory-03-c", "running")])
    serve = tmp_path / "serve.log"
    shutil.copy(FIX / "serve.log", serve)
    bench = tmp_path / "s0-slots-20261024.jsonl"
    bench.write_text((FIX / "s0-bench.jsonl").read_text())
    git = FakeGit(
        merges=[("bbb", T0 + 86400 * 7 + 3600, "Merge pull request #11 from acme/card/factory-02-b"),
                ("aaa", T0 + 3600, "Merge pull request #10 from acme/card/factory-01-a"),
                ("ccc", T0 + 7200, "Merge pull request #12 from acme/cursor/portable-fix")],
        shortstats={"aaa": " 3 files changed, 120 insertions(+), 7 deletions(-)\n",
                    "bbb": " 1 file changed, 30 insertions(+)\n",
                    "ccc": " 1 file changed, 2 deletions(-)\n"})
    src = col.Sources(jobs_dir=str(jobs), tasks_dir=str(tasks), kanban_db=str(tmp_path / "kanban.db"),
                      repo_dir=str(tmp_path), serve_log=str(serve), bench_glob=str(tmp_path / "s0-slots-*.jsonl"),
                      health_log=None, state_dir=str(state))
    # Live tiles: one running job, one queued card, one hold (no boards_dir filter in this fixture).
    qpath = tmp_path / "queue.json"
    qpath.write_text(json.dumps({"cards": [{"card": "factory-05-e"}], "updated": "test"}))
    src.queue_path = str(qpath)
    src.running_cards = {"factory-03-c"}
    return SimpleNamespace(tmp=tmp_path, jobs=jobs, tasks=tasks, state=state, serve=serve, git=git, src=src)


# --------------------------------------------------------------------------- parsers

def test_parse_status_variants():
    s = col.parse_status("done engine=strands tests=2 guest=skip review_route=hermes-cron-claude-native "
                         "verdict=CHANGES REQUESTED\n")
    assert (s["state"], s["engine"], s["verdict"], s["review_route"]) == (
        "done", "strands", "CHANGES REQUESTED", "hermes-cron-claude-native")
    f = col.parse_status("failed empty round engine=strands rc=5")
    assert (f["state"], f["engine"], f["reason"]) == ("failed", "strands", "empty round")
    assert col.parse_status("aborted watchdog-timeout")["reason"] == "watchdog-timeout"
    assert col.parse_status("deferred: low memory")["state"] == "deferred"
    assert col.parse_status("done engine=agy tests=0 verdict=NONE")["verdict"] is None
    assert col.parse_status("done engine=x verdict=CHANGES REQUESTED)")["verdict"] == "CHANGES REQUESTED"
    assert col.parse_status("")["state"] == "unknown"


def test_parse_tests_log_and_shortstat():
    assert col.parse_tests_log("x\n1 failed, 2922 passed, 12 skipped in 243.26s\n") == {
        "failed": 1, "passed": 2922, "skipped": 12}
    assert col.parse_tests_log("328 passed, 5 skipped in 17.99s") == {"failed": 0, "passed": 328, "skipped": 5}
    assert col.parse_tests_log("1 error in 3.57s") is None
    assert col.parse_shortstat(" 3 files changed, 120 insertions(+), 7 deletions(-)") == (120, 7)
    assert col.parse_shortstat(" 1 file changed, 2 deletions(-)") == (0, 2)
    assert col.parse_shortstat("") is None


def test_classify_engine_and_reviewer():
    assert col.classify_engine("strands") == "local"
    assert col.classify_engine("claude") == "subscription"
    assert col.classify_engine("cursor-cloud") == "paid_cloud"
    assert col.classify_engine("mystery") == "unknown"
    assert col.classify_reviewer("hermes-cron-claude-native", []) == "claude"
    assert col.classify_reviewer(None, ["agy"]) == "agy"


# --------------------------------------------------------------------------- engine approval math

def test_engine_approval_math_excludes_unreviewed_rounds():
    rounds = [
        {"engine": "strands", "verdict": "CHANGES REQUESTED", "state": "done", "wall_s": 600},
        {"engine": "strands", "verdict": "APPROVE", "state": "done", "wall_s": 1200},
        {"engine": "strands", "verdict": None, "state": "failed", "wall_s": None},
        {"engine": "strands", "verdict": None, "state": "aborted", "wall_s": 1800},
        {"engine": "claude", "verdict": "APPROVE", "state": "done", "wall_s": 300},
    ]
    e = col.engine_stats(rounds)
    assert e["strands"] == {"rounds": 4, "reviewed": 2, "approvals": 1, "failed": 2, "approval_rate": 0.5,
                            "median_wall_min": 20.0, "class": "local"}
    assert e["claude"]["approval_rate"] == 1.0 and e["claude"]["median_wall_min"] == 5.0
    assert col.engine_stats([{"engine": "x", "verdict": None, "state": "failed", "wall_s": None}])["x"][
        "approval_rate"] is None


# --------------------------------------------------------------------------- serve.log incremental

def test_serve_log_parse_real_excerpt(tmp_path: Path):
    p = tmp_path / "serve.log"
    shutil.copy(FIX / "serve.log", p)
    st, n = col.parse_serve_log(str(p), None)
    assert n == p.stat().st_size and st["offset"] == n
    m = st["models"]["mlx-community/Qwen3.6-35B-A3B-4bit"]
    assert m["completions"] == 4 and m["tokens"] == 2 + 61 + 75 + 61
    assert sorted(m["tok_s"]) == [4.4, 18.3, 18.3, 43.7] and m["ttft_s"] == [0.4, 2.6]
    assert st["starts"] == 1 and st["ooms"] == 1  # one OOM event, not one per log line


def test_serve_log_resumes_from_offset_and_skips_partial_line(tmp_path: Path):
    p = tmp_path / "serve.log"
    shutil.copy(FIX / "serve.log", p)
    st, _ = col.parse_serve_log(str(p), None)
    off = st["offset"]
    with open(p, "a") as f:
        f.write("INFO:rapid_mlx.routes.chat:Chat completion: 10 tokens in 1.00s (10.0 tok/s)\n")
        f.write("INFO:rapid_mlx.routes.chat:Chat completion: 99 tok")  # partial, still being written
    st2, n2 = col.parse_serve_log(str(p), json.loads(json.dumps(st)))
    m = st2["models"]["mlx-community/Qwen3.6-35B-A3B-4bit"]
    assert m["completions"] == 5 and n2 == len("INFO:rapid_mlx.routes.chat:Chat completion: 10 tokens in 1.00s "
                                               "(10.0 tok/s)\n")
    assert st2["offset"] == off + n2
    st3, n3 = col.parse_serve_log(str(p), st2)
    assert n3 == 0 and st3["models"]["mlx-community/Qwen3.6-35B-A3B-4bit"]["completions"] == 5
    with open(p, "a") as f:
        f.write("ens in 9.90s (10.0 tok/s)\n")
    st4, _ = col.parse_serve_log(str(p), st3)
    assert st4["models"]["mlx-community/Qwen3.6-35B-A3B-4bit"]["completions"] == 6


def test_serve_log_truncation_restarts_and_keeps_history(tmp_path: Path):
    p = tmp_path / "serve.log"
    shutil.copy(FIX / "serve.log", p)
    st, _ = col.parse_serve_log(str(p), None)
    p.write_text("INFO:rapid_mlx.routes.chat:Chat completion: 5 tokens in 1.00s (5.0 tok/s)\n")  # server restart
    st2, n = col.parse_serve_log(str(p), st)
    assert st2["offset"] == n == p.stat().st_size
    assert st2["models"]["mlx-community/Qwen3.6-35B-A3B-4bit"]["completions"] == 5


# --------------------------------------------------------------------------- refresh end-to-end

def test_refresh_computes_metrics_from_fixtures(world):
    snap = col.refresh(world.src, runner=world.git, now=T0 + 86400 * 8)
    hl = snap["headline"]
    assert hl["merged_prs"] == 3 and hl["cards_merged"] == 2
    assert snap["cards"]["states"] == {"merged": 2, "in_progress": 1, "held": 1, "queued": 1}
    assert hl["cards_in_progress"] == 1 and hl["cards_held"] == 1 and hl["cards_queued"] == 1
    assert hl["rounds_total"] == 5
    assert snap["rounds"]["distribution"] == {2: 1, 1: 1}
    assert hl["avg_rounds_per_merged_card"] == 1.5
    assert snap["rounds"]["first_round"] == {"reviewed": 2, "approved": 1, "rate": 0.5}
    # card A: first prompt T0 -> merge T0+3600 = 1.0 h; card B: 0.75h → median 0.88
    rows = {r["card"]: r for r in snap["cards"]["table"]}
    assert rows["factory-01-a"]["time_to_merge_h"] == 1.0
    assert rows["factory-01-a"]["pr_url"] == "https://github.com/acme/factory/pull/10"
    assert (rows["factory-01-a"]["lines_added"], rows["factory-01-a"]["lines_removed"]) == (120, 7)
    assert rows["factory-01-a"]["engines"] == ["claude", "strands"] and rows["factory-01-a"]["verdict"] == "APPROVE"
    assert rows["factory-03-c"]["pr"] is None and rows["factory-03-c"]["state"] == "in_progress"
    # engines
    e = snap["engines"]
    assert e["strands"]["rounds"] == 2 and e["strands"]["reviewed"] == 1 and e["strands"]["approval_rate"] == 0.0
    assert e["claude"]["approval_rate"] == 1.0 and e["agy"]["approval_rate"] == 1.0
    assert e["strands"]["median_wall_min"] == 7.5  # rounds of 600 s and 300 s
    assert snap["reviews"] == {"claude": {"CHANGES REQUESTED": 1, "APPROVE": 2}}
    # weekly merges in PT, Monday-start weeks
    assert [w["merges"] for w in snap["merges_per_week"]] == [2, 1]
    assert snap["tests_growth"][0]["passed"] == 120 and snap["tests_growth"][-1]["passed"] == 130
    assert hl["latest_tests_passed"] == 130
    # interventions / cost
    iv = snap["interventions"]
    assert iv["round_failures"] == {"empty_round": 1, "stalled": 1}
    assert iv["cap_raises"] == 1 and iv["human_requested_reruns"] == 1 and iv["cloud_assist_prs"] == 1
    assert snap["cost"]["runs_by_class"] == {"local": 2, "subscription": 2, "unknown": 1}  # stalled round has no engine
    assert snap["cost"]["paid_cloud_runs"] == 0 and snap["cost"]["dollars"] is None
    # kanban read-only counts
    assert snap["cards"]["kanban_counts"] == {"done": 2, "running": 1}
    # models
    m = snap["models"]["serve_log"]["mlx-community/Qwen3.6-35B-A3B-4bit"]
    assert m["median_tok_s"] == 18.3 and m["median_ttft_s"] == 1.5
    assert snap["models"]["bench_s0"][0]["mean_agent_decode_tok_s"] == 54.98
    # LA timezone
    assert snap["generated_at"].endswith(("-07:00", "-08:00")) and snap["timezone"] == "America/Los_Angeles"
    # outputs in the state dir only
    assert Path(world.src.snapshot_path()).is_relative_to(world.state)
    assert json.loads(Path(world.src.snapshot_path()).read_text())["kind"] == "factory.metrics_snapshot"


def _gap_sources(snap):
    return {g["source"] for g in snap["gaps"]}


def test_gaps_labelled_for_missing_sources(world, tmp_path: Path):
    src = col.Sources(jobs_dir=str(tmp_path / "nope-jobs"), tasks_dir=str(tmp_path / "nope-tasks"),
                      kanban_db=str(tmp_path / "nope.db"), repo_dir=str(tmp_path), serve_log=str(tmp_path / "nope.log"),
                      bench_glob=str(tmp_path / "nope-*.jsonl"), health_log=None, state_dir=str(world.state))
    snap = col.refresh(src, runner=FakeGit([], {}, fail_log=True), now=T0)
    assert {"jobs", "tasks", "kanban", "git", "serve_log", "bench_s0", "health_log", "github_prs",
            "token_ledger", "authorship"} <= _gap_sources(snap)
    hl = snap["headline"]
    assert hl["merged_prs"] is None and hl["cards_merged"] is None  # unknown, not zero
    assert hl["first_round_approval_rate"] is None and hl["median_start_to_merge_h"] is None
    assert snap["models"]["serve_log"] == {} and snap["models"]["serve_starts"] is None
    assert snap["cards"]["kanban_counts"] is None


def test_gaps_for_missing_model_sizes_and_present_59_files(world):
    md = world.state / "metrics"
    md.mkdir()
    (md / "token-summary.json").write_text(json.dumps({"schema": 1, "by_engine": {"claude": {"total_tokens": 5}}}))
    (md / "authorship-survival.json").write_text(json.dumps({"schema": 1, "summary": {"survival": 0.8}}))
    (md / "github-prs.json").write_text(json.dumps([{"number": 10, "additions": 999, "deletions": 1}]))
    snap = col.refresh(world.src, runner=world.git, now=T0)
    details = [g["detail"] for g in snap["gaps"] if g["source"] == "serve_log"]
    assert any("27B" in d for d in details) and any("4B" in d for d in details)  # 35B-A3B-4bit is not 4B
    assert not {"token_ledger", "authorship", "github_prs"} & _gap_sources(snap)
    assert snap["tokens"]["summary"]["by_engine"]["claude"]["total_tokens"] == 5
    assert snap["tokens"]["authorship"] == {"survival": 0.8}
    row = next(r for r in snap["cards"]["table"] if r["card"] == "factory-01-a")
    assert row["lines_added"] == 999  # cached PR file wins over shortstat


def test_serve_log_gone_uses_cache_and_labels_gap(world):
    col.refresh(world.src, runner=world.git, now=T0)
    world.serve.unlink()
    snap = col.refresh(world.src, runner=world.git, now=T0)
    assert snap["models"]["serve_log"]["mlx-community/Qwen3.6-35B-A3B-4bit"]["completions"] == 4
    assert any("gone" in g["detail"] for g in snap["gaps"] if g["source"] == "serve_log")


# --------------------------------------------------------------------------- cache incrementality

def test_cache_is_incremental(world, monkeypatch):
    col.refresh(world.src, runner=world.git, now=T0)
    cache = json.loads(Path(world.src.cache_path()).read_text())
    assert cache["serve"]["offset"] == world.serve.stat().st_size
    assert set(cache["git"]["shortstat"]) == {"aaa", "bbb", "ccc"}
    diffs_before = world.git.diff_calls()

    parsed: list[str] = []
    real = col.parse_status
    monkeypatch.setattr(col, "parse_status", lambda t: parsed.append(t) or real(t))
    read_sizes: list[int] = []
    real_serve = col.parse_serve_log

    def spy(path, state):
        st, n = real_serve(path, state)
        read_sizes.append(n)
        return st, n
    monkeypatch.setattr(col, "parse_serve_log", spy)

    snap1 = col.refresh(world.src, runner=world.git, now=T0)
    assert parsed == [] and read_sizes == [0]          # nothing re-parsed
    assert world.git.diff_calls() == diffs_before       # shortstat cached per sha

    # a new round and appended serve.log lines are picked up, and only they are read
    _round(world.jobs, "factory-03-c", 3, DONE.format(e="claude", v="APPROVE"), T0 + 900, T0 + 1500, reviewer="claude")
    line = "INFO:rapid_mlx.routes.chat:Chat completion: 8 tokens in 1.00s (8.0 tok/s)\n"
    with open(world.serve, "a") as f:
        f.write(line)
    snap2 = col.refresh(world.src, runner=world.git, now=T0)
    assert len(parsed) == 1 and read_sizes[-1] == len(line)
    assert snap2["headline"]["rounds_total"] == snap1["headline"]["rounds_total"] + 1
    assert snap2["models"]["serve_log"]["mlx-community/Qwen3.6-35B-A3B-4bit"]["completions"] == 5


def test_cache_drops_deleted_files_and_resets_on_schema_change(world):
    col.refresh(world.src, runner=world.git, now=T0)
    (world.jobs / "factory-03-c.r2.status").unlink()
    snap = col.refresh(world.src, runner=world.git, now=T0)
    cache = json.loads(Path(world.src.cache_path()).read_text())
    assert "factory-03-c.r2.status" not in cache["jobs"]["files"] and snap["headline"]["rounds_total"] == 4
    cache["schema"] = 999
    Path(world.src.cache_path()).write_text(json.dumps(cache))
    snap = col.refresh(world.src, runner=world.git, now=T0)
    assert snap["headline"]["rounds_total"] == 4


def test_kanban_db_opened_read_only(world):
    before = (world.tmp / "kanban.db").stat().st_mtime
    assert col.read_kanban(str(world.tmp / "kanban.db"))["by_title"]["factory-03-c"] == "running"
    assert (world.tmp / "kanban.db").stat().st_mtime == before
    assert not (world.tmp / "kanban.db-wal").exists()


def test_cli_refresh_writes_snapshot(world, capsys, monkeypatch):
    monkeypatch.setattr(col, "_default_runner", world.git)
    monkeypatch.setenv("HOME", str(world.tmp))  # default jobs/tasks dirs resolve under tmp
    assert col.main(["refresh", "--state-dir", str(world.state), "--serve-log", str(world.serve)]) == 0
    assert "wrote" in capsys.readouterr().out
    assert (world.state / "metrics" / col.SNAPSHOT_FILENAME).exists()


# --------------------------------------------------------------------------- plugin

def _load_plugin_api(monkeypatch):
    fake = types.ModuleType("fastapi")

    class APIRouter:
        def __init__(self):
            self.routes = {}

        def _reg(self, method, path):
            def deco(fn):
                self.routes[(method, path)] = fn
                return fn
            return deco

        def get(self, path):
            return self._reg("GET", path)

        def post(self, path):
            return self._reg("POST", path)

    class HTTPException(Exception):
        def __init__(self, status_code, detail=None):
            super().__init__(detail)
            self.status_code, self.detail = status_code, detail

    fake.APIRouter = APIRouter
    fake.HTTPException = HTTPException
    fake.Query = lambda default=None, **kw: default  # direct calls get the plain default
    monkeypatch.setitem(sys.modules, "fastapi", fake)
    spec = importlib.util.spec_from_file_location("fm_plugin_api_test", PLUGIN / "dashboard" / "plugin_api.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_manifest_matches_hermes_contract():
    m = json.loads((PLUGIN / "dashboard" / "manifest.json").read_text())
    assert m["name"] == "factory-metrics" and m["label"] == "Factory metrics"
    assert m["tab"] == {"path": "/factory-metrics", "position": "after:kanban"}
    for key in ("entry", "css", "api"):
        assert (PLUGIN / "dashboard" / m[key]).is_file()
    assert "name: factory-metrics" in (PLUGIN / "plugin.yaml").read_text()


def test_bundle_registers_and_uses_sdk_fetch_only():
    js = (PLUGIN / "dashboard" / "dist" / "index.js").read_text()
    assert 'window.__HERMES_PLUGINS__.register("factory-metrics"' in js
    assert "SDK.fetchJSON(`${API}/snapshot${qs ? \"?\" + qs : \"\"}`)" in js and 'const API = "/api/plugins/factory-metrics"' in js
    assert not re.search(r"(?<![.\w])fetch\(", js)  # no raw fetch
    assert "__HERMES_SESSION_TOKEN__" not in js
    assert "America/Los_Angeles" in js


def test_plugin_api_imports_nothing_from_factory():
    src = (PLUGIN / "dashboard" / "plugin_api.py").read_text()
    assert not re.search(r"^\s*(from|import)\s+factory\b", src, re.M)
    assert "PUBLIC_API_PATHS" not in src


def test_plugin_api_serves_snapshot_and_missing(monkeypatch, tmp_path: Path):
    api = _load_plugin_api(monkeypatch)
    snap = tmp_path / "metrics" / "factory-metrics.json"
    monkeypatch.setenv("FACTORY_METRICS_SNAPSHOT", str(snap))
    for v in ("FACTORY_METRICS_REPO", "FACTORY_METRICS_PYTHON"):
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setattr(api, "CONFIG_FILE", tmp_path / "none.json")
    popen = []
    monkeypatch.setattr(api.subprocess, "Popen", lambda *a, **k: popen.append(a) or None)

    d = api.snapshot()
    assert d["status"] == "missing" and d["gaps"][0]["source"] == "snapshot"
    assert d["_served"]["refresh"].startswith("refresh not configured") and popen == []

    snap.parent.mkdir(parents=True)
    snap.write_text(json.dumps({"kind": "factory.metrics_snapshot", "headline": {"cards_merged": 2}, "gaps": []}))
    d = api.snapshot()
    assert d["status"] == "ok" and d["headline"]["cards_merged"] == 2 and d["_served"]["refresh"] == "fresh"
    assert api.health()["configured"] is True


def test_plugin_api_stale_snapshot_starts_single_refresh(monkeypatch, tmp_path: Path):
    api = _load_plugin_api(monkeypatch)
    snap = tmp_path / "state" / "metrics" / "factory-metrics.json"
    snap.parent.mkdir(parents=True)
    snap.write_text("{}")
    os.utime(snap, (T0, T0))  # very stale
    cfg = tmp_path / "factory-metrics.json"
    cfg.write_text(json.dumps({"repo_dir": str(tmp_path), "python": sys.executable, "state_dir": str(tmp_path / "state")}))
    monkeypatch.setattr(api, "CONFIG_FILE", cfg)
    for v in ("FACTORY_METRICS_SNAPSHOT", "FACTORY_METRICS_REPO", "FACTORY_METRICS_PYTHON", "FACTORY_METRICS_STATE_DIR"):
        monkeypatch.delenv(v, raising=False)

    calls = []

    class FakeProc:
        def __init__(self, cmd, **kw):
            calls.append((cmd, kw))

        def poll(self):
            return None  # still running

    monkeypatch.setattr(api.subprocess, "Popen", FakeProc)
    d = api.snapshot()
    assert d["_served"]["refresh"] == "started" and d["_served"]["refreshing"] is True
    assert api.snapshot()["_served"]["refresh"] == "already running"
    assert api.refresh() == {"started": False, "reason": "already running"}
    assert len(calls) == 1
    cmd, kw = calls[0]
    assert cmd == [sys.executable, "-m", "factory.metrics.collector", "refresh"]
    assert kw["cwd"] == str(tmp_path) and kw["env"]["FACTORY_METRICS_STATE_DIR"] == str(tmp_path / "state")


# --------------------------------------------------------------------------- install helper

def _run_install(tmp_path: Path, *args: str) -> subprocess.CompletedProcess:
    env = {"PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path / "home"),
           "HERMES_HOME": str(tmp_path / "hh"), "FACTORY_PYTHON": sys.executable,
           "FACTORY_METRICS_STATE_DIR": str(tmp_path / "state"), "HERMES_BIN": "/nonexistent-hermes"}
    return subprocess.run(["bash", str(INSTALL), *args], capture_output=True, text=True, env=env, timeout=60)


def test_install_and_uninstall_into_tmp_hermes_home(tmp_path: Path):
    r = _run_install(tmp_path, "install", "--no-enable", "--no-refresh")
    assert r.returncode == 0, r.stderr
    dest = tmp_path / "hh" / "plugins" / "factory-metrics"
    assert (dest / "dashboard" / "manifest.json").is_file() and (dest / "plugin.yaml").is_file()
    assert (dest / "dashboard" / "dist" / "index.js").is_file()
    cfg = json.loads((dest / "factory-metrics.json").read_text())
    assert cfg["repo_dir"] == str(REPO) and cfg["python"] == sys.executable
    assert cfg["snapshot_path"] == str(tmp_path / "state" / "metrics" / "factory-metrics.json")
    assert "/factory-metrics" in r.stdout
    assert _run_install(tmp_path, "install", "--no-enable", "--no-refresh").returncode == 0  # idempotent
    r = _run_install(tmp_path, "uninstall", "--no-disable")
    assert r.returncode == 0 and not dest.exists()


def test_install_refuses_foreign_plugin_dir(tmp_path: Path):
    foreign = tmp_path / "hh" / "plugins" / "factory-metrics"
    foreign.mkdir(parents=True)
    (foreign / "keep.txt").write_text("x")
    r = _run_install(tmp_path, "install", "--no-enable", "--no-refresh")
    assert r.returncode != 0 and "refusing" in r.stderr
    r = _run_install(tmp_path, "uninstall", "--no-disable")
    assert r.returncode != 0 and (foreign / "keep.txt").exists()


# --------------------------------------------------------------------------- docs

def test_operator_doc_exists_and_is_linked():
    doc = (REPO / "docs" / "factory-metrics-dashboard.md").read_text()
    for needle in ("install-factory-metrics-plugin.sh", "hermes plugins enable factory-metrics",
                   "hermes plugins disable factory-metrics", "/factory-metrics", "401", "serve.log",
                   "kanban.db", "uninstall"):
        assert needle in doc, needle
    assert "factory-metrics-dashboard.md" in (REPO / "docs" / "ops.md").read_text()


def test_state_metrics_is_gitignored():
    assert "state/metrics/" in (REPO / ".gitignore").read_text().splitlines()

# --------------------------------------------------------------------------- live "now" tiles and multi-log serving

def test_live_counts_ignore_stale_rounds_and_leftover_holds(tmp_path: Path):
    """In progress / queued / held follow the live queue and running set, not leftover files."""
    jobs, tasks, state, boards = tmp_path / "jobs", tmp_path / "tasks", tmp_path / "state", tmp_path / "boards"
    for d in (jobs, tasks, state, boards):
        d.mkdir()
    # Stale approved work that was wrongly counted as in_progress.
    _round(jobs, "branch-auto-cleanup", 1, DONE.format(e="claude", v="APPROVE"), T0, T0 + 100)
    (tasks / "branch-auto-cleanup.md").write_text("one-off")
    # Live running card.
    _round(jobs, "factory-live-run", 1, "running engine=hermes", T0, T0 + 50, reviewer=None)
    (tasks / "factory-live-run.md").write_text("spec")
    # Queued, no rounds yet.
    (tasks / "factory-live-queue.md").write_text("spec")
    # Live hold still on the factory board.
    (tasks / "factory-156-parent.md").write_text("spec")
    (tasks / "factory-156-parent.hold").write_text("")
    # Leftover child of a merged parent.
    (tasks / "factory-153-dashboard-port-9120-a.md").write_text("spec")
    (tasks / "factory-153-dashboard-port-9120-a.hold").write_text("")
    # Hold not on any live board.
    (tasks / "factory-130-old.md").write_text("spec")
    (tasks / "factory-130-old.hold").write_text("")
    # Lineage board card must stay out of status.
    (tasks / "factory-lineage-only.md").write_text("spec")
    (tasks / "factory-lineage-only.hold").write_text("")
    # Done+held should not count as held.
    (tasks / "factory-114b-done.md").write_text("spec")
    (tasks / "factory-114b-done.hold").write_text("")
    (tasks / "factory-114b-done.done").write_text("")

    def _board(slug, name, archived, rows, lineage=False):
        b = boards / slug
        b.mkdir()
        (b / "board.json").write_text(json.dumps({"slug": slug, "name": name, "archived": archived}))
        con = sqlite3.connect(b / "kanban.db")
        con.execute("CREATE TABLE tasks (id TEXT, title TEXT, status TEXT, idempotency_key TEXT, body TEXT)")
        con.executemany("INSERT INTO tasks VALUES (?,?,?,?,?)", rows)
        con.commit()
        con.close()

    _board("software-factory", "Software factory", False, [
        ("1", "factory-live-run", "review", "factory-card:factory-live-run", ""),
        ("2", "factory-live-queue", "todo", "factory-card:factory-live-queue", ""),
        ("3", "factory-156-parent", "scheduled", "factory-card:factory-156-parent", ""),
        ("4", "factory-114b-done", "done", "factory-card:factory-114b-done", ""),
    ])
    _board("lineage-pnangn", "LineageOS", False, [
        ("1", "factory-lineage-only", "todo", "factory-card:factory-lineage-only", ""),
    ])
    qpath = tmp_path / "queue.json"
    qpath.write_text(json.dumps({"cards": [{"card": "factory-live-run"}, {"card": "factory-live-queue"}]}))
    serve = tmp_path / "serve.log"
    serve.write_text("")
    src = col.Sources(jobs_dir=str(jobs), tasks_dir=str(tasks), kanban_db=str(boards / "software-factory" / "kanban.db"),
                      repo_dir=str(tmp_path), serve_log=str(serve), bench_glob=str(tmp_path / "none-*.jsonl"),
                      health_log=None, state_dir=str(state), queue_path=str(qpath), boards_dir=str(boards),
                      running_cards={"factory-live-run"})
    git = FakeGit(merges=[("aaa", T0 + 10, "Merge pull request #1 from acme/card/factory-153-dashboard-port-9120")],
                  shortstats={"aaa": " 1 file changed, 2 insertions(+)"})
    snap = col.refresh(src, runner=git, now=T0 + 1000)
    hl = snap["headline"]
    assert hl["cards_in_progress"] == 1
    assert hl["cards_queued"] == 1
    assert hl["cards_held"] == 1
    rows = {r["card"]: r["state"] for r in snap["cards"]["table"]}
    assert rows["factory-live-run"] == "in_progress"
    assert rows["factory-live-queue"] == "queued"
    assert rows["factory-156-parent"] == "held"
    assert rows["branch-auto-cleanup"] == "done"
    assert rows["factory-153-dashboard-port-9120-a"] != "held"
    assert rows.get("factory-130-old") != "held"
    assert rows.get("factory-lineage-only") != "held"
    assert rows["factory-114b-done"] == "done"


def test_serve_logs_read_qwen4_sibling_and_mark_current(tmp_path: Path):
    """Sibling serve-qwen4.log is parsed and the newest log's model is marked current."""
    old = tmp_path / "serve.log"
    old.write_text(
        "INFO:rapid_mlx.model_auto_config:Resolved alias profile for 'inkling-2-mini-4bit' → x\n"
        "INFO:rapid_mlx.routes.chat:Chat completion: 10 tokens in 1.00s (10.0 tok/s)\n"
    )
    qwen = tmp_path / "serve-qwen4.log"
    qwen.write_text(
        "INFO:rapid_mlx.model_auto_config:Resolved alias profile for 'qwen4-35b' → tool_call_parser=qwen3\n"
        "INFO:rapid_mlx.server:Model loaded: rapid-mlx/Qwen4-35B-A3B-4bit-MTP\n"
        "INFO:rapid_mlx.routes.chat:Chat completion: 40 tokens in 2.00s (20.0 tok/s)\n"
        "INFO:rapid_mlx.engine_core:[stream_outputs] x first token after 1.5s\n"
    )
    # Make the Qwen4 log newer so it is the current model.
    os.utime(old, (T0, T0))
    os.utime(qwen, (T0 + 100, T0 + 100))
    st, _ = col.parse_serve_log(str(qwen), None)
    assert "rapid-mlx/Qwen4-35B-A3B-4bit-MTP" in st["models"]
    assert st["models"]["rapid-mlx/Qwen4-35B-A3B-4bit-MTP"]["completions"] == 1
    assert st["model"] == "rapid-mlx/Qwen4-35B-A3B-4bit-MTP"

    jobs, tasks, state = tmp_path / "jobs", tmp_path / "tasks", tmp_path / "state"
    for d in (jobs, tasks, state):
        d.mkdir()
    src = col.Sources(jobs_dir=str(jobs), tasks_dir=str(tasks), kanban_db=str(tmp_path / "nope.db"),
                      repo_dir=str(tmp_path), serve_log=str(old), bench_glob=str(tmp_path / "none-*.jsonl"),
                      health_log=None, state_dir=str(state), running_cards=set())
    git = FakeGit(merges=[], shortstats={})
    snap = col.refresh(src, runner=git, now=T0 + 200)
    models = snap["models"]["serve_log"]
    assert "inkling-2-mini-4bit" in models
    assert "rapid-mlx/Qwen4-35B-A3B-4bit-MTP" in models
    assert models["rapid-mlx/Qwen4-35B-A3B-4bit-MTP"]["current"] is True
    assert models["rapid-mlx/Qwen4-35B-A3B-4bit-MTP"]["completions"] == 1
    assert "current served model" in (snap["models"].get("note") or "")
    assert snap["models"]["current"] == "rapid-mlx/Qwen4-35B-A3B-4bit-MTP"


def test_current_model_without_completions_is_listed_with_a_note(tmp_path: Path):
    log = tmp_path / "serve-qwen4.log"
    log.write_text(
        "INFO:rapid_mlx.model_auto_config:Resolved alias profile for 'qwen4-35b' → x\n"
        "INFO:rapid_mlx.server:Model loaded: rapid-mlx/Qwen4-35B-A3B-4bit-MTP\n"
    )
    jobs, tasks, state = tmp_path / "jobs", tmp_path / "tasks", tmp_path / "state"
    for d in (jobs, tasks, state):
        d.mkdir()
    # configured path is the sibling so discovery still finds it
    cfg = tmp_path / "serve.log"
    src = col.Sources(jobs_dir=str(jobs), tasks_dir=str(tasks), kanban_db=str(tmp_path / "nope.db"),
                      repo_dir=str(tmp_path), serve_log=str(cfg), bench_glob=str(tmp_path / "none-*.jsonl"),
                      health_log=None, state_dir=str(state), running_cards=set())
    git = FakeGit(merges=[], shortstats={})
    snap = col.refresh(src, runner=git, now=T0)
    row = snap["models"]["serve_log"]["rapid-mlx/Qwen4-35B-A3B-4bit-MTP"]
    assert row["current"] is True and row["completions"] == 0
    assert "no completion counts were parsed" in (snap["models"].get("note") or "")
