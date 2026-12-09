"""factory-92: honest Claude/agy token accounting (transcript + agy backfill, unknown rounds)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from factory.metrics import claude_transcripts as ct
from factory.metrics import token_ledger as tl
from factory.metrics import tokens_view as tv

REPO = Path(__file__).resolve().parents[1]
CARD = "factory-97-fixture-card"
WT = f"$HOME/code/factory-wt/{CARD}"
BUILD_PROMPT = f"# {CARD} — fixture card\nDo the thing.\n"
T0 = 1_790_000_000  # epoch seconds


def _iso(t: float) -> str:
    from datetime import datetime, timezone
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _user(sid: str, t: float, text, cwd: str = WT, sidechain: bool = False) -> str:
    return json.dumps({"type": "user", "sessionId": sid, "timestamp": _iso(t), "cwd": cwd, "isSidechain": sidechain,
                       "message": {"role": "user", "content": text}})


def _asst(sid: str, t: float, mid: str, i: int, o: int, cr: int = 0, cc: int = 0, model: str = "claude-opus-5-5",
          cwd: str = WT) -> str:
    return json.dumps({"type": "assistant", "sessionId": sid, "timestamp": _iso(t), "cwd": cwd, "requestId": "req_" + mid,
                       "message": {"id": mid, "model": model, "role": "assistant", "content": [],
                                   "usage": {"input_tokens": i, "output_tokens": o, "cache_read_input_tokens": cr,
                                             "cache_creation_input_tokens": cc}}})


def _project(root: Path, card: str = CARD) -> Path:
    d = root / ("-Users-x-code-factory-wt-" + card)
    d.mkdir(parents=True, exist_ok=True)
    return d


def _write(path: Path, lines: list[str]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n")
    return path


# --------------------------------------------------------------------------- transcript parsing

def test_transcript_usage_dedups_streamed_blocks_and_reads_review_round():
    lines = [
        json.dumps({"type": "queue-operation", "sessionId": "s1", "timestamp": _iso(T0)}),
        _user("s1", T0 + 1, "READ-ONLY code review (round 3). Do not edit ..."),
        _asst("s1", T0 + 2, "m1", 2, 100, 1000, 50),
        _asst("s1", T0 + 3, "m1", 2, 100, 1000, 50),  # same message, second content block
        _asst("s1", T0 + 4, "m2", 3, 200, 2000, 0),
        "not json",
        _user("s1", T0 + 5, [{"type": "tool_result", "content": "x"}]),
    ]
    s = ct.parse_transcript(lines)["sessions"]["s1"]
    assert s["tot"] == [5, 300, 3000, 50] and s["messages"] == 2
    assert s["review_round"] == 3 and s["cwd"] == WT and s["first_ts"] == T0 + 1
    assert s["models"] == {"claude-opus-5-5": 300}
    assert "READ-ONLY" not in json.dumps(s)  # only a hash of the prompt is kept


def test_transcript_prompt_key_matches_prompt_file_and_ignores_sidechain():
    lines = [_user("s2", T0, "subagent task", sidechain=True),
             _user("s2", T0 + 1, [{"type": "text", "text": BUILD_PROMPT.rstrip("\n")}]),
             _asst("s2", T0 + 2, "m9", 1, 1)]
    s = ct.parse_transcript(lines)["sessions"]["s2"]
    assert s["prompt_key"] == ct.prompt_key(BUILD_PROMPT) and s["review_round"] is None


def test_scan_merges_subagent_files_filters_cwd_and_caches(tmp_path: Path):
    root = tmp_path / "projects"
    d = _project(root)
    _write(d / "s1.jsonl", [_user("s1", T0, BUILD_PROMPT), _asst("s1", T0 + 1, "a", 10, 20)])
    _write(d / "s1" / "subagents" / "agent-x.jsonl", [_asst("s1", T0 + 2, "b", 1, 2)])
    _write(d / "s3.jsonl", [_user("s3", T0, "hi"), _asst("s3", T0 + 1, "c", 0, 0)])  # usage of zero still counts
    # same dir-name suffix but the cwd names a different worktree => not this card's session
    _write(d / "s4.jsonl", [_user("s4", T0, "x", cwd="/elsewhere/other"), _asst("s4", T0, "d", 5, 5, cwd="/elsewhere/other")])
    _write(_project(root, "factory-98-unrelated") / "s5.jsonl", [_user("s5", T0, "y"), _asst("s5", T0, "e", 9, 9)])
    cache: dict = {}
    out = ct.scan(str(root), [CARD], cache)
    by = {s["session"]: s for s in out}
    assert set(by) == {"s1", "s3"}
    assert (by["s1"]["input"], by["s1"]["output"], by["s1"]["messages"]) == (11, 22, 2)
    assert len(cache["files"]) == 4  # unrelated card dir never read
    (d / "s3.jsonl").unlink()
    assert {s["session"] for s in ct.scan(str(root), [CARD], cache)} == {"s1"} and len(cache["files"]) == 3
    assert ct.scan(str(tmp_path / "missing"), [CARD], {}) == []


def test_attribute_reviewer_builder_interactive():
    pk = ct.prompt_key(BUILD_PROMPT)
    rounds = [{"round": 1, "started": T0, "ended": T0 + 3600, "prompt_key": pk},
              {"round": 2, "started": T0 + 7200, "ended": T0 + 9000, "prompt_key": "other"},
              {"round": 3, "started": T0 + 10000, "ended": T0 + 12000, "prompt_key": pk}]  # retry, same prompt
    assert ct.attribute({"review_round": 2, "first_ts": T0}, rounds) == (2, "reviewer")
    assert ct.attribute({"review_round": None, "prompt_key": pk, "first_ts": T0 + 60}, rounds) == (1, "builder")
    assert ct.attribute({"review_round": None, "prompt_key": pk, "first_ts": T0 + 10100}, rounds) == (3, "builder")
    assert ct.attribute({"review_round": None, "prompt_key": "zz", "first_ts": T0 + 8000}, rounds) == (2, "interactive")
    assert ct.attribute({"review_round": None, "prompt_key": "zz", "first_ts": T0 + 99999}, rounds) == (None, "interactive")


# --------------------------------------------------------------------------- agy + participation markers

AGY_USAGE = ('{"status":"SUCCESS","response":"","duration_seconds":30.5,"num_turns":1,'
             '"usage":{"input_tokens":23242,"output_tokens":470,"thinking_tokens":218,"cache_read_tokens":44692,'
             '"total_tokens":23712}}')


def test_agy_outputs_give_usage_or_no_usage_rows(tmp_path: Path):
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    (jobs / f"{CARD}.r1.agy.out").write_text("starting agy\n" + AGY_USAGE + "\n")
    (jobs / f"{CARD}.r1.review.md.agy").write_text("## Review\nVERDICT: APPROVE\n")
    (jobs / f"{CARD}.r2.agy.review.md").write_text("VERDICT: APPROVE\n")
    rows = {(e.round, e.role): e for e in tv.backfill_entries(str(jobs))}
    b = rows[(1, "builder")]
    assert (b.engine, b.prompt_tokens, b.completion_tokens, b.cache_read_tokens, b.tokens_source) == (
        "agy", 23242, 470, 44692, "agy_json")
    r = rows[(1, "reviewer")]
    assert r.engine == "agy" and r.tokens_source == "missing" and r.prompt_tokens is None and r.backfilled
    assert rows[(2, "reviewer")].tokens_source == "missing"


CLAUDE_LOG = (f"=== Mon Nov 23 07:07:47 PST 2026 card={CARD} engine=claude round=2 mode=build\n"
              "ENGINE START engine=claude Mon Nov 23 07:07:48 PST 2026\nENGINE EXIT 0\n")


def test_started_engine_marker_and_text_only_claude_outputs(tmp_path: Path):
    assert tv.started_engine(CLAUDE_LOG) == "claude"
    assert tv.started_engine(CLAUDE_LOG.replace("ENGINE START", "deferred")) is None
    assert tv.started_engine(CLAUDE_LOG.replace("mode=build", "mode=review")) is None
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    (jobs / f"{CARD}.r2.log").write_text(CLAUDE_LOG)
    (jobs / f"{CARD}.r2.review.md.claude").write_text("VERDICT: APPROVE\n")
    (jobs / f"{CARD}.r2.claude-build.out").write_text("Failed to authenticate\n")
    rows = tv.backfill_entries(str(jobs))
    assert sorted((e.engine, e.role, e.tokens_source) for e in rows) == [
        ("claude", "builder", "missing"), ("claude", "builder", "missing"), ("claude", "reviewer", "missing")]


def test_markers_dropped_when_real_counts_exist_and_hermes_not_double_counted():
    marker = tl.LedgerEntry(engine="claude", card=CARD, round=2, role="reviewer", model_host="cloud",
                            tokens_source="missing", backfilled=True)
    real = tl.LedgerEntry(engine="claude", card=CARD, round=2, role="builder", model_host="cloud", prompt_tokens=5,
                          completion_tokens=5, tokens_source="claude_transcript", backfilled=True)
    assert tv.merge_rows([], [marker, real]) == [real]  # same class has usage => marker gone
    live_missing = tl.LedgerEntry(engine="claude", card=CARD, round=3, role="reviewer", model_host="cloud")
    bf = tl.LedgerEntry(engine="claude", card=CARD, round=3, role="reviewer", model_host="cloud", prompt_tokens=1,
                        completion_tokens=2, tokens_source="claude_transcript", backfilled=True)
    assert tv.merge_rows([live_missing], [bf]) == [live_missing, bf]  # a live no-usage row does not hide real counts
    live_hermes = tl.LedgerEntry(engine="hermes", card=CARD, round=4, prompt_tokens=100, completion_tokens=1)
    log_hermes = tl.LedgerEntry(engine="hermes", card=CARD, round=4, role="builder", prompt_tokens=100,
                                completion_tokens=1, tokens_source="hermes_log", backfilled=True)
    assert tv.merge_rows([live_hermes], [log_hermes]) == [live_hermes]


def test_not_run_rounds_are_not_counted_as_unknown():
    rounds = [{"card": CARD, "round": 1, "state": "deferred", "engine": "claude"},
              {"card": CARD, "round": 2, "state": "done", "engine": "claude", "verdict": "APPROVE"}]
    v = tv.build([], rounds, [])
    cov = {r["round"]: r["coverage"] for r in v["rounds"]}
    assert cov == {1: "not_run", 2: "unknown"}
    assert v["coverage"]["unknown"] == 1 and v["coverage"]["not_run"] == 1 and v["rounds_without_tokens"] == 1
    assert next(c for c in v["cards"])["unknown_rounds"] == 1


# --------------------------------------------------------------------------- end to end

def _fixture_world(tmp_path: Path) -> tuple[Path, Path, list[dict]]:
    jobs, projects = tmp_path / "jobs", tmp_path / "projects"
    jobs.mkdir()
    # r1: strands builder (local, from the log) + claude reviewer (transcript)
    (jobs / f"{CARD}.r1.log").write_text(
        f"=== d card={CARD} engine=strands round=1 mode=build\nENGINE START engine=strands\n"
        "Session complete: {'input_tokens': 9000, 'output_tokens': 1000}\n")
    (jobs / f"{CARD}.r1.review.md.claude").write_text("VERDICT: CHANGES REQUESTED\n")
    # r2: claude builder (transcript, matched by prompt) + claude reviewer (transcript)
    (jobs / f"{CARD}.r2.prompt").write_text(BUILD_PROMPT)
    (jobs / f"{CARD}.r2.log").write_text(CLAUDE_LOG)
    (jobs / f"{CARD}.r2.review.md.claude").write_text("VERDICT: APPROVE\n")
    # r3: hermes builder that logged nothing; agy reviewer without usage => unknown round
    (jobs / f"{CARD}.r3.log").write_text(f"=== d card={CARD} engine=hermes round=3 mode=build\nENGINE START engine=hermes\n")
    (jobs / f"{CARD}.r3.review.md.agy").write_text("VERDICT: APPROVE\n")
    d = _project(projects)
    _write(d / "rev1.jsonl", [_user("rev1", T0 + 500, "READ-ONLY code review (round 1). x"),
                              _asst("rev1", T0 + 501, "r1a", 10, 990, 4000, 0)])
    _write(d / "b2.jsonl", [_user("b2", T0 + 1100, BUILD_PROMPT.rstrip()), _asst("b2", T0 + 1101, "b2a", 50, 2950, 20000, 7000)])
    _write(d / "rev2.jsonl", [_user("rev2", T0 + 1900, "READ-ONLY code review (round 2). x"),
                              _asst("rev2", T0 + 1901, "r2a", 5, 995, 0, 0)])
    rounds = [{"card": CARD, "round": 1, "state": "done", "engine": "strands", "verdict": "CHANGES REQUESTED",
               "started": T0, "ended": T0 + 900},
              {"card": CARD, "round": 2, "state": "done", "engine": "claude", "verdict": "APPROVE",
               "started": T0 + 1000, "ended": T0 + 2000},
              {"card": CARD, "round": 3, "state": "done", "engine": "hermes", "verdict": "APPROVE",
               "started": T0 + 3000, "ended": T0 + 4000}]
    return jobs, projects, rounds


def test_collect_end_to_end_claude_nonzero_and_unknown_excluded(tmp_path: Path):
    jobs, projects, rounds = _fixture_world(tmp_path)
    cards = [{"card": CARD, "state": "merged", "time_to_merge_h": 1.0}]
    cache: dict = {}
    v = tv.collect(str(tmp_path / "ledger.jsonl"), str(jobs), rounds, cards, cache=cache,
                   claude_projects_dir=str(projects))
    rr = {r["round"]: r for r in v["rounds"]}
    assert (rr[1]["coverage"], rr[1]["local_tokens"], rr[1]["claude_tokens"]) == ("full", 10000, 5000)
    assert (rr[2]["coverage"], rr[2]["claude_tokens"], rr[2]["builder_tokens"], rr[2]["reviewer_tokens"]) == (
        "full", 30000 + 1000, 30000, 1000)
    assert rr[3]["coverage"] == "unknown" and rr[3]["total"] is None and rr[3]["local_tokens"] is None
    c = v["cards"][0]
    assert c["claude_tokens"] == 36000 and c["local_tokens"] == 10000 and c["unknown_rounds"] == 1
    assert v["by_class"]["claude"]["total"] == 36000 and v["transcript_sessions"] == 3
    ef = v["efficiency"]
    assert ef["local_share_of_tokens"] == round(10000 / 46000, 4) and ef["local_share_rounds"] == 2
    assert ef["tokens_per_merged_card"] is None and ef["merged_cards_incomplete"] == 1  # r3 unknown
    assert v["coverage"] == {"rounds": 3, "full": 2, "partial": 0, "unknown": 1, "with_data": 2, "not_run": 0}
    assert v["sources"]["claude_projects_dir"] == str(projects)
    assert "transcripts" in cache and cache["transcripts"]["files"]
    json.dumps(cache)  # the collector persists this cache as JSON
    # no transcripts dir: claude rounds fall back to "unknown", never 0
    v2 = tv.collect(str(tmp_path / "ledger.jsonl"), str(jobs), rounds, cards, claude_projects_dir=str(tmp_path / "no"))
    r2 = next(r for r in v2["rounds"] if r["round"] == 2)
    assert r2["coverage"] == "unknown" and r2["claude_tokens"] is None
    r1 = next(r for r in v2["rounds"] if r["round"] == 1)
    assert r1["coverage"] == "partial" and r1["claude_tokens"] is None and r1["local_tokens"] == 10000
    assert any("no Claude transcripts" in g["detail"] for g in v2["gaps"])


def test_live_ledger_row_wins_over_transcript_for_same_round(tmp_path: Path):
    jobs, projects, rounds = _fixture_world(tmp_path)
    ledger = tmp_path / "ledger.jsonl"
    tl.TokenLedger(str(ledger)).append(tl.LedgerEntry(
        engine="claude", card=CARD, round=2, role="reviewer", model_host="cloud", prompt_tokens=7,
        completion_tokens=3, tokens_source="claude_json"))
    v = tv.collect(str(ledger), str(jobs), rounds, [], claude_projects_dir=str(projects))
    r2 = next(r for r in v["rounds"] if r["round"] == 2)
    assert r2["reviewer_tokens"] == 10 and r2["builder_tokens"] == 30000


def test_collector_uses_claude_projects_dir(tmp_path: Path, monkeypatch):
    from types import SimpleNamespace
    from factory.metrics import collector as col
    jobs, projects, _ = _fixture_world(tmp_path)
    for n in (1, 2, 3):
        (jobs / f"{CARD}.r{n}.status").write_text(f"done engine=strands tests=0 verdict=APPROVE\n")
    monkeypatch.setenv("FACTORY_METRICS_CLAUDE_PROJECTS", str(projects))
    src = col.Sources(jobs_dir=str(jobs), tasks_dir=str(tmp_path / "tasks"), kanban_db=str(tmp_path / "k.db"),
                      repo_dir=str(tmp_path), serve_log=str(tmp_path / "serve.log"),
                      bench_glob=str(tmp_path / "none-*.jsonl"), health_log=None, state_dir=str(tmp_path / "state"))
    assert src.claude_projects_dir == str(projects)
    snap = col.refresh(src, runner=lambda cmd: SimpleNamespace(returncode=1, stdout="", stderr=""), now=1.8e9)
    v = snap["tokens"]["view"]
    assert v["by_class"]["claude"]["total"] > 0 and snap["sources"]["claude_projects_dir"] == str(projects)


def test_conftest_isolates_host_claude_transcripts():
    assert ct.default_projects_dir() != os.path.join(os.path.expanduser("~"), ".claude", "projects")


# --------------------------------------------------------------------------- going forward + UI + docs

def test_legacy_claude_builder_line_records_usage(tmp_path: Path):
    """The unscoped claude builder path of factory-job.sh writes a per-round usage row and still logs the text."""
    job = (REPO / "ops" / "hermes" / "factory-job.sh").read_text().splitlines()
    start = next(
        i for i, l in enumerate(job)
        if l.strip() == 'if [ "$engine" = claude ]; then'
        and i + 1 < len(job) and "claude_auth_tokenfile_first" in job[i + 1]
    )
    end = next(
        i for i in range(start, min(start + 15, len(job)))
        if "factory.metrics.cloud_usage claude" in job[i]
    )
    block = "\n".join(job[start:end + 1])
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    out = {"type": "result", "result": "built it\n", "usage": {"input_tokens": 12, "output_tokens": 34,
                                                               "cache_read_input_tokens": 56}}
    (bin_ / "claude").write_text(f"#!/bin/sh\ncat <<'EOF'\n{json.dumps(out)}\nEOF\n")
    (bin_ / "claude").chmod(0o755)
    (tmp_path / "p.txt").write_text("p")
    ledger_dir = tmp_path / "state"
    # Native path (claude_auth_tokenfile_first returns false): same usage recording as pre-#274.
    script = (f'card={CARD} round=4 engine=claude J="{tmp_path}" S="{tmp_path}/{CARD}.r4" P="{tmp_path}/p.txt" '
              f'PY="{sys.executable}"\n'
              'claude_auth_tokenfile_first(){ return 1; }\n' + block + "\nfi\n")
    env = dict(os.environ, PATH=f"{bin_}:{os.environ['PATH']}", PYTHONPATH=str(REPO),
               FACTORY_METRICS_STATE_DIR=str(ledger_dir))
    r = subprocess.run(["/bin/bash", "-c", script], env=env, capture_output=True, text=True, timeout=60)
    assert "built it" in r.stdout
    rows = list(tl.iter_rows(str(ledger_dir / tl.LEDGER_FILENAME)))
    assert len(rows) == 1 and (rows[0].engine, rows[0].role, rows[0].round, rows[0].prompt_tokens) == (
        "claude", "builder", 4, 12)


def test_dashboard_shows_unknown_and_coverage():
    js = (REPO / "ops" / "hermes" / "plugins" / "factory-metrics" / "dashboard" / "dist" / "index.js").read_text()
    for needle in ('function ku(v)', '"unknown"', "rounds with full data", "Rounds with token data",
                   "Unknown / partial", '"Coverage"', 'r.coverage !== "not_run"', "ku(r.claude_tokens)"):
        assert needle in js, needle


def test_docs_cover_factory92():
    doc = (REPO / "docs" / "token-ledger.md").read_text()
    for needle in ("factory-92", "~/.claude/projects", "unknown", "partial", "FACTORY_METRICS_CLAUDE_PROJECTS",
                   "no usage data", "Hermes cron"):
        assert needle in doc, needle
