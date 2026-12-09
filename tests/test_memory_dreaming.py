"""Tests for factory.memory.dreaming — nightly local dreaming job (card 37).

Rules:
- tmp_path trees only: temp HOME / HERMES_HOME / KB root. The real
  ~/code/garvis-memory and ~/.hermes are never touched.
- Process and cron checks run through a stub runner (no real pgrep/hermes),
  so results do not depend on what is running on the machine.
- The model is a fake callable; no network. Cost: $0.
"""
from __future__ import annotations

import abc
import importlib.util
import json
import os
import subprocess
import sys
import time
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from factory.memory.dreaming import (  # noqa: E402
    DreamingJob,
    DreamingReport,
    busy_reasons,
    collect_inputs,
    dreaming_confirm,
    export_review_fix_dataset,
    is_idle,
    is_local_endpoint,
)
from factory.memory.dreaming import hermes_config  # noqa: E402
from factory.memory.dreaming.job import _assert_outside_repo, _parse_llm_json  # noqa: E402

OPS = REPO / "ops" / "memory"
CARD = "factory-99-example"
NOW = datetime(2026, 10, 31, 10, 0, tzinfo=timezone.utc)  # 03:00 LA


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


class _Res:
    def __init__(self, rc=0, stdout=""):
        self.returncode, self.stdout = rc, stdout


def make_runner(pids="", ps="", crons="", cron_rc=0, calls=None):
    """Stub for subprocess: pgrep / ps / hermes cron list / git."""
    def run(cmd):
        if calls is not None:
            calls.append(cmd)
        if cmd[0] == "pgrep":
            return _Res(0, pids) if pids else _Res(1, "")
        if cmd[0] == "ps":
            return _Res(0, ps)
        if cmd[:3] == ["hermes", "cron", "list"]:
            return _Res(cron_rc, crons)
        return _Res(1, "")
    return run


IDLE = make_runner()


def make_kb(tmp_path: Path) -> Path:
    root = tmp_path / "kb"
    for t in ("policy", "preference", "fact", "episodic", "trace"):
        (root / t).mkdir(parents=True)
    return root


def make_flags(tmp_path: Path, extra: str = "") -> Path:
    p = tmp_path / "factory-flags.yaml"
    p.write_text("kb_mcp: on\npersonal_memory: readonly\n" + extra)
    return p


def make_jobs(tmp_path: Path) -> Path:
    j = tmp_path / "hermes" / "handoffs" / "jobs"
    j.mkdir(parents=True)
    return j


def add_round(jobs: Path, card: str, rnd: int, review: str, fix: str | None = None,
              mtime: float | None = None) -> Path:
    rp = jobs / f"{card}.r{rnd}.review.md"
    rp.write_text(review)
    (jobs / f"{card}.r{rnd}.log").write_text(f"round {rnd} log")
    (jobs / f"{card}.r{rnd}.prompt").write_text(f"# {card}\nRepo: local-llm-software-factory\n")
    paths = [rp]
    if fix is not None:
        dp = jobs / f"{card}.r{rnd + 1}.diff"
        dp.write_text(fix)
        paths.append(dp)
    t = mtime if mtime is not None else (NOW - timedelta(hours=2)).timestamp()
    for p in paths:
        os.utime(p, (t, t))
    return rp


def fake_llm(reply: dict | str, calls: list | None = None):
    def _llm(messages):
        if calls is not None:
            calls.append(messages)
        return reply if isinstance(reply, str) else json.dumps(reply)
    return _llm


def job(tmp_path, kb, jobs, llm, now=NOW, runner=IDLE, **kw) -> DreamingJob:
    flags = kw.pop("flags", None) or make_flags(tmp_path)
    return DreamingJob(
        kb_root=str(kb), flags_path=str(flags),
        jobs_dir=str(jobs), repo_dir=None, llm=llm, runner=runner, now=now, **kw,
    )


def frontmatter(path: Path) -> dict:
    text = path.read_text()
    head = text.split("\n---\n", 1)[0]
    out = {}
    for line in head.splitlines():
        if line.startswith("- ") and ": " in line:
            k, v = line[2:].split(": ", 1)
            out[k] = v
    return out


DISTILLED = {
    "episode": "Reviewer found the idle gate always reported idle; fixed in next round.",
    "lessons": [
        {"type": "policy", "name": "stub-process-checks",
         "content": "Tests must stub process checks instead of calling real pgrep."},
        {"type": "fact", "name": "hermes-cron-limit",
         "content": "Hermes cron scripts are capped at 3600 seconds."},
    ],
}


# ---------------------------------------------------------------------------
# Idle gate (stubbed runner — independent of machine state)
# ---------------------------------------------------------------------------


def test_idle_when_nothing_runs(tmp_path):
    assert busy_reasons(runner=IDLE, jobs_dir=make_jobs(tmp_path)) == []
    assert is_idle(runner=IDLE, jobs_dir=make_jobs(tmp_path / "x"))


def test_busy_when_agent_process_runs(tmp_path):
    runner = make_runner(pids="4242\n", ps="  PID  PPID ARGS\n 4242 1 bash factory-job.sh c hermes 2\n")
    reasons = busy_reasons(runner=runner, jobs_dir=make_jobs(tmp_path))
    assert reasons == ["local agent process running"]


def test_gate_uses_orchestrator_pattern(tmp_path):
    calls = []
    busy_reasons(runner=make_runner(calls=calls), jobs_dir=make_jobs(tmp_path))
    pgrep = next(c for c in calls if c[0] == "pgrep")
    for needle in ("factory-job", "strands_session", "hermes chat", "agy"):
        assert needle in pgrep[-1]


def test_busy_when_fj_cron_scheduled(tmp_path):
    runner = make_runner(crons="  abc [active]\n    Name:      fj-factory-40-x-r2\n")
    reasons = busy_reasons(runner=runner, jobs_dir=make_jobs(tmp_path))
    assert any("fj-factory-40-x-r2" in r for r in reasons)


def test_non_fj_cron_does_not_block(tmp_path):
    runner = make_runner(crons="  abc [active]\n    Name:      garvis-dreaming\n    Name:      kanban-tick\n")
    assert is_idle(runner=runner, jobs_dir=make_jobs(tmp_path))


def test_busy_fails_closed_when_cron_list_fails(tmp_path):
    reasons = busy_reasons(runner=make_runner(cron_rc=1), jobs_dir=make_jobs(tmp_path))
    assert reasons == ["hermes cron list failed"]


def test_paused_fj_cron_does_not_block(tmp_path):
    """Paused fj- crons are ignored; dreaming sees idle."""
    runner = make_runner(
        crons="  abc123 [paused]\n    Name:      fj-factory-40-x-r2\n"
    )
    assert is_idle(runner=runner, jobs_dir=make_jobs(tmp_path))


def test_paused_fj_cron_in_reason_when_active_also_present(tmp_path):
    """Only active fj- names appear in the busy reason."""
    runner = make_runner(
        crons="  abc123 [paused]\n    Name:      fj-legacy-r1\n"
        "  def456 [active]\n    Name:      fj-factory-40-x-r2\n"
    )
    reasons = busy_reasons(runner=runner, jobs_dir=make_jobs(tmp_path))
    fj_reason = [r for r in reasons if "fj-" in r]
    assert len(fj_reason) == 1
    assert "fj-factory-40-x-r2" in fj_reason[0]
    assert "fj-legacy-r1" not in fj_reason[0]


def test_completed_fj_cron_does_not_block(tmp_path):
    """Completed fj- crons are ignored."""
    runner = make_runner(
        crons="  abc123 [completed]\n    Name:      fj-factory-40-x-r2\n"
    )
    assert is_idle(runner=runner, jobs_dir=make_jobs(tmp_path))


def test_headerless_fj_cron_output_fails_closed(tmp_path):
    """Job names without a parseable "<id> [state]" header count as busy."""
    runner = make_runner(crons="    Name:      fj-x-r1\n")
    assert not is_idle(runner=runner, jobs_dir=make_jobs(tmp_path))


@pytest.mark.parametrize("state", ["scheduled", "enabled"])
def test_non_paused_non_completed_state_counts_as_busy(tmp_path, state):
    runner = make_runner(crons=f"  abc123 [{state}]\n    Name:      fj-factory-40-x-r2\n")
    reasons = busy_reasons(runner=runner, jobs_dir=make_jobs(tmp_path))
    assert any("fj-factory-40-x-r2" in r for r in reasons)


def test_empty_cron_list_message_is_idle(tmp_path):
    runner = make_runner(crons="No scheduled jobs.\n")
    assert is_idle(runner=runner, jobs_dir=make_jobs(tmp_path))


@pytest.mark.parametrize("status,busy", [("running", True), ("started r2", True),
                                         ("done approved", False), ("aborted rc=1", False)])
def test_round_lock_status_files(tmp_path, status, busy):
    jobs = make_jobs(tmp_path)
    (jobs / f"{CARD}.r2.status").write_text(status + "\n")
    assert (not is_idle(runner=IDLE, jobs_dir=jobs)) is busy


def test_run_skips_busy_and_logs_report(tmp_path):
    kb, jobs = make_kb(tmp_path), make_jobs(tmp_path)
    (jobs / f"{CARD}.r1.status").write_text("running")
    calls = []
    report = job(tmp_path, kb, jobs, fake_llm(DISTILLED, calls)).run()
    assert report.skipped and report.skipped_reason.startswith("busy")
    assert calls == []
    text = (kb / "reports" / "dreaming-2026-10-31.md").read_text()
    assert "SKIPPED" in text and "busy" in text


# ---------------------------------------------------------------------------
# Local endpoint (class P)
# ---------------------------------------------------------------------------


def _endpoints(tmp_path: Path, url: str, local: bool = True) -> Path:
    p = tmp_path / "model-endpoints.yaml"
    p.write_text(
        "MODEL_ENDPOINT: ep\nendpoints:\n  ep:\n"
        f"    base_url: {url}\n    model: qwen3.6-35b-4bit\n    local: {str(local).lower()}\n"
    )
    return p


def test_registry_off_resolves_direct_loopback(tmp_path):
    assert is_local_endpoint(flags_path=str(make_flags(tmp_path)))


@pytest.mark.parametrize("url", [
    "https://api.example.com/v1/qwen2.5",
    "http://qwen.example.net:8000/v1",
    "http://10.0.0.5:8000/v1",
])
def test_registry_on_refuses_non_loopback_even_if_named_qwen(tmp_path, url):
    flags = make_flags(tmp_path, "model_registry: on\n")
    assert not is_local_endpoint(flags_path=str(flags),
                                 config_path=str(_endpoints(tmp_path, url)))


def test_registry_on_accepts_loopback(tmp_path):
    flags = make_flags(tmp_path, "model_registry: on\n")
    assert is_local_endpoint(flags_path=str(flags),
                             config_path=str(_endpoints(tmp_path, "http://127.0.0.1:8000/v1")))


def test_run_refuses_cloud_endpoint_without_calling_model(tmp_path):
    kb, jobs = make_kb(tmp_path), make_jobs(tmp_path)
    add_round(jobs, CARD, 1, "review", "diff")
    calls = []
    flags = make_flags(tmp_path, "model_registry: on\n")
    report = job(tmp_path, kb, jobs, fake_llm(DISTILLED, calls), flags=flags,
                 endpoint_config_path=str(_endpoints(tmp_path, "https://api.example.com/v1"))).run()
    assert report.skipped and "not local" in report.skipped_reason
    assert calls == []
    assert list((kb / "fact").iterdir()) == []


# ---------------------------------------------------------------------------
# Inputs
# ---------------------------------------------------------------------------


def test_collect_inputs_parses_card_round_and_filters_by_date(tmp_path):
    jobs = make_jobs(tmp_path)
    add_round(jobs, "factory-37-memory-dreaming", 4, "r4 review", "r5 diff")
    add_round(jobs, "factory-12-old", 1, "old review", "old diff",
              mtime=(NOW - timedelta(days=3)).timestamp())
    items = collect_inputs(jobs, NOW - timedelta(hours=24), NOW)
    assert [(i.card, i.round) for i in items] == [("factory-37-memory-dreaming", 4)]
    assert items[0].fix == "r5 diff" and items[0].notes == "round 4 log"


def test_collect_inputs_uses_git_commit_when_no_diff_file(tmp_path):
    jobs = make_jobs(tmp_path)
    add_round(jobs, CARD, 2, "review")
    seen = []

    t = int((NOW - timedelta(hours=1)).timestamp())

    def runner(cmd):
        seen.append(cmd)
        if cmd[3:5] == ["log", "--all"]:
            return _Res(0, f"abc\x1fp0\x1f{t}\x1f{CARD} r3: fix\n")
        if cmd[3] == "show":
            return _Res(0, "commit abc\nfactory-99-example r3: fix\n+code")
        return _Res(1, "")

    items = collect_inputs(jobs, NOW - timedelta(hours=24), NOW, repo_dir=tmp_path, runner=runner,
                           use_gh=False)
    assert items[0].fix.endswith("+code") and items[0].fix_source == f"git:{CARD} r3"
    assert seen[-1][3:] == ["show", "--no-color", "--format=commit %H%n%s", "abc"]


def test_parse_llm_json_tolerates_fences_and_think():
    assert _parse_llm_json('<think>x {"no"}</think>```json\n{"episode": "e"}\n```') == {"episode": "e"}


# ---------------------------------------------------------------------------
# End-to-end: episodic + lessons with provenance, through the single writer
# ---------------------------------------------------------------------------


def test_run_writes_episode_and_lessons_with_provenance(tmp_path):
    kb, jobs = make_kb(tmp_path), make_jobs(tmp_path)
    review = add_round(jobs, CARD, 3, "Finding 1: idle gate wrong.", "diff --git a b")
    calls = []
    report = job(tmp_path, kb, jobs, fake_llm(DISTILLED, calls)).run()
    assert not report.skipped
    assert (report.added, report.model) == (3, "mlx-community/Inkling-2-Mini-4bit")
    assert "Card: factory-99-example" in calls[0][1]["content"]

    ep = kb / "episodic" / f"{CARD}-r3.md"
    pol = kb / "policy" / "stub-process-checks.md"
    fact = kb / "fact" / "hermes-cron-limit.md"
    for path in (ep, pol, fact):
        prov = frontmatter(path)
        assert prov["author"] == "dreaming"
        assert prov["source"] == str(review)
        assert prov["card"] == CARD and prov["round"] == "3"
        assert prov["model"] == "mlx-community/Inkling-2-Mini-4bit"
        assert prov["timestamp"] and prov["entry_id"]
    assert "round 3" in ep.read_text()
    report_md = (kb / "reports" / "dreaming-2026-10-31.md").read_text()
    assert "Added: 3" in report_md and "Queued deletes: 0" in report_md


def test_run_dedupes_existing_lessons(tmp_path):
    kb, jobs = make_kb(tmp_path), make_jobs(tmp_path)
    add_round(jobs, CARD, 1, "a", "d1")
    add_round(jobs, CARD, 2, "b", "d2")  # same lessons distilled twice
    report = job(tmp_path, kb, jobs, fake_llm(DISTILLED)).run()
    assert report.added == 4  # 2 episodes + 2 lessons
    assert report.deduped == 2
    assert sorted(p.name for p in (kb / "policy").iterdir()) == ["stub-process-checks.md"]


def test_similar_lesson_is_merged_via_supersede(tmp_path):
    kb, jobs = make_kb(tmp_path), make_jobs(tmp_path)
    (kb / "policy" / "stub-checks.md").write_text(
        "---\n- author: user\n- entry_id: old1\n---\n"
        "Tests must stub process checks instead of calling the real pgrep.")
    add_round(jobs, CARD, 1, "a", "d")
    llm = fake_llm({"episode": "", "lessons": [DISTILLED["lessons"][0]]})
    report = job(tmp_path, kb, jobs, llm).run()
    assert (report.merged, report.added) == (1, 0)
    v1 = kb / "policy" / "stub-checks_v1.md"
    prov = frontmatter(v1)
    assert prov["merged_from"] == "old1" and prov["supersedes"] == "old1"
    assert prov["model"] == "mlx-community/Inkling-2-Mini-4bit"
    assert (kb / "policy" / "stub-checks.md").exists()  # history kept


def test_outdated_lesson_gets_superseded_by_link(tmp_path):
    kb, jobs = make_kb(tmp_path), make_jobs(tmp_path)
    (kb / "fact" / "script-limit.md").write_text(
        "---\n- author: user\n- entry_id: old2\n---\nHermes scripts may run forever.")
    add_round(jobs, CARD, 1, "a", "d")
    lesson = dict(DISTILLED["lessons"][1], supersedes="script-limit")
    report = job(tmp_path, kb, jobs, fake_llm({"episode": "", "lessons": [lesson]})).run()
    assert (report.added, report.superseded) == (1, 1)
    new_id = frontmatter(kb / "fact" / "hermes-cron-limit.md")["entry_id"]
    stub = kb / "fact" / "script-limit_v1.md"
    prov = frontmatter(stub)
    assert prov["superseded_by"] == new_id
    assert prov["superseded_by_entry"] == "fact/hermes-cron-limit"
    assert "Superseded by fact/hermes-cron-limit" in stub.read_text()
    assert (kb / "fact" / "script-limit.md").exists()


def test_obsolete_lesson_goes_to_approval_queue_not_deleted(tmp_path):
    kb, jobs = make_kb(tmp_path), make_jobs(tmp_path)
    old = kb / "fact" / "wrong-thing.md"
    old.write_text("---\n- author: user\n---\nSomething wrong.")
    add_round(jobs, CARD, 1, "a", "d")
    llm = fake_llm({"episode": "", "lessons": [],
                    "obsolete": [{"type": "fact", "name": "wrong-thing", "reason": "disproved"}]})
    report = job(tmp_path, kb, jobs, llm).run()
    assert report.queued_deletes == 1
    assert old.exists() and old.read_text().endswith("Something wrong.")
    queued = list((kb / "approval_queue").glob("delete-fact-wrong-thing-*.json"))
    assert len(queued) == 1
    req = json.loads(queued[0].read_text())
    assert req["action"] == "delete" and req["reason"] == "disproved"
    assert req["provenance"]["author"] == "dreaming" and req["provenance"]["card"] == CARD


def test_model_failure_is_reported_not_fatal(tmp_path):
    kb, jobs = make_kb(tmp_path), make_jobs(tmp_path)
    add_round(jobs, CARD, 1, "a", "d")
    report = job(tmp_path, kb, jobs, fake_llm("I cannot comply")).run()
    assert not report.skipped and report.added == 0
    assert any("distill failed" in d for d in report.details)
    assert report.dataset_count == 1


def test_run_skips_when_kb_writer_flag_off(tmp_path):
    kb, jobs = make_kb(tmp_path), make_jobs(tmp_path)
    flags = tmp_path / "off.yaml"
    flags.write_text("kb_mcp: off\n")
    report = job(tmp_path, kb, jobs, fake_llm(DISTILLED), flags=flags).run()
    assert report.skipped and "single writer" in report.skipped_reason


def test_dreaming_confirm_policy():
    good = {"memory_type": "fact", "provenance": {
        "author": "dreaming", "source": "s", "card": "c", "round": "1", "model": "q"}}
    assert dreaming_confirm(good)
    assert not dreaming_confirm({**good, "memory_type": "preference"})
    assert not dreaming_confirm({**good, "provenance": {**good["provenance"], "model": ""}})
    assert not dreaming_confirm({**good, "provenance": {**good["provenance"], "author": "user"}})


# ---------------------------------------------------------------------------
# Dataset
# ---------------------------------------------------------------------------


def test_dataset_written_outside_repo_with_manifest(tmp_path):
    kb, jobs = make_kb(tmp_path), make_jobs(tmp_path)
    add_round(jobs, CARD, 1, "review one", "fix one")
    add_round(jobs, CARD, 2, "review two")  # no fix yet -> not a pair
    report = job(tmp_path, kb, jobs, fake_llm(DISTILLED)).run()
    path = Path(report.dataset_path)
    assert path == kb / "datasets" / "review-fix-2026-10-31.jsonl"
    assert REPO.resolve() not in path.resolve().parents
    rows = [json.loads(ln) for ln in path.read_text().splitlines()]
    assert [(r["card"], r["round"], r["review"], r["fix"]) for r in rows] == \
        [(CARD, 1, "review one", "fix one")]
    manifest = json.loads((kb / "datasets" / "manifest.json").read_text())
    assert manifest["total_pairs"] == 1 and manifest["new_since_last_training"] == 1


def test_dataset_counter_does_not_recount_pairs(tmp_path):
    kb, jobs = make_kb(tmp_path), make_jobs(tmp_path)
    add_round(jobs, CARD, 1, "review one", "fix one")
    items = collect_inputs(jobs, NOW - timedelta(days=1), NOW)
    assert export_review_fix_dataset(kb, "2026-10-31", items)[1:3] == (1, 1)
    assert export_review_fix_dataset(kb, "2026-11-01", items)[1:3] == (0, 1)
    add_round(jobs, CARD, 3, "review three", "fix three")
    items = collect_inputs(jobs, NOW - timedelta(days=1), NOW)
    assert export_review_fix_dataset(kb, "2026-11-01", items)[1:3] == (1, 2)


def test_second_night_uses_window_since_last_success(tmp_path):
    kb, jobs = make_kb(tmp_path), make_jobs(tmp_path)
    add_round(jobs, CARD, 1, "review one", "fix one")
    first = job(tmp_path, kb, jobs, fake_llm(DISTILLED)).run()
    calls = []
    second = job(tmp_path, kb, jobs, fake_llm(DISTILLED, calls), now=NOW + timedelta(days=1)).run()
    assert first.dataset_count == 1
    assert (second.dataset_count, second.cumulative_new, second.added) == (0, 1, 0)
    assert calls == []


def test_dataset_refuses_path_inside_repo():
    with pytest.raises(ValueError):
        _assert_outside_repo(REPO / "datasets")
    with pytest.raises(ValueError):
        export_review_fix_dataset(REPO / "tmp-kb-should-not-exist", "2026-10-31", [])
    assert not (REPO / "tmp-kb-should-not-exist").exists()


def test_default_dataset_root_is_outside_repo(monkeypatch):
    monkeypatch.delenv("GARVIS_MEMORY_ROOT", raising=False)
    monkeypatch.delenv("KB_MEMORY_ROOT", raising=False)
    j = DreamingJob(runner=IDLE)
    assert REPO.resolve() not in j._kb_root.parents and j._kb_root != REPO.resolve()


def test_gitignore_guards_dataset_and_kb_paths():
    lines = (REPO / ".gitignore").read_text().splitlines()
    for pat in ("review-fix-*.jsonl", "datasets/", "garvis-memory/"):
        assert pat in lines


def test_report_summary():
    r = DreamingReport(date="2026-10-31", added=2, dataset_path="/x", dataset_count=1, cumulative_new=4)
    assert "added=2" in r.summary() and "cumulative_new=4" in r.summary()
    assert "SKIPPED" in DreamingReport(date="d", skipped=True, skipped_reason="busy").summary()


# ---------------------------------------------------------------------------
# factory-41: review->fix pair harvest (sources, backfill, privacy, manifest)
# ---------------------------------------------------------------------------

APPROVE = "Looks good.\n\nVERDICT: APPROVE\n"
CHANGES = "Fix the bug.\n\nVERDICT: CHANGES REQUESTED\n"


def _ts(delta: timedelta) -> float:
    return (NOW + delta).timestamp()


def fake_git(commits=(), refs=(), slug="https://github.com/o/r.git", prs=None,
             diffs=None, calls=None):
    """Stub for git/gh. commits: (sha, parents, time, subject); refs: (ref, sha)."""
    def run(cmd):
        if calls is not None:
            calls.append(cmd)
        if cmd[0] == "git" and cmd[3:5] == ["log", "--all"]:
            return _Res(0, "".join(f"{s}\x1f{' '.join(p)}\x1f{int(t)}\x1f{subj}\n"
                                   for s, p, t, subj in commits))
        if cmd[0] == "git" and cmd[3] == "for-each-ref":
            return _Res(0, "".join(f"{r}\t{s}\n" for r, s in refs))
        if cmd[0] == "git" and cmd[3] == "show":
            return _Res(0, "".join(f"commit {s}\n+patch {s}\n" for s in cmd[6:]))
        if cmd[0] == "git" and cmd[3:5] == ["remote", "get-url"]:
            return _Res(0, slug + "\n") if slug else _Res(1, "")
        if cmd[:3] == ["gh", "pr", "list"]:
            return _Res(0, json.dumps(prs)) if prs is not None else _Res(1, "")
        if cmd[:3] == ["gh", "pr", "diff"]:
            return _Res(0, (diffs or {}).get(cmd[3], ""))
        return make_runner()(cmd)
    return run


@pytest.fixture
def no_subprocess(monkeypatch):
    """Any real subprocess (git, gh) from the job module fails the test."""
    from factory.memory.dreaming import job as jobmod

    def boom(*a, **k):
        raise AssertionError(f"real subprocess called: {a}")
    monkeypatch.setattr(jobmod.subprocess, "run", boom)


def test_pr_diff_is_preferred_fix_and_needs_no_git(tmp_path, no_subprocess):
    jobs = make_jobs(tmp_path)
    add_round(jobs, CARD, 1, CHANGES, "legacy diff")
    pr_diff = jobs / f"{CARD}.r2.pr.diff"
    pr_diff.write_text("pr diff r2")
    os.utime(pr_diff, (_ts(timedelta(hours=-1)),) * 2)
    calls = []
    items = collect_inputs(jobs, NOW - timedelta(days=1), NOW, repo_dir=tmp_path,
                           runner=fake_git(calls=calls))
    assert items[0].fix == "pr diff r2" and items[0].fix_source.endswith(f"{CARD}.r2.pr.diff")
    assert calls == []


def test_review_md_claude_is_fallback_only(tmp_path):
    jobs = make_jobs(tmp_path)
    (jobs / f"{CARD}.r1.review.md.claude").write_text("claude-only review")
    add_round(jobs, CARD, 2, "md review")
    (jobs / f"{CARD}.r2.review.md.claude").write_text("shadowed")
    items = collect_inputs(jobs, NOW - timedelta(days=1), NOW, backfill=True)
    assert [(i.round, i.review) for i in items] == [(1, "claude-only review"), (2, "md review")]


def test_git_fallback_uses_branch_commits_between_rounds(tmp_path, no_subprocess):
    jobs = make_jobs(tmp_path)
    add_round(jobs, CARD, 1, CHANGES, mtime=_ts(timedelta(hours=-10)))
    add_round(jobs, CARD, 2, CHANGES, mtime=_ts(timedelta(hours=-5)))
    commits = [
        ("m1", ["base", "c3"], _ts(timedelta(hours=-1)), f"Merge pull request #9 from o/card/{CARD}"),
        ("c3", ["c2"], _ts(timedelta(hours=-3)), "fix(x): address r2 review"),          # r2 fix
        ("c2", ["c1"], _ts(timedelta(hours=-7)), f"{CARD} r2: uncommitted SDE changes"),  # r1 fix
        ("c1", ["base"], _ts(timedelta(hours=-8)), "fix(x): address r1 review"),         # r1 fix
        ("c0", ["base"], _ts(timedelta(hours=-6)), "other card work"),                  # not on branch
        ("base", [], _ts(timedelta(hours=-20)), "init"),
    ]
    calls = []
    items = collect_inputs(jobs, NOW - timedelta(days=1), NOW, repo_dir=tmp_path,
                           runner=fake_git(commits, calls=calls), use_gh=False)
    fixes = {i.round: i.fix for i in items}
    assert fixes[1] == "commit c1\n+patch c1\ncommit c2\n+patch c2\n"
    assert fixes[2] == "commit c3\n+patch c3\n"
    assert all(i.fix_source == f"git:{CARD} r{i.round + 1}" for i in items)
    assert sum(1 for c in calls if c[3:5] == ["log", "--all"]) == 1  # one index per run


def test_git_fallback_reads_unmerged_local_branch(tmp_path, no_subprocess):
    jobs = make_jobs(tmp_path)
    add_round(jobs, CARD, 1, CHANGES)
    commits = [("b1", ["main0"], _ts(timedelta(hours=-1)), "wip fix"),
               ("main0", [], _ts(timedelta(days=-2)), "init")]
    refs = [(f"refs/heads/card/{CARD}", "b1"), ("refs/heads/main", "main0")]
    items = collect_inputs(jobs, NOW - timedelta(days=1), NOW, repo_dir=tmp_path,
                           runner=fake_git(commits, refs), use_gh=False)
    assert items[0].fix == "commit b1\n+patch b1\n"


def test_approval_gets_no_fix_lookup_and_is_not_exported(tmp_path, no_subprocess):
    kb, jobs = make_kb(tmp_path), make_jobs(tmp_path)
    add_round(jobs, CARD, 3, APPROVE)
    calls = []
    items = collect_inputs(jobs, NOW - timedelta(days=1), NOW, repo_dir=tmp_path,
                           runner=fake_git(prs=[], calls=calls))
    assert [(i.round, i.approved, i.fix) for i in items] == [(3, True, "")]  # still distilled
    assert calls == []
    res = export_review_fix_dataset(kb, "2026-10-31", items)
    assert (res.written, res.no_fix) == (0, 1)


def test_gh_fallback_lists_once_matches_branch_and_uses_latest_round(tmp_path, no_subprocess):
    jobs = make_jobs(tmp_path)
    add_round(jobs, CARD, 1, CHANGES, mtime=_ts(timedelta(days=-5)))
    add_round(jobs, CARD, 2, CHANGES, mtime=_ts(timedelta(days=-4)))
    add_round(jobs, "factory-98-other", 1, CHANGES, mtime=_ts(timedelta(days=-4)))
    prs = [{"number": 7, "headRefName": f"card/{CARD}", "title": "unrelated title",
            "mergedAt": (NOW - timedelta(hours=2)).isoformat().replace("+00:00", "Z")},
           {"number": 3, "headRefName": "card/factory-98-other",
            "mergedAt": (NOW - timedelta(days=3)).isoformat()}]
    calls = []
    items = collect_inputs(jobs, NOW - timedelta(days=1), NOW, repo_dir=tmp_path,
                           runner=fake_git(prs=prs, diffs={"7": "+pr seven"}, calls=calls))
    # nightly: only the card whose PR merged inside the window, latest round only
    assert [(i.card, i.round, i.fix, i.fix_source) for i in items] == \
        [(CARD, 2, "+pr seven", "gh:o/r#7")]
    gh_calls = [c for c in calls if c[0] == "gh"]
    assert gh_calls[0][:3] == ["gh", "pr", "list"] and "o/r" in gh_calls[0]
    assert [c[:4] for c in gh_calls[1:]] == [["gh", "pr", "diff", "7"]]


def test_gh_disabled_or_unavailable_is_a_clean_no_op(tmp_path, no_subprocess):
    jobs = make_jobs(tmp_path)
    add_round(jobs, CARD, 1, CHANGES)
    calls = []
    items = collect_inputs(jobs, NOW - timedelta(days=1), NOW, repo_dir=tmp_path,
                           runner=fake_git(calls=calls), use_gh=False)
    assert items[0].fix == "" and not any(c[0] == "gh" for c in calls)
    items = collect_inputs(jobs, NOW - timedelta(days=1), NOW, repo_dir=tmp_path,
                           runner=fake_git(prs=None))  # gh pr list fails (no auth)
    assert items[0].fix == "" and items[0].fix_source == ""


def test_gh_open_pr_is_never_a_fix(tmp_path, no_subprocess):
    """r3 review: an open PR (only updatedAt, bumped by the review comment)
    holds the reviewed code, not a fix -- no pair, no ledger entry."""
    kb, jobs = make_kb(tmp_path), make_jobs(tmp_path)
    add_round(jobs, CARD, 1, CHANGES, mtime=_ts(timedelta(hours=-3)))
    prs = [{"number": 7, "headRefName": f"card/{CARD}", "mergedAt": None,
            "updatedAt": (NOW - timedelta(hours=1)).isoformat()}]
    calls = []
    for backfill in (False, True):
        items = collect_inputs(jobs, NOW - timedelta(days=1), NOW, repo_dir=tmp_path,
                               runner=fake_git(prs=prs, diffs={"7": "+reviewed"}, calls=calls),
                               backfill=backfill)
        assert [(i.round, i.fix, i.fix_source) for i in items] == [(1, "", "")]
    assert not any(c[:3] == ["gh", "pr", "diff"] for c in calls)
    assert export_review_fix_dataset(kb, "d", items).written == 0
    assert not (kb / "datasets" / "exported-pairs.txt").exists()


def test_gh_pr_merged_before_review_or_equal_to_reviewed_diff_is_skipped(tmp_path, no_subprocess):
    jobs = make_jobs(tmp_path)
    add_round(jobs, CARD, 1, CHANGES, mtime=_ts(timedelta(hours=-3)))
    early = [{"number": 7, "headRefName": f"card/{CARD}",
              "mergedAt": (NOW - timedelta(hours=5)).isoformat()}]
    items = collect_inputs(jobs, NOW, NOW, repo_dir=tmp_path, backfill=True,
                           runner=fake_git(prs=early, diffs={"7": "+x"}))
    assert items[0].fix == ""
    (jobs / f"{CARD}.r1.pr.diff").write_text("+reviewed code\n")
    merged = [dict(early[0], mergedAt=(NOW - timedelta(hours=1)).isoformat())]
    items = collect_inputs(jobs, NOW, NOW, repo_dir=tmp_path, backfill=True,
                           runner=fake_git(prs=merged, diffs={"7": "+reviewed code\n"}))
    assert (items[0].fix, items[0].fix_source) == ("", "")
    items = collect_inputs(jobs, NOW, NOW, repo_dir=tmp_path, backfill=True,
                           runner=fake_git(prs=merged, diffs={"7": "+real fix\n"}))
    assert (items[0].fix, items[0].fix_source) == ("+real fix\n", "gh:o/r#7")


def test_git_errors_are_a_clean_no_op(tmp_path, no_subprocess):
    jobs = make_jobs(tmp_path)
    add_round(jobs, CARD, 1, CHANGES)

    def broken(cmd):
        raise OSError("git exploded")

    items = collect_inputs(jobs, NOW - timedelta(days=1), NOW, repo_dir=tmp_path, runner=broken)
    assert [(i.round, i.fix) for i in items] == [(1, "")]


def test_nightly_window_checked_before_reading_patches(tmp_path, no_subprocess):
    jobs = make_jobs(tmp_path)
    add_round(jobs, CARD, 1, CHANGES, mtime=_ts(timedelta(days=-9)))
    commits = [("c1", ["base"], _ts(timedelta(days=-8)), f"{CARD} r2: fix"),
               ("base", [], _ts(timedelta(days=-10)), "init")]
    prs = [{"number": 1, "headRefName": "card/factory-98-x", "mergedAt": "2026-10-01T00:00:00Z"}]
    calls = []
    assert collect_inputs(jobs, NOW - timedelta(days=1), NOW, repo_dir=tmp_path,
                          runner=fake_git(commits, prs=prs, calls=calls)) == []
    assert not any(c[0] == "git" and c[3] == "show" for c in calls)
    assert not any(c[:3] == ["gh", "pr", "diff"] for c in calls)


def test_nightly_catches_fix_landing_after_review_night(tmp_path):
    jobs = make_jobs(tmp_path)
    add_round(jobs, CARD, 1, CHANGES, mtime=_ts(timedelta(days=-3)))
    assert collect_inputs(jobs, NOW - timedelta(days=1), NOW) == []
    fix = jobs / f"{CARD}.r2.pr.diff"
    fix.write_text("late fix")
    os.utime(fix, (_ts(timedelta(hours=-1)),) * 2)
    assert [i.fix for i in collect_inputs(jobs, NOW - timedelta(days=1), NOW)] == ["late fix"]


def test_backfill_ignores_window(tmp_path):
    jobs = make_jobs(tmp_path)
    add_round(jobs, CARD, 1, CHANGES, "old fix", mtime=_ts(timedelta(days=-60)))
    assert collect_inputs(jobs, NOW - timedelta(days=1), NOW) == []
    assert [i.fix for i in collect_inputs(jobs, NOW, NOW, backfill=True)] == ["old fix"]


def test_backfill_job_is_dataset_only_and_idempotent(tmp_path):
    kb, jobs = make_kb(tmp_path), make_jobs(tmp_path)
    add_round(jobs, CARD, 1, CHANGES, "fix one", mtime=_ts(timedelta(days=-60)))
    add_round(jobs, CARD, 2, CHANGES, "fix two", mtime=_ts(timedelta(days=-59)))
    calls = []
    first = job(tmp_path, kb, jobs, fake_llm(DISTILLED, calls)).backfill()
    assert (first.skipped, first.backfill, first.dataset_count, first.cumulative_new) == \
        (False, True, 2, 2)
    assert calls == [] and not (kb / "reports" / "dreaming-state.json").exists()
    assert "backfill" in first.summary()
    second = job(tmp_path, kb, jobs, fake_llm(DISTILLED, calls)).backfill()
    assert (second.dataset_count, second.cumulative_new) == (0, 2)
    # the nightly pass after a backfill does not re-export either
    nightly = job(tmp_path, kb, jobs, fake_llm(DISTILLED), now=NOW + timedelta(days=60)).run()
    assert nightly.dataset_count == 0
    assert json.loads((kb / "datasets" / "manifest.json").read_text())["total_pairs"] == 2


def test_backfill_skips_when_busy(tmp_path):
    kb, jobs = make_kb(tmp_path), make_jobs(tmp_path)
    report = job(tmp_path, kb, jobs, fake_llm(DISTILLED),
                 runner=make_runner(crons="  abc [active]\n    Name:      fj-x-r1\n")).backfill()
    assert report.skipped and report.skipped_reason.startswith("busy")


def test_content_hash_dedups_same_pair_under_new_id(tmp_path):
    kb, jobs = make_kb(tmp_path), make_jobs(tmp_path)
    add_round(jobs, CARD, 1, CHANGES, "fix")
    items = collect_inputs(jobs, NOW, NOW, backfill=True)
    assert export_review_fix_dataset(kb, "2026-10-31", items).written == 1
    items[0].round = 9  # same (review, fix) content, different pair id
    assert export_review_fix_dataset(kb, "2026-10-31", items).written == 0
    ledger = (kb / "datasets" / "exported-pairs.txt").read_text().splitlines()
    assert len(ledger) == 1 and ledger[0].startswith(f"{CARD}.r1\t")


def test_legacy_ledger_ids_without_hash_still_dedupe(tmp_path):
    kb, jobs = make_kb(tmp_path), make_jobs(tmp_path)
    (kb / "datasets").mkdir()
    (kb / "datasets" / "exported-pairs.txt").write_text(f"{CARD}.r1\n")
    add_round(jobs, CARD, 1, CHANGES, "fix")
    assert export_review_fix_dataset(kb, "d", collect_inputs(jobs, NOW, NOW, backfill=True)).written == 0


@pytest.mark.parametrize("text", [
    "contact me at jane.doe@fastmail.fm",
    "call 415-555-0123 tomorrow",
    "lives at 742 Evergreen Terrace Ave",
    "token ghp_" + "a" * 36,
    "key sk-proj-" + "Ab_9-" * 8,
    "AKIAABCDEFGHIJKLMNOP",
    "-----BEGIN OPENSSH PRIVATE KEY-----",
    "password: hunter2",
    "read /Users" + "/someone/Library/Messages/chat.db",
    "~/Library/Mail/V10",
    "copied ~/code/garvis-memory/preference/likes-tea.md",
])
def test_privacy_filter_drops_personal_data(tmp_path, text):
    kb, jobs = make_kb(tmp_path), make_jobs(tmp_path)
    add_round(jobs, CARD, 1, CHANGES + text, "fix")
    add_round(jobs, CARD, 2, CHANGES, "clean fix\n+ " + text)
    items = collect_inputs(jobs, NOW, NOW, backfill=True)
    res = export_review_fix_dataset(kb, "2026-10-31", items)
    assert (res.written, res.privacy_dropped) == (0, 2)
    data = (kb / "datasets").glob("*")
    assert not any(text in p.read_text() for p in data)


def test_privacy_filter_keeps_ordinary_factory_reviews():
    from factory.memory.dreaming.job import privacy_reason

    ok = ("Dataset stays under ~/code/garvis-memory/datasets/ (class P).\n"
          "Co-Authored-By: Claude <noreply@anthropic.com>\n"
          "max_tokens = 512; api_key_env: null; sha 3f2a9c1e; 2026-10-31T10:00:00Z\n")
    assert privacy_reason(ok) == ""


@pytest.mark.parametrize("code", [
    'api_key = os.environ["OPENAI_API_KEY"]',
    "api_key: Optional[str] = None",
    "address: str",
    "preference = load_preference(name)",
    "secret = cfg.get('secret')",
    'assert send(to="alice@example.com")',
    "user@host.test",
])
def test_privacy_filter_keeps_ordinary_code(code):
    from factory.memory.dreaming.job import privacy_reason

    assert privacy_reason("+    " + code) == ""


@pytest.mark.parametrize("text", [
    'password = "hunter2"', "secret: hunter2.", "email: jane@fastmail.fm", "jane@example.co.uk",
])
def test_privacy_code_exemptions_stay_narrow(text):
    from factory.memory.dreaming.job import privacy_reason

    assert privacy_reason(text) == "class_p"


def test_private_terms_file_drops_contact_names(tmp_path):
    kb, jobs = make_kb(tmp_path), make_jobs(tmp_path)
    (kb / "privacy").mkdir()
    (kb / "privacy" / "private-terms.txt").write_text("# contacts\nZanzibar Quill\n")
    add_round(jobs, CARD, 1, CHANGES + "ping zanzibar quill about it", "fix")
    add_round(jobs, CARD, 2, CHANGES, "fix two")
    res = export_review_fix_dataset(kb, "d", collect_inputs(jobs, NOW, NOW, backfill=True))
    assert (res.written, res.privacy_dropped) == (1, 1)


def test_privacy_dropped_is_not_recounted_on_rerun(tmp_path):
    kb, jobs = make_kb(tmp_path), make_jobs(tmp_path)
    add_round(jobs, CARD, 1, CHANGES + "mail bob@proton.me", "fix")
    items = collect_inputs(jobs, NOW, NOW, backfill=True)
    assert export_review_fix_dataset(kb, "d1", items).privacy_dropped == 1
    assert export_review_fix_dataset(kb, "d2", items).privacy_dropped == 0
    manifest = json.loads((kb / "datasets" / "manifest.json").read_text())
    assert manifest["privacy_dropped"] == 1 and manifest["total_pairs"] == 0
    assert "bob@" not in (kb / "datasets" / "exported-pairs.txt").read_text()


def test_only_factory_code_cards_are_eligible(tmp_path):
    kb, jobs = make_kb(tmp_path), make_jobs(tmp_path)
    add_round(jobs, "inbox-01-triage", 1, CHANGES, "fix")
    (jobs / "inbox-01-triage.r1.prompt").write_text("# inbox\nRepo: garvis-inbox. Data class: P.\n")
    add_round(jobs, "no-prompt-card", 1, CHANGES, "fix")
    (jobs / "no-prompt-card.r1.prompt").unlink()
    add_round(jobs, CARD, 1, CHANGES, "fix")
    res = export_review_fix_dataset(kb, "d", collect_inputs(jobs, NOW, NOW, backfill=True))
    assert (res.written, res.ineligible) == (1, 2)


def test_manifest_arithmetic_and_files_map(tmp_path):
    kb, jobs = make_kb(tmp_path), make_jobs(tmp_path)
    mpath = kb / "datasets" / "manifest.json"
    add_round(jobs, CARD, 1, CHANGES, "fix one")
    export_review_fix_dataset(kb, "2026-10-30", collect_inputs(jobs, NOW, NOW, backfill=True))
    m = json.loads(mpath.read_text())
    m["new_since_last_training"] = 0          # factory-38 trained and reset
    m["files"]["review-fix-2026-01-01.jsonl"] = 0  # stale zero entry, no file
    mpath.write_text(json.dumps(m))
    add_round(jobs, CARD, 2, CHANGES, "fix two")
    add_round(jobs, CARD, 3, CHANGES, "fix three")
    export_review_fix_dataset(kb, "2026-10-31", collect_inputs(jobs, NOW, NOW, backfill=True))
    m = json.loads(mpath.read_text())
    assert (m["total_pairs"], m["new_since_last_training"]) == (3, 2)
    assert m["files"] == {"review-fix-2026-10-30.jsonl": 1, "review-fix-2026-10-31.jsonl": 2}
    # rerun on the same date: nothing new, no zero-count or new entries
    before = dict(m)
    export_review_fix_dataset(kb, "2026-10-31", collect_inputs(jobs, NOW, NOW, backfill=True))
    export_review_fix_dataset(kb, "2026-11-01", collect_inputs(jobs, NOW, NOW, backfill=True))
    after = json.loads(mpath.read_text())
    assert {k: v for k, v in after.items() if k != "updated_at"} == \
        {k: v for k, v in before.items() if k != "updated_at"}
    assert not (kb / "datasets" / "review-fix-2026-11-01.jsonl").exists()


def test_empty_data_is_a_clean_no_op(tmp_path, no_subprocess):
    kb = make_kb(tmp_path)
    missing = tmp_path / "no-such-jobs"
    assert collect_inputs(missing, NOW, NOW, repo_dir=tmp_path, runner=fake_git(), backfill=True) == []
    report = job(tmp_path, kb, missing, fake_llm(DISTILLED)).backfill()
    assert not report.skipped and report.dataset_count == 0
    m = json.loads((kb / "datasets" / "manifest.json").read_text())
    assert (m["total_pairs"], m["new_since_last_training"], m["files"]) == (0, 0, {})
    assert list((kb / "datasets").glob("review-fix-*.jsonl")) == []


def test_report_shows_privacy_and_ineligible_counts(tmp_path):
    kb, jobs = make_kb(tmp_path), make_jobs(tmp_path)
    add_round(jobs, CARD, 1, CHANGES + "x@yahoo.co", "fix")
    report = job(tmp_path, kb, jobs, fake_llm(DISTILLED)).backfill()
    assert "privacy_dropped=1" in report.summary()
    md = (kb / "reports" / "dreaming-2026-10-31.md").read_text()
    assert "Privacy-dropped pairs (count only): 1" in md and "x@yahoo.co" not in md


def test_main_backfill_flag_dispatches(monkeypatch):
    from factory.memory.dreaming import job as jobmod

    seen = []
    monkeypatch.setattr(jobmod.DreamingJob, "backfill",
                        lambda self: seen.append(("backfill", self._use_gh)) or DreamingReport(date="d"))
    monkeypatch.setattr(jobmod.DreamingJob, "run",
                        lambda self: seen.append(("run", self._use_gh)) or DreamingReport(date="d"))
    assert jobmod.main(["--backfill", "--no-gh"]) == 0 and jobmod.main([]) == 0
    assert seen == [("backfill", False), ("run", True)]


# ---------------------------------------------------------------------------
# Hermes plugin: on_memory_write
# ---------------------------------------------------------------------------


@pytest.fixture
def plugin(monkeypatch):
    agent_pkg = types.ModuleType("agent")
    agent_pkg.__path__ = []
    mod = types.ModuleType("agent.memory_provider")

    class MemoryProvider(abc.ABC):
        @property
        @abc.abstractmethod
        def name(self): ...

        @abc.abstractmethod
        def is_available(self): ...

        @abc.abstractmethod
        def initialize(self, session_id, **kwargs): ...

        @abc.abstractmethod
        def get_tool_schemas(self): ...

        def on_memory_write(self, action, target, content, metadata=None):
            return None

    mod.MemoryProvider = MemoryProvider
    agent_pkg.memory_provider = mod
    monkeypatch.setitem(sys.modules, "agent", agent_pkg)
    monkeypatch.setitem(sys.modules, "agent.memory_provider", mod)
    plugin_dir = REPO / "ops" / "hermes" / "memory-provider"
    spec = importlib.util.spec_from_file_location(
        "garvis_plugin_dreaming_test", plugin_dir / "__init__.py",
        submodule_search_locations=[str(plugin_dir)])
    m = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, m)
    spec.loader.exec_module(m)
    return m


META = {"write_origin": "background_review", "session_id": "s1", "card": CARD,
        "round": "2", "model": "qwen3.6-35b-4bit"}


def _provider(plugin, tmp_path, flags=None):
    kb = make_kb(tmp_path)
    p = plugin.GarvisMemoryProvider(kb_root=str(kb), flags_path=str(flags or make_flags(tmp_path)))
    return kb, p


def test_on_memory_write_add_reaches_kb_with_provenance(plugin, tmp_path):
    kb, p = _provider(plugin, tmp_path)
    res = p.on_memory_write("add", "memory", "Prefers small PRs.", metadata=META)
    assert res["status"] == "saved"
    prov = frontmatter(Path(res["path"]))
    assert Path(res["path"]).parent == kb / "fact"
    assert prov["author"] == "hermes-memory-write" and prov["source"] == "background_review"
    assert prov["card"] == CARD and prov["round"] == "2" and prov["model"] == "qwen3.6-35b-4bit"
    assert prov["session_id"] == "s1"


def test_on_memory_write_duplicate_add_is_skipped(plugin, tmp_path):
    _, p = _provider(plugin, tmp_path)
    p.on_memory_write("add", "memory", "Same thing.", metadata=META)
    assert p.on_memory_write("add", "memory", "Same thing.", metadata=META)["status"] == "skipped-duplicate"


def test_on_memory_write_user_target_is_preference(plugin, tmp_path):
    kb, p = _provider(plugin, tmp_path)
    res = p.on_memory_write("add", "user", "Likes dark mode.", metadata=META)
    assert Path(res["path"]).parent == kb / "preference"


def test_on_memory_write_replace_supersedes(plugin, tmp_path):
    kb, p = _provider(plugin, tmp_path)
    first = p.on_memory_write("add", "memory", "Old fact.", metadata=META)
    res = p.on_memory_write("replace", "memory", "New fact.",
                            metadata={**META, "previous_content": "Old fact."})
    assert res["status"] == "superseded"
    assert Path(first["path"]).exists() and Path(res["new_path"]).read_text().endswith("New fact.")


def test_on_memory_write_remove_queues_delete(plugin, tmp_path):
    kb, p = _provider(plugin, tmp_path)
    first = p.on_memory_write("add", "memory", "Temp fact.", metadata=META)
    res = p.on_memory_write("remove", "memory", "",
                            metadata={**META, "previous_content": "Temp fact."})
    assert res["status"] == "queued"
    assert Path(first["path"]).exists()
    assert len(list((kb / "approval_queue").glob("*.json"))) == 1


def test_on_memory_write_never_raises(plugin, tmp_path):
    off = tmp_path / "off.yaml"
    off.write_text("kb_mcp: off\n")
    _, p = _provider(plugin, tmp_path, flags=off)
    assert p.on_memory_write("add", "memory", "x", metadata=META)["status"] == "error"


def test_on_memory_write_overrides_hermes_hook(plugin):
    base = sys.modules["agent.memory_provider"].MemoryProvider.on_memory_write
    assert plugin.GarvisMemoryProvider.on_memory_write is not base


# ---------------------------------------------------------------------------
# Hermes config (curator) round-trip
# ---------------------------------------------------------------------------

CONFIG = """# hermes config
model:
  default: qwen  # keep me
api_keys:
  secret: "sk-DO-NOT-PRINT"
curator:
  enabled: true
  interval_hours: 168
"""


def test_curator_enable_is_idempotent_and_restore_returns_original(tmp_path):
    cfg, state = tmp_path / "config.yaml", tmp_path / "prev.json"
    cfg.write_text(CONFIG)
    assert hermes_config.enable(cfg, state) == {"consolidate": True, "interval_hours": 24}
    text = cfg.read_text()
    assert "consolidate: true" in text and "interval_hours: 24" in text
    assert "# keep me" in text and '"sk-DO-NOT-PRINT"' in text
    saved = state.read_text()
    assert hermes_config.enable(cfg, state) == {}
    assert state.read_text() == saved  # second enable keeps the original values
    hermes_config.restore(cfg, state)
    assert cfg.read_text() == CONFIG
    assert not state.exists()


# ---------------------------------------------------------------------------
# Shell scripts (temp HOME / HERMES_HOME, fake hermes CLI)
# ---------------------------------------------------------------------------

FAKE_HERMES = r"""#!/bin/bash
echo "$*" >> "$HERMES_HOME/hermes-calls.log"
JOBS="$HERMES_HOME/fake-cron-jobs.txt"
case "$1 $2" in
  "cron list") cat "$JOBS" 2>/dev/null; exit 0 ;;
  "cron create")
    [ "${FAKE_CREATE_RC:-0}" = 0 ] || { echo "error: bad args"; exit 1; }
    while [ $# -gt 0 ]; do [ "$1" = --name ] && echo "    Name:      $2" >> "$JOBS"; shift; done
    exit 0 ;;
  "cron remove"|"cron pause") : > "$JOBS"; exit 0 ;;
esac
exit 0
"""


@pytest.fixture
def shell_env(tmp_path):
    home = tmp_path / "home"
    hh = home / ".hermes"
    (hh / "bin").mkdir(parents=True)
    hermes = hh / "bin" / "hermes"
    hermes.write_text(FAKE_HERMES)
    hermes.chmod(0o755)
    (hh / "config.yaml").write_text(CONFIG)
    env = {
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        "HOME": str(home),
        "HERMES_HOME": str(hh),
        "HERMES_BIN": str(hermes),
        "GARVIS_VENV_PYTHON": sys.executable,
        "GARVIS_MEMORY_ROOT": str(tmp_path / "kb"),
    }
    return env, hh


def sh(script: str, env: dict, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", str(OPS / script), *args], env=env,
                          capture_output=True, text=True, timeout=60)


def test_enable_creates_backup_curator_and_cron_once(shell_env):
    env, hh = shell_env
    r1 = sh("enable-dreaming.sh", env)
    assert r1.returncode == 0, r1.stderr
    backups = list(hh.glob("config.yaml.bak-before-dreaming-*"))
    assert len(backups) == 1 and backups[0].read_text() == CONFIG
    assert "consolidate: true" in (hh / "config.yaml").read_text()
    assert "sk-DO-NOT-PRINT" not in r1.stdout + r1.stderr
    wrapper = hh / "scripts" / "garvis-dreaming.sh"
    assert "dreaming-cron.sh" in wrapper.read_text()
    calls = (hh / "hermes-calls.log").read_text().splitlines()
    create = [c for c in calls if c.startswith("cron create")]
    assert create == ["cron create 0,30 3-5 * * * --name garvis-dreaming --no-agent "
                      "--script garvis-dreaming.sh --deliver local"]
    assert "gateway restart" in r1.stdout

    r2 = sh("enable-dreaming.sh", env)
    assert r2.returncode == 0, r2.stderr
    assert "already exists" in r2.stdout
    calls = (hh / "hermes-calls.log").read_text().splitlines()
    assert len([c for c in calls if c.startswith("cron create")]) == 1
    assert "restart" not in " ".join(c for c in calls if not c.startswith("cron"))


def test_enable_refuses_while_round_running_unless_force(shell_env):
    env, hh = shell_env
    jobs = hh / "handoffs" / "jobs"
    jobs.mkdir(parents=True)
    (jobs / f"{CARD}.r1.status").write_text("running")
    r = sh("enable-dreaming.sh", env)
    assert r.returncode != 0 and "round is running" in r.stderr
    assert not list(hh.glob("config.yaml.bak-before-dreaming-*"))
    assert sh("enable-dreaming.sh", env, "--force").returncode == 0


def test_enable_refuses_while_fj_cron_scheduled(shell_env):
    env, hh = shell_env
    (hh / "fake-cron-jobs.txt").write_text("    Name:      fj-factory-40-x-r1\n")
    r = sh("enable-dreaming.sh", env)
    assert r.returncode != 0 and "fj- cron" in r.stderr


def test_enable_fails_loudly_when_cron_create_fails(shell_env):
    env, hh = shell_env
    r = sh("enable-dreaming.sh", {**env, "FAKE_CREATE_RC": "1"})
    assert r.returncode != 0 and "cron create failed" in r.stderr
    assert "Created" not in r.stdout and "created cron job" not in r.stdout


def test_disable_removes_cron_and_restores_curator(shell_env, tmp_path):
    env, hh = shell_env
    kb = Path(env["GARVIS_MEMORY_ROOT"])
    (kb / "fact").mkdir(parents=True)
    (kb / "fact" / "keep.md").write_text("keep")
    assert sh("enable-dreaming.sh", env).returncode == 0
    r = sh("disable-dreaming.sh", env)
    assert r.returncode == 0, r.stderr
    assert (hh / "config.yaml").read_text() == CONFIG
    assert "cron remove garvis-dreaming" in (hh / "hermes-calls.log").read_text()
    assert (kb / "fact" / "keep.md").read_text() == "keep"
    assert "sk-DO-NOT-PRINT" not in r.stdout + r.stderr


def test_disable_falls_back_to_newest_backup(shell_env):
    env, hh = shell_env
    (hh / "config.yaml.bak-before-dreaming-20261001-000000").write_text("old: 1\n")
    (hh / "config.yaml.bak-before-dreaming-20261030-000000").write_text("newest: 1\n")
    (hh / "config.yaml").write_text("curator:\n  consolidate: true\n")
    r = sh("disable-dreaming.sh", env, "--pause")
    assert r.returncode == 0, r.stderr
    assert (hh / "config.yaml").read_text() == "newest: 1\n"
    assert "newest backup" in r.stdout


# -- dreaming-cron.sh ----------------------------------------------------------

FAKE_PY = """#!/bin/bash
echo "called" >> "$HERMES_HOME/py-calls.log"
echo "Dreaming summary rc=$FAKE_RC"
exit "$FAKE_RC"
"""

FAKE_REPORT = """#!/bin/bash
echo "$*" >> "$HERMES_HOME/acks.log"
"""


def _cron_env(shell_env, tmp_path, rc: int, clock: str):
    env, hh = shell_env
    py = tmp_path / "fakepy"
    py.write_text(FAKE_PY)
    py.chmod(0o755)
    rep = tmp_path / "fakereport"
    rep.write_text(FAKE_REPORT)
    rep.chmod(0o755)
    return {**env, "GARVIS_VENV_PYTHON": str(py), "FACTORY_REPORT": str(rep),
            "FAKE_RC": str(rc), "DREAMING_CLOCK": clock}, hh


def _done_files(hh: Path):
    return list((hh / "logs" / "dreaming-state").glob("*.done"))


def test_cron_success_acks_and_marks_done(shell_env, tmp_path):
    env, hh = _cron_env(shell_env, tmp_path, 0, "03:00")
    r = sh("dreaming-cron.sh", env)
    assert r.returncode == 0
    assert "garvis-dreaming dreaming-done" in (hh / "acks.log").read_text()
    assert len(_done_files(hh)) == 1
    # later slots tonight are no-ops
    assert sh("dreaming-cron.sh", env).returncode == 0
    assert (hh / "py-calls.log").read_text().count("called") == 1


def test_cron_busy_retries_at_next_slot_without_ack(shell_env, tmp_path):
    env, hh = _cron_env(shell_env, tmp_path, 2, "03:30")
    r = sh("dreaming-cron.sh", env)
    assert r.returncode == 0
    assert not (hh / "acks.log").exists() and not _done_files(hh)
    assert "retrying at the next 30-min slot" in (hh / "logs" / "dreaming.log").read_text()
    assert "completed" not in (hh / "logs" / "dreaming.log").read_text()


def test_cron_busy_on_last_slot_logs_skipped_busy(shell_env, tmp_path):
    env, hh = _cron_env(shell_env, tmp_path, 2, "05:30")
    r = sh("dreaming-cron.sh", env)
    assert r.returncode == 0
    assert "skipped: busy" in (hh / "logs" / "dreaming.log").read_text()
    assert "dreaming-skipped" in (hh / "acks.log").read_text()
    assert len(_done_files(hh)) == 1


def test_cron_error_exits_nonzero_and_acks_failure(shell_env, tmp_path):
    env, hh = _cron_env(shell_env, tmp_path, 1, "03:00")
    r = sh("dreaming-cron.sh", env)
    assert r.returncode == 1
    assert "dreaming-failed" in (hh / "acks.log").read_text()
    assert "completed" not in (hh / "logs" / "dreaming.log").read_text()
    assert not _done_files(hh)


def test_cron_script_never_kills_or_sleeps():
    text = (OPS / "dreaming-cron.sh").read_text()
    body = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))
    for word in ("kill", "pkill", "sleep"):
        assert word not in body


def test_job_main_exit_codes(monkeypatch):
    from factory.memory.dreaming import job as jobmod

    for report, rc in [(DreamingReport(date="d"), 0),
                       (DreamingReport(date="d", skipped=True, skipped_reason="busy: x"), 2),
                       (DreamingReport(date="d", skipped=True, skipped_reason="endpoint is not local"), 3)]:
        monkeypatch.setattr(jobmod.DreamingJob, "run", lambda self, r=report: r)
        assert jobmod.main([]) == rc
