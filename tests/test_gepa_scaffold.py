"""factory-48c (L2): GEPA prompt-variant scaffold.

Covers the flag (off no-op, on refused, default off), SDE / skill baselines,
reflection parsing, class-O filtering, theme clustering, candidate output under
state/learn/prompt-candidates/, the class-P scan, Pareto scoring and the CLI.
All inputs are local fixtures; nothing outside tmp_path is written.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from factory.flags import REPO_ROOT, prompt_variant_mode
from factory.learn import gepa_scaffold as gs

NOW = datetime(2026, 11, 24, 12, 0, 0, tzinfo=timezone.utc)
STAMP = "20261124T120000Z"
SKILL_REL = "ops/hermes/skills/garvis/SKILL.md"

FIXTURE = [
    {"card": "c1", "round": 1, "data_class": "O", "severity": "MAJOR",
     "text": "Tests write into real state instead of tmp_path"},
    {"card": "c2", "round": 2, "data_class": "O", "severity": "BLOCKING",
     "text": "Tests write into real state `tests/test_x.py:12`"},
    {"card": "c3", "round": 1, "data_class": "O", "severity": "MAJOR",
     "text": "Missing flag check gates execution when the flag is off"},
    {"card": "c4", "round": 1, "data_class": "O", "severity": "MAJOR",
     "text": "Missing flag check gates execution in the CLI path"},
    {"card": "c4", "round": 2, "data_class": "O", "severity": "MAJOR",
     "text": "Unique one-off finding about something else entirely"},
    # Class-P / unknown class rows are dropped (fail closed).
    {"card": "p1", "round": 1, "data_class": "P", "severity": "MAJOR",
     "text": "Tests write into real state for a private repo"},
    {"card": "u1", "round": 1, "severity": "MAJOR",
     "text": "Tests write into real state with no class"},
]


def _flags(tmp_path: Path, value: str | None) -> str:
    cfg = tmp_path / "config"
    cfg.mkdir(exist_ok=True)
    p = cfg / "factory-flags.yaml"
    p.write_text("" if value is None else f"prompt_variant: {value}\n")
    return str(p)


def _fixture(tmp_path: Path, rows=FIXTURE) -> Path:
    p = tmp_path / "reflections.jsonl"
    p.write_text("\n".join(json.dumps(r) for r in rows) + "\nnot json\n")
    return p


def _run(tmp_path: Path, mode: str = "shadow", **kw):
    if "reflections_path" not in kw:
        kw["reflections_path"] = _fixture(tmp_path)
    return gs.run(flags_path=_flags(tmp_path, mode), state_dir=str(tmp_path / "learn"),
                  now=NOW, **kw)


def _tracked_snapshot():
    root = Path(REPO_ROOT)
    return {rel: (root / rel).read_text() for rel in (gs.SDE_SOURCE, SKILL_REL)}


# ── flag ──────────────────────────────────────────────────────────────

def test_flag_default_off_and_values(tmp_path):
    assert prompt_variant_mode(_flags(tmp_path, None)) == "off"
    assert prompt_variant_mode(str(tmp_path / "missing.yaml")) == "off"
    assert prompt_variant_mode(_flags(tmp_path, "bogus")) == "off"
    assert prompt_variant_mode(_flags(tmp_path, "off")) == "off"  # YAML bool
    assert prompt_variant_mode(_flags(tmp_path, "on")) == "on"    # YAML bool
    assert prompt_variant_mode(_flags(tmp_path, "shadow")) == "shadow"


def test_committed_flag_is_off():
    assert prompt_variant_mode(str(Path(REPO_ROOT) / "config" / "factory-flags.yaml")) == "off"


def test_off_is_noop(tmp_path):
    report = _run(tmp_path, "off")
    assert report["status"] == "off" and report["live_changed"] is False
    assert not (tmp_path / "learn").exists()


def test_on_is_refused_and_writes_nothing(tmp_path):
    with pytest.raises(gs.PromptVariantLiveRefused):
        _run(tmp_path, "on")
    assert not (tmp_path / "learn").exists()


# ── baselines ─────────────────────────────────────────────────────────

def test_sde_baseline_extracted_from_factory_job():
    text, source, sha = gs.load_baseline("sde")
    assert source == gs.SDE_SOURCE
    assert "You are working in the git worktree" in text
    assert "This is fix round" in text
    assert sha == gs.git_blob_sha((Path(REPO_ROOT) / gs.SDE_SOURCE).read_text())


def test_git_blob_sha_matches_git():
    assert gs.git_blob_sha("") == "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391"


def test_skill_baseline_and_bad_targets(tmp_path):
    text, source, _ = gs.load_baseline(f"skill:{SKILL_REL}")
    assert source == SKILL_REL and text == (Path(REPO_ROOT) / SKILL_REL).read_text()
    with pytest.raises(ValueError):
        gs.load_baseline("skill:../../etc/passwd")
    with pytest.raises(ValueError):
        gs.load_baseline("nonsense")


def test_sde_baseline_missing_line_raises(tmp_path):
    (tmp_path / "ops" / "hermes").mkdir(parents=True)
    (tmp_path / gs.SDE_SOURCE).write_text("#!/bin/bash\necho hi\n")
    with pytest.raises(ValueError):
        gs.load_baseline("sde", repo_root=tmp_path)


# ── reflections + themes ──────────────────────────────────────────────

def test_parse_review_keeps_blocking_major_only():
    review = "\n".join([
        "Summary: fine.",
        "1. **BLOCKING** — tests write into /Users" + "/someone/state directly (tests/test_a.py:3)",
        "2. (MAJOR) missing flag check in the CLI path",
        "3. MINOR: typo in docs",
        "Only BLOCKING/MAJOR => CHANGES REQUESTED",
        "VERDICT: CHANGES REQUESTED",
    ])
    found = gs.parse_review(review)
    assert [f["severity"] for f in found] == ["BLOCKING", "MAJOR"]
    assert found[0]["text"].startswith("tests write into ~/state")
    assert "/Users/" not in found[0]["text"]
    assert found[1]["text"] == "missing flag check in the CLI path"


def test_parse_review_accepts_finding_shapes():
    review = "\n".join([
        "1. **MAJOR — `factory/x.py:144-157` (`parse_review`).** counts summary lines as findings",
        "- **[BLOCKING]** writes into the live prompt file directly",
        "**BLOCKING** – the flag default is on instead of off",
        "### 3. MAJOR: tests touch the real state dir",
        "> 4. **MAJOR**: reads private task text into meta",
    ])
    found = gs.parse_review(review)
    assert [f["severity"] for f in found] == ["MAJOR", "BLOCKING", "BLOCKING", "MAJOR", "MAJOR"]
    assert found[1]["text"] == "writes into the live prompt file directly"
    assert found[3]["text"] == "tests touch the real state dir"


APPROVE_REVIEW = "\n".join([
    "Re-review of r1 findings:",
    "| 1 MAJOR: tests write into real state | **Fixed.** now uses tmp_path |",
    "All four MAJOR findings from r1 are fixed.",
    "The BLOCKING issue about the flag default is resolved.",
    "No BLOCKING or MAJOR findings.",
    "None of these is BLOCKING or MAJOR.",
    "No BLOCKING or MAJOR issues remain.",
    "**No BLOCKING or MAJOR issues.**",
    "There are no MAJOR problems here, only MINOR nits.",
    "- MAJOR: none found this round.",
    "1. MINOR — a typo in the docs",
    "VERDICT: APPROVE",
])


def test_parse_review_skips_summary_and_status_lines():
    assert gs.parse_review(APPROVE_REVIEW) == []


def test_approve_style_reviews_yield_no_themes(tmp_path):
    jobs, tasks = tmp_path / "jobs", tmp_path / "tasks"
    jobs.mkdir(), tasks.mkdir()
    for card in ("a", "b", "c"):
        (tasks / f"{card}.md").write_text(f"# {card}\nData class: O\n")
        (jobs / f"{card}.r2.review.md").write_text(APPROVE_REVIEW + "\n")
    rows, _ = gs.class_o_only(gs.reflections_from_jobs(jobs, tasks))
    assert rows == [] and gs.cluster_themes(rows, min_support=2) == []
    report = gs.run(flags_path=_flags(tmp_path, "shadow"), state_dir=str(tmp_path / "learn"),
                    jobs_dir=jobs, tasks_dir=tasks, now=NOW)
    assert report["status"] == "no-candidates" and report["themes"] == []


def test_agy_and_unnumbered_reviews_are_ignored(tmp_path):
    jobs, tasks = tmp_path / "jobs", tmp_path / "tasks"
    jobs.mkdir(), tasks.mkdir()
    (tasks / "a.md").write_text("# a\nData class: O\n")
    (jobs / "a.r1.agy.review.md").write_text("1. MAJOR: tests write into real state\n")
    (jobs / "a.review.md").write_text("1. MAJOR: tests write into real state\n")
    assert gs.reflections_from_jobs(jobs, tasks) == []


def test_same_second_runs_do_not_collide(tmp_path):
    r1 = _run(tmp_path)
    r2 = _run(tmp_path)
    assert r1["run_dir"] != r2["run_dir"]
    assert Path(r2["run_dir"]).name == f"{STAMP}-2"
    assert (Path(r1["run_dir"]) / "meta.json").exists()
    assert (Path(r2["run_dir"]) / "meta.json").exists()
    index = (tmp_path / "learn" / "prompt-candidates" / "index.jsonl").read_text().splitlines()
    assert [json.loads(l)["run_dir"] for l in index] == [r1["run_dir"], r2["run_dir"]]


def test_shared_helpers_are_public():
    from factory.learn.bandit_shadow import learn_dir
    from factory.runner.decider_shadow import task_data_class

    assert gs.learn_dir is learn_dir and gs.task_data_class is task_data_class


def test_reflections_from_jobs_carry_task_data_class(tmp_path):
    jobs, tasks = tmp_path / "jobs", tmp_path / "tasks"
    jobs.mkdir(), tasks.mkdir()
    (tasks / "a.md").write_text("# a — x\nData class: O\n")
    (tasks / "b.md").write_text("# b — y\nData class: P\n")
    for card in ("a", "b", "c"):  # c has no task spec
        (jobs / f"{card}.r1.review.md").write_text("1. MAJOR: tests write into real state\n")
    rows = gs.reflections_from_jobs(jobs, tasks)
    assert {(r["card"], r["data_class"]) for r in rows} == {("a", "O"), ("b", "P"), ("c", None)}
    kept, dropped = gs.class_o_only(rows)
    assert [r["card"] for r in kept] == ["a"] and dropped == 2


def test_theme_key_ignores_file_refs():
    assert gs.theme_key("Tests write into real state `tests/test_x.py:12`") == \
        gs.theme_key("Tests write into real state instead of tmp_path")


def test_cluster_themes_min_support_counts_distinct_cards():
    rows, _ = gs.class_o_only(FIXTURE)
    themes = gs.cluster_themes(rows, min_support=2)
    assert len(themes) == 2
    assert all(len(t["cards"]) == 2 for t in themes)
    assert gs.cluster_themes(rows, min_support=3) == []
    # Two findings on the same card are one card of support.
    same = [{"card": "x", "text": "tests write into real state"}] * 2
    assert gs.cluster_themes(same, min_support=2) == []


def test_pareto_front_and_dominance():
    entries = [
        {"id": "baseline", "scores": [0, 0], "chars": 10},
        {"id": "a", "scores": [1, 0], "chars": 20},
        {"id": "b", "scores": [1, 1], "chars": 30},
        {"id": "c", "scores": [1, 0], "chars": 25},  # dominated by a
    ]
    assert gs.pareto_front(entries) == ["baseline", "a", "b"]


# ── shadow run ────────────────────────────────────────────────────────

def test_shadow_writes_candidates_only_under_learn_dir(tmp_path):
    before = _tracked_snapshot()
    report = _run(tmp_path)
    assert _tracked_snapshot() == before  # live prompt + skill untouched

    run_dir = tmp_path / "learn" / "prompt-candidates" / "sde" / STAMP
    assert report["status"] == "candidates" and report["run_dir"] == str(run_dir)
    assert report["reflections"] == 5 and report["dropped_non_class_o"] == 2
    assert report["candidates"] == ["candidate-1", "candidate-2"]
    assert report["live_changed"] is False

    baseline = (run_dir / "baseline.md").read_text()
    assert baseline == gs.load_baseline("sde")[0]
    c2 = (run_dir / "candidate-2.md").read_text()
    assert c2.startswith(baseline.rstrip("\n")) and gs.LESSONS_HEADER in c2
    assert c2.count("- Avoid:") == 2
    diff = (run_dir / "candidate-2.diff").read_text()
    assert diff.startswith(f"--- a/{gs.SDE_SOURCE}") and "+- Avoid:" in diff

    meta = json.loads((run_dir / "meta.json").read_text())
    assert meta["mode"] == "shadow" and meta["live_changed"] is False
    assert meta["baseline_source"] == gs.SDE_SOURCE
    assert meta["proposer"] == "local-reflective"
    assert isinstance(meta["gepa_package_available"], bool)
    assert "git history" in meta["rollback"]
    # Provenance is IDs only; class-P / unknown cards never appear.
    assert meta["reflection_sources"] == ["c1.r1", "c2.r2", "c3.r1", "c4.r1", "c4.r2"]
    assert "p1" not in json.dumps(meta) and "u1" not in json.dumps(meta)
    assert meta["selected"] == "candidate-2"
    assert set(meta["pareto_front"]) == {"baseline", "candidate-1", "candidate-2"}
    scores = {e["id"]: sum(e["scores"]) for e in meta["entries"]}
    assert scores == {"baseline": 0, "candidate-1": 2, "candidate-2": 4}

    index = (tmp_path / "learn" / "prompt-candidates" / "index.jsonl").read_text().splitlines()
    assert len(index) == 1 and json.loads(index[0])["selected"] == "candidate-2"


def test_class_p_reflections_never_reach_candidates(tmp_path):
    _run(tmp_path)
    run_dir = tmp_path / "learn" / "prompt-candidates" / "sde" / STAMP
    for p in run_dir.glob("candidate-*"):
        assert "private repo" not in p.read_text() and "no class" not in p.read_text()


def test_class_p_marker_in_candidate_is_refused(tmp_path):
    rows = [{"card": f"c{i}", "round": 1, "data_class": "O", "severity": "MAJOR",
             "text": "password: hunter2 leaked into the logs"} for i in range(2)]
    report = _run(tmp_path, reflections_path=_fixture(tmp_path, rows))
    assert report["status"] == "no-candidates" and report["candidates"] == []
    assert report["refused"] and "hunter2" not in json.dumps(report)
    assert not (tmp_path / "learn" / "prompt-candidates" / "sde").exists()


def test_no_recurring_themes_logs_index_only(tmp_path):
    report = _run(tmp_path, min_support=5)
    assert report["status"] == "no-candidates" and report["run_dir"] is None
    root = tmp_path / "learn" / "prompt-candidates"
    assert not (root / "sde").exists()
    assert json.loads((root / "index.jsonl").read_text())["status"] == "no-candidates"


def test_skill_target_and_max_candidates(tmp_path):
    report = _run(tmp_path, target=f"skill:{SKILL_REL}", max_candidates=1)
    assert report["candidates"] == ["candidate-1"]
    run_dir = Path(report["run_dir"])
    assert run_dir.parent.name == "skill-ops-hermes-skills-garvis-SKILL.md"
    assert (run_dir / "baseline.md").read_text() == (Path(REPO_ROOT) / SKILL_REL).read_text()


def test_learn_dir_from_env(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_LEARN_STATE_DIR", str(tmp_path / "envlearn"))
    gs.run(flags_path=_flags(tmp_path, "shadow"), reflections_path=_fixture(tmp_path), now=NOW)
    assert (tmp_path / "envlearn" / "prompt-candidates" / "index.jsonl").exists()


# ── CLI ───────────────────────────────────────────────────────────────

def test_cli_shadow_and_refusal(tmp_path, capsys):
    args = ["--reflections", str(_fixture(tmp_path)), "--state-dir", str(tmp_path / "learn")]
    assert gs.main(args + ["--flags-path", _flags(tmp_path, "shadow")]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "candidates"

    assert gs.main(args + ["--flags-path", _flags(tmp_path, "on")]) == 2
    assert "PROMPT VARIANT REFUSED" in capsys.readouterr().err

    assert gs.main(args + ["--flags-path", _flags(tmp_path, "shadow"), "--target", "bad"]) == 1
    assert "PROMPT VARIANT ERROR" in capsys.readouterr().err
