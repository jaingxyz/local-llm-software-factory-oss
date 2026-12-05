"""Install, promote, reject and rollback for the default local-factory skill.

Fixtures only: isolated HOME / skill root / jobs dir under tmp_path. Never
touches the live ~/.hermes/config.yaml, port 8000, or a running factory job.
"""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import sys
import time

import pytest

from factory.learn import local_factory_skill as lfs
from factory.runner import hermes_builder as hb

REPO_ROOT = Path(__file__).resolve().parents[1]
REPO_SKILL = REPO_ROOT / "ops" / "hermes" / "skills" / "local-factory"
CORE = lfs.CORE_HEADING
LEARNED = lfs.LEARNED_HEADING


def _flags(path: Path, promote: str = "on", extra: str = "") -> Path:
    path.write_text(
        "kill_switch: off\n"
        f"local_factory_skill_promote: {promote}\n"
        + extra
    )
    return path


def _status(jobs: Path, card: str, n: int, verdict: str, model: str = "") -> None:
    jobs.mkdir(parents=True, exist_ok=True)
    extra = f" coder_model={model} coder_model_version=1 reviewer_model=claude reviewer_model_version=unknown" if model else ""
    path = jobs / f"{card}.r{n}.status"
    path.write_text(
        f"done engine=hermes tests=0 review_route=hermes-cron-claude-tokenfile-fallback verdict={verdict}{extra}\n"
    )
    # Linux stamps new files with a coarse clock that can read slightly older than time.time();
    # stamp the precise "now" so a card written after start_canary is never seen as older.
    now = time.time()
    os.utime(path, (now, now))


def _install_tree(tmp: Path) -> Path:
    dest = tmp / "skill"
    rc = lfs.install(home=str(tmp / "home"), src=REPO_SKILL, out=io.StringIO())
    # also copy to dest via src for unit tests that want a free-standing tree
    assert rc == 0
    # install writes under home/.hermes/skills/local-factory
    return tmp / "home" / ".hermes" / "skills" / "local-factory"


def test_packaged_skill_has_protected_core_and_learned_section():
    text = (REPO_SKILL / "SKILL.md").read_text()
    assert (REPO_SKILL / "CURRENT").read_text().strip() == "v3"
    assert (REPO_SKILL / "versions" / "v3" / "SKILL.md").read_text() == text
    assert (REPO_SKILL / "versions" / "v2" / "SKILL.md").is_file()
    assert (REPO_SKILL / "versions" / "v1" / "SKILL.md").is_file()
    assert (REPO_SKILL / "versions" / "v1" / "SKILL.md").read_text() != text
    assert CORE in text and LEARNED in text
    refs = list((REPO_SKILL / "references").glob("*.md"))
    assert {p.name for p in refs} >= {"model-switch.md", "versioning.md", "workflow.md"}
    v2_refs = REPO_SKILL / "versions" / "v3" / "references"
    for ref in refs:
        assert (v2_refs / ref.name).read_text() == ref.read_text()
    tree_text = text + "\n" + "\n".join(p.read_text() for p in sorted(refs))
    # exact rules the maintainer asked to encode (in SKILL.md or bundled references)
    for needle in (
        "release",
        "hold",
        "order",
        "rebase_to",
        "priority",
        "Engine: hermes (fallback: claude)",
        "2 failed local rounds",
        "round cap",
        "same trivial review finding repeats 2 or more rounds",
        "apply the fix directly as a reviewed change",
        "Never kill port 8000 mid-round",
        "Never host two models at once",
        "Never delete Hermes config or model files",
        "12 GB or 25% free",
        "stacked PRs",
        "cost caps at $0",
        "held cards stay held",
        "separate LaunchAgent label",
        "GET /v1/models",
        "coder and reviewer model and version",
        "plain language with no card numbers",
        "No state-change pings",
        "Test first",
        "Debug systematically",
        "Verify before done",
        "python -m factory.s0.cardsize",
        "At most 4 files and 6 bullets",
        "it is ON, not shadow",
        "FACTORY_MODEL_ID",
        "FACTORY_MODEL_CONTEXT",
        "frontier model",
        "agy as an alternative",
        "the local model (Hermes) writes the plan",
        "Claude grills that plan",
        "Only then does execution start",
        "Current plan section",
        "Plan update: none",
        "factory.docs.cli plan-update",
    ):
        assert needle in tree_text, f"missing rule text: {needle}"
        # standing rules stay in the always-loaded / protected Core section
        if needle in (
            "Never kill port 8000 mid-round",
            "Engine: hermes (fallback: claude)",
            "the local model (Hermes) writes the plan",
            "Claude grills that plan",
            "Only then does execution start",
            "Current plan section",
            "Plan update: none",
        ):
            _, core, _ = lfs.split_sections(text)
            assert needle in core, f"missing from protected Core section: {needle}"
    lfs.split_sections(text)
    assert lfs.core_hash(text)
    # Agent Skills frontmatter: name + description only (plus allowed optional keys)
    import re
    fm = re.match(r"^---\n(.*?)\n---", text, re.DOTALL)
    assert fm, "SKILL.md is missing YAML frontmatter"
    import yaml
    data = yaml.safe_load(fm.group(1))
    assert set(data) <= set(lfs.ALLOWED_FRONTMATTER)
    assert data["name"] == "local-factory"
    assert isinstance(data["description"], str) and "factory" in data["description"].lower()
    assert "when" in data["description"].lower() or "Use this skill" in data["description"]


def test_install_is_idempotent_backs_up_and_never_touches_user_config(tmp_path):
    home = tmp_path / "home"
    user_cfg = home / ".hermes" / "config.yaml"
    user_cfg.parent.mkdir(parents=True)
    user_cfg.write_text("model:\n  default: keep-me\n")
    before = user_cfg.read_text()
    buf = io.StringIO()
    assert lfs.install(home=str(home), src=REPO_SKILL, out=buf) == 0
    skill = home / ".hermes" / "skills" / "local-factory"
    profile = home / ".hermes" / "profiles" / "factory-builder" / "skills" / "local-factory"
    assert (skill / "SKILL.md").is_file()
    assert (skill / "versions" / "v1" / "SKILL.md").is_file()
    assert (skill / "references" / "workflow.md").is_file()
    assert (skill / "versions" / "v1" / "references" / "workflow.md").is_file()
    assert (skill / "scripts" / "rollback").stat().st_mode & 0o111
    assert (skill / "scripts" / "status").stat().st_mode & 0o111
    assert (skill / "CURRENT").read_text().strip() == "v3"
    assert (skill / "versions" / "v3" / "SKILL.md").is_file()
    assert (profile / "SKILL.md").is_file()
    assert (profile / "references" / "workflow.md").is_file()
    first = (skill / "SKILL.md").read_text()
    buf2 = io.StringIO()
    assert lfs.install(home=str(home), src=REPO_SKILL, out=buf2) == 0
    assert "up to date" in buf2.getvalue()
    assert (skill / "SKILL.md").read_text() == first
    # second install made no new backups of identical files
    assert user_cfg.read_text() == before
    # a content change is backed up, not overwritten silently
    (skill / "versions" / "v1" / "SKILL.md").write_text(first)  # same
    # force a replace of SKILL.md by writing a different packaged tree
    src = tmp_path / "src"
    src.mkdir()
    # reuse packaged tree but tweak changelog only to trigger a write
    import shutil
    shutil.copytree(REPO_SKILL, src, dirs_exist_ok=True)
    (src / "CHANGELOG.md").write_text((src / "CHANGELOG.md").read_text() + "\nnote\n")
    buf3 = io.StringIO()
    assert lfs.install(home=str(home), src=src, out=buf3) == 0
    assert "backup" in buf3.getvalue()
    backups = list((home / ".hermes" / "backups").glob("*CHANGELOG*"))
    assert backups
    assert user_cfg.read_text() == before


def test_install_dry_run_writes_nothing(tmp_path):
    home = tmp_path / "home"
    buf = io.StringIO()
    assert lfs.install(home=str(home), src=REPO_SKILL, dry_run=True, out=buf) == 0
    assert "write" in buf.getvalue() or "dry-run" in buf.getvalue()
    assert not (home / ".hermes" / "skills").exists()


def test_optional_settings_skipped_when_absent_and_left_alone_when_present(tmp_path):
    flags = tmp_path / "flags.yaml"
    flags.write_text("kill_switch: off\n")
    absent = lfs.optional_settings(flags_path=str(flags))
    assert all(v is None for v in absent.values())
    flags.write_text("kill_switch: off\nauto_planning: on\n")
    present = lfs.optional_settings(flags_path=str(flags))
    assert present["auto_planning"] == "on"
    assert present["card_planning"] is None
    buf = io.StringIO()
    lfs.install(home=str(tmp_path / "home"), src=REPO_SKILL, out=buf, flags_path=str(flags))
    assert "optional setting auto_planning: present (on), left as-is" in buf.getvalue()
    assert "optional setting card_planning: absent, skipped" in buf.getvalue()


def test_hermes_builder_install_also_installs_the_skill_and_skips_user_config(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("FACTORY_MODEL_ID", "qwen3.5-4b-4bit")
    monkeypatch.delenv("FACTORY_MODEL_CONTEXT", raising=False)
    monkeypatch.delenv("HERMES_HOME", raising=False)
    out = io.StringIO()
    rc = hb.install(home=str(home), out=out, env={"FACTORY_MODEL_ID": "qwen3.5-4b-4bit"})
    assert rc == 0, out.getvalue()
    assert hb.installed(str(home))
    skill = home / ".hermes" / "skills" / "local-factory" / "SKILL.md"
    assert skill.is_file()
    assert not (home / ".hermes" / "config.yaml").exists()
    # idempotent combined install
    out2 = io.StringIO()
    assert hb.install(home=str(home), out=out2, env={"FACTORY_MODEL_ID": "qwen3.5-4b-4bit"}) == 0
    assert "factory-builder profile up to date" in out2.getvalue()
    assert "local-factory skill up to date" in out2.getvalue()
    assert not (home / ".hermes" / "config.yaml").exists()


def _v1_packaged(tmp: Path) -> Path:
    """A packaged skill tree frozen at v1, for promote-loop tests."""
    import shutil
    src = tmp / "packaged-v1"
    shutil.copytree(REPO_SKILL, src)
    for later in list((src / "versions").iterdir()):
        if later.is_dir() and later.name.startswith("v") and lfs.version_num(later.name) > 1:
            shutil.rmtree(later)
    v1 = src / "versions" / "v1"
    shutil.copy2(v1 / "SKILL.md", src / "SKILL.md")
    if (src / "references").exists():
        shutil.rmtree(src / "references")
    shutil.copytree(v1 / "references", src / "references")
    if (v1 / "scripts").is_dir():
        if (src / "scripts").exists():
            shutil.rmtree(src / "scripts")
        shutil.copytree(v1 / "scripts", src / "scripts")
    (src / "CURRENT").write_text("v1\n")
    return src


def _tree_and_state(tmp_path):
    home = tmp_path / "home"
    out = io.StringIO()
    src = _v1_packaged(tmp_path)
    assert lfs.install(home=str(home), src=src, out=out) == 0
    root = home / ".hermes" / "skills" / "local-factory"
    state = tmp_path / "state"
    jobs = tmp_path / "jobs"
    flags = _flags(tmp_path / "flags.yaml", "on")
    return home, root, state, jobs, flags


def _learned(note: str = "Prefer a failing test before the fix.") -> str:
    return (
        f"{LEARNED}\n\n"
        f"{note} Drafted from finished-card lessons. Core rules are unchanged.\n"
    )


def test_promote_after_lint_review_and_metrics_gate(tmp_path):
    home, root, state, jobs, flags = _tree_and_state(tmp_path)
    # baseline: 3 cards, all first-round APPROVE
    for i in range(3):
        _status(jobs, f"base-{i}", 1, "APPROVE", model="inkling")
    current = lfs.skill_text(root)
    cand = lfs.draft_candidate(current, _learned())
    started = lfs.start_canary(
        root, cand, "lesson", review_fn=lambda t: "VERDICT: APPROVE",
        jobs_dir=jobs, state=state, k=3, flags_path=str(flags), home=str(home),
    )
    assert started["status"] == "canary"
    assert lfs.read_current_name(root) == "v1"  # not promoted yet
    assert "Prefer a failing test" in (root / "SKILL.md").read_text()
    # canary cards: also all first-round APPROVE (no worse)
    for i in range(3):
        _status(jobs, f"canary-{i}", 1, "APPROVE", model="inkling")
        result = lfs.record_finished_card(
            f"canary-{i}", jobs, state=state, root=root,
            flags_path=str(flags), home=str(home), k=3,
        )
    assert result["status"] == "promoted"
    assert result["to"] == "v2"
    assert lfs.read_current_name(root) == "v2"
    assert "v2" in (root / "CHANGELOG.md").read_text()
    events = [r["event"] for r in lfs.read_log(state)]
    assert "canary_start" in events and "promote" in events
    # previous version is kept, and bundled references are snapshotted
    assert (root / "versions" / "v1" / "SKILL.md").is_file()
    assert (root / "versions" / "v2" / "SKILL.md").is_file()
    assert (root / "versions" / "v2" / "references" / "workflow.md").is_file()
    assert (root / "references" / "workflow.md").is_file()
    assert (root / "scripts" / "rollback").is_file()


def test_reject_on_core_change_failed_review_and_worse_metrics(tmp_path):
    home, root, state, jobs, flags = _tree_and_state(tmp_path)
    current = lfs.skill_text(root)
    # lint: core changed
    bad = current.replace("Never kill port 8000 mid-round.", "Feel free to restart port 8000.")
    errors = lfs.lint_candidate(current, bad)
    assert "protected Core rules section changed" in errors
    rejected = lfs.start_canary(
        root, bad, "nope", review_fn=lambda t: "VERDICT: APPROVE",
        jobs_dir=jobs, state=state, flags_path=str(flags), home=str(home),
    )
    assert rejected == {"status": "rejected", "reason": "lint", "errors": errors} or rejected["status"] == "rejected"
    assert rejected["reason"] == "lint"
    # review reject
    cand = lfs.draft_candidate(current, _learned())
    rejected_r = lfs.start_canary(
        root, cand, "nope", review_fn=lambda t: "VERDICT: CHANGES REQUESTED",
        jobs_dir=jobs, state=state, flags_path=str(flags), home=str(home),
    )
    assert rejected_r["status"] == "rejected" and rejected_r["reason"] == "review"
    assert lfs.read_current_name(root) == "v1"
    # metrics reject: baseline all first-round approve; canary needs 2 rounds
    for i in range(3):
        _status(jobs, f"base-{i}", 1, "APPROVE")
    started = lfs.start_canary(
        root, cand, "lesson", review_fn=lambda t: "VERDICT: APPROVE",
        jobs_dir=jobs, state=state, k=3, flags_path=str(flags), home=str(home),
    )
    assert started["status"] == "canary"
    for i in range(3):
        _status(jobs, f"worse-{i}", 1, "CHANGES REQUESTED")
        _status(jobs, f"worse-{i}", 2, "APPROVE")
        result = lfs.record_finished_card(
            f"worse-{i}", jobs, state=state, root=root,
            flags_path=str(flags), home=str(home), k=3,
        )
    assert result["status"] == "rejected" and result["reason"] == "metrics"
    assert lfs.read_current_name(root) == "v1"
    # loaded skill restored to v1
    assert lfs.core_hash((root / "SKILL.md").read_text()) == lfs.core_hash(current)
    assert "No learned additions yet" in (root / "SKILL.md").read_text()


def test_rollback_command_and_automatic_regression_and_keeps_previous(tmp_path):
    home, root, state, jobs, flags = _tree_and_state(tmp_path)
    for i in range(3):
        _status(jobs, f"base-{i}", 1, "APPROVE")
    cand = lfs.draft_candidate(lfs.skill_text(root), _learned())
    lfs.start_canary(
        root, cand, "lesson", review_fn=lambda t: "VERDICT: APPROVE",
        jobs_dir=jobs, state=state, k=3, flags_path=str(flags), home=str(home),
    )
    for i in range(3):
        _status(jobs, f"ok-{i}", 1, "APPROVE")
        lfs.record_finished_card(
            f"ok-{i}", jobs, state=state, root=root,
            flags_path=str(flags), home=str(home), k=3,
        )
    assert lfs.read_current_name(root) == "v2"
    # post-promote watch: worse than baseline -> automatic rollback
    for i in range(3):
        _status(jobs, f"reg-{i}", 1, "CHANGES REQUESTED")
        _status(jobs, f"reg-{i}", 2, "APPROVE")
        result = lfs.record_finished_card(
            f"reg-{i}", jobs, state=state, root=root,
            flags_path=str(flags), home=str(home), k=3,
        )
    assert result["status"] == "rolled_back"
    assert result["automatic"] is True
    assert result["to"] == "v1"
    assert lfs.read_current_name(root) == "v1"
    # previous (v2) is kept
    assert (root / "versions" / "v2" / "SKILL.md").is_file()
    events = [r["event"] for r in lfs.read_log(state)]
    assert "rollback" in events
    # promote again, then operator rollback
    cand2 = lfs.draft_candidate(lfs.skill_text(root), _learned("Write the failing test first."))
    lfs.start_canary(
        root, cand2, "lesson2", review_fn=lambda t: "VERDICT: APPROVE",
        jobs_dir=jobs, state=state, k=3, flags_path=str(flags), home=str(home),
    )
    for i in range(3):
        _status(jobs, f"ok2-{i}", 1, "APPROVE")
        lfs.record_finished_card(
            f"ok2-{i}", jobs, state=state, root=root,
            flags_path=str(flags), home=str(home), k=3,
        )
    assert lfs.read_current_name(root) == "v3" or lfs.read_current_name(root) == "v2"
    live = lfs.read_current_name(root)
    manual = lfs.rollback(root, "v1", state=state, home=str(home), reason="operator rollback")
    assert manual["status"] == "rolled_back"
    assert manual["to"] == "v1"
    assert manual["automatic"] is False
    assert lfs.read_current_name(root) == "v1"
    # the version we left is still on disk
    assert (root / "versions" / live / "SKILL.md").is_file()


def test_flag_off_is_noop_for_promote_but_rollback_still_works(tmp_path):
    home, root, state, jobs, flags = _tree_and_state(tmp_path)
    off = _flags(tmp_path / "off.yaml", "off")
    cand = lfs.draft_candidate(lfs.skill_text(root), _learned())
    assert lfs.start_canary(
        root, cand, "x", review_fn=lambda t: "VERDICT: APPROVE",
        jobs_dir=jobs, state=state, flags_path=str(off), home=str(home),
    ) == {"status": "disabled"}
    assert lfs.read_current_name(root) == "v1"
    # install a v2 by hand and roll back with the flag off
    lfs._write_version(root, "v2", cand)
    lfs._point_current(root, "v2", home / ".hermes" / "backups", "test")
    lfs._refresh_loaded_skill(root, "v2")
    result = lfs.rollback(root, "v1", state=state, home=str(home), flags_path=str(off))
    assert result["status"] == "rolled_back" and result["to"] == "v1"


def test_missing_flag_key_defaults_to_on(tmp_path):
    p = tmp_path / "flags.yaml"
    p.write_text("kill_switch: off\n")
    assert lfs.promote_mode(str(p)) == "on"
    p.write_text("kill_switch: off\nlocal_factory_skill_promote: off\n")
    assert lfs.promote_mode(str(p)) == "off"


def test_after_card_finished_is_safe_when_skill_is_not_installed(tmp_path):
    # no skill tree under home; must not raise or write to a real hermes dir
    home = tmp_path / "empty-home"
    home.mkdir()
    result = lfs.after_card_finished(
        "card-x", jobs_dir=tmp_path / "jobs", state=tmp_path / "state",
        home=str(home), flags_path=str(_flags(tmp_path / "f.yaml")),
    )
    assert result is None
    assert not (home / ".hermes" / "skills").exists()


def test_prune_never_deletes_previous_even_if_keep_is_one(tmp_path):
    home, root, state, jobs, flags = _tree_and_state(tmp_path)
    text = lfs.skill_text(root)
    for n in range(2, 6):
        lfs._write_version(root, f"v{n}", lfs.replace_learned(text, _learned(f"n={n}")))
    lfs._point_current(root, "v5", home / ".hermes" / "backups", "t")
    removed = lfs._prune_versions(root, current="v5", previous="v4", keep=1)
    assert "v5" not in removed and "v4" not in removed
    assert (root / "versions" / "v5").is_dir()
    assert (root / "versions" / "v4").is_dir()


def test_metrics_use_model_fields_when_present_and_skip_when_absent(tmp_path):
    jobs = tmp_path / "jobs"
    for i in range(3):
        _status(jobs, f"a-{i}", 1, "APPROVE")  # no model field
    rows = lfs.load_round_records(jobs)
    assert all(r["coder_model"] == "" for r in rows)
    m = lfs.metrics_for_cards(rows, [f"a-{i}" for i in range(3)])
    assert m["n"] == 3 and m["first_round_approve_rate"] == 1.0
    for i in range(3):
        _status(jobs, f"b-{i}", 1, "APPROVE", model="inkling")
    _status(jobs, "other", 1, "CHANGES REQUESTED", model="qwen")
    rows = lfs.load_round_records(jobs)
    m2 = lfs.metrics_for_cards(rows, [f"b-{i}" for i in range(3)] + ["other"])
    # majority model is inkling (or a- records have no model and b is inkling);
    # "other" (qwen) is dropped from the cohort when models are named
    assert "other" not in m2["cards"]
    assert m2["n"] == 3


def test_next_version_after_rollback_does_not_overwrite_kept_version(tmp_path):
    home, root, state, jobs, flags = _tree_and_state(tmp_path)
    for i in range(3):
        _status(jobs, f"base-{i}", 1, "APPROVE")
    cand = lfs.draft_candidate(lfs.skill_text(root), _learned("first learned"))
    lfs.start_canary(root, cand, "l1", review_fn=lambda t: "VERDICT: APPROVE",
                     jobs_dir=jobs, state=state, k=3, flags_path=str(flags), home=str(home))
    for i in range(3):
        _status(jobs, f"ok-{i}", 1, "APPROVE")
        lfs.record_finished_card(f"ok-{i}", jobs, state=state, root=root,
                                 flags_path=str(flags), home=str(home), k=3)
    assert lfs.read_current_name(root) == "v2"
    v2_text = (root / "versions" / "v2" / "SKILL.md").read_text()
    lfs.rollback(root, "v1", state=state, home=str(home), reason="keep v2")
    assert lfs.read_current_name(root) == "v1"
    assert lfs.next_version_name(root) == "v3"
    cand2 = lfs.draft_candidate(lfs.skill_text(root), _learned("second learned"))
    started = lfs.start_canary(root, cand2, "l2", review_fn=lambda t: "VERDICT: APPROVE",
                               jobs_dir=jobs, state=state, k=3, flags_path=str(flags), home=str(home))
    assert started["candidate"] == "v3"
    assert (root / "versions" / "v2" / "SKILL.md").read_text() == v2_text


def test_promote_and_rollback_update_the_profile_copy(tmp_path):
    home, root, state, jobs, flags = _tree_and_state(tmp_path)
    profile = home / ".hermes" / "profiles" / "factory-builder" / "skills" / "local-factory"
    for i in range(3):
        _status(jobs, f"base-{i}", 1, "APPROVE")
    cand = lfs.draft_candidate(lfs.skill_text(root), _learned())
    lfs.start_canary(root, cand, "l", review_fn=lambda t: "VERDICT: APPROVE",
                     jobs_dir=jobs, state=state, k=3, flags_path=str(flags), home=str(home))
    assert "Prefer a failing test" in (profile / "SKILL.md").read_text()
    assert (profile / "CURRENT").read_text().strip() == "v1"
    for i in range(3):
        _status(jobs, f"ok-{i}", 1, "APPROVE")
        lfs.record_finished_card(f"ok-{i}", jobs, state=state, root=root,
                                 flags_path=str(flags), home=str(home), k=3)
    assert (profile / "CURRENT").read_text().strip() == "v2"
    lfs.rollback(root, "v1", state=state, home=str(home))
    assert (profile / "CURRENT").read_text().strip() == "v1"
    assert "No learned additions yet" in (profile / "SKILL.md").read_text()


def test_unfinished_first_round_is_not_counted_in_the_metrics_gate(tmp_path):
    home, root, state, jobs, flags = _tree_and_state(tmp_path)
    for i in range(3):
        _status(jobs, f"base-{i}", 1, "APPROVE")
    cand = lfs.draft_candidate(lfs.skill_text(root), _learned())
    lfs.start_canary(root, cand, "l", review_fn=lambda t: "VERDICT: APPROVE",
                     jobs_dir=jobs, state=state, k=3, flags_path=str(flags), home=str(home))
    for i in range(3):
        _status(jobs, f"mid-{i}", 1, "CHANGES REQUESTED")
        result = lfs.record_finished_card(f"mid-{i}", jobs, state=state, root=root,
                                          flags_path=str(flags), home=str(home), k=3)
        assert result.get("waiting") is True
        assert result.get("reason") == "card not finished"
        assert result.get("cards") == []
    assert lfs.read_current_name(root) == "v1"
    for i in range(3):
        _status(jobs, f"mid-{i}", 2, "APPROVE")
        result = lfs.record_finished_card(f"mid-{i}", jobs, state=state, root=root,
                                          flags_path=str(flags), home=str(home), k=3)
    assert result["status"] == "rejected" and result["reason"] == "metrics"


def test_install_during_canary_does_not_revert_the_trial_skill(tmp_path):
    home, root, state, jobs, flags = _tree_and_state(tmp_path)
    for i in range(3):
        _status(jobs, f"base-{i}", 1, "APPROVE")
    cand = lfs.draft_candidate(lfs.skill_text(root), _learned())
    lfs.start_canary(root, cand, "l", review_fn=lambda t: "VERDICT: APPROVE",
                     jobs_dir=jobs, state=state, k=3, flags_path=str(flags), home=str(home))
    trial = (root / "SKILL.md").read_text()
    assert "Prefer a failing test" in trial
    buf = io.StringIO()
    assert lfs.install(home=str(home), src=REPO_SKILL, out=buf) == 0
    assert (root / "SKILL.md").read_text() == trial
    assert lfs.read_current_name(root) == "v1"


def test_after_card_finished_drafts_from_lessons_when_review_passes(tmp_path):
    home, root, state, jobs, flags = _tree_and_state(tmp_path)
    state.mkdir(parents=True, exist_ok=True)
    (tmp_path / "lessons.json").write_text(
        json.dumps({"lessons": [
            {"id": "t1", "status": "approved", "theme": "tests",
             "text": "Write the failing test before the fix."},
            {"id": "p1", "status": "proposed", "theme": "skip",
             "text": "This proposed lesson must not appear."},
        ]})
    )
    result = lfs.after_card_finished(
        "new-1", jobs_dir=jobs, state=state, home=str(home),
        flags_path=str(flags), root=root,
        review_fn=lambda t: "VERDICT: APPROVE",
    )
    assert result["status"] == "canary"
    assert "Write the failing test before the fix" in (root / "SKILL.md").read_text()
    assert "This proposed lesson must not appear" not in (root / "SKILL.md").read_text()


def test_after_card_finished_is_noop_under_pytest_without_explicit_home(tmp_path):
    result = lfs.after_card_finished("card-z", jobs_dir=tmp_path / "jobs", state=tmp_path / "state")
    assert result is None


def test_metrics_reject_restores_the_profile_copy(tmp_path):
    home, root, state, jobs, flags = _tree_and_state(tmp_path)
    profile = home / ".hermes" / "profiles" / "factory-builder" / "skills" / "local-factory"
    for i in range(3):
        _status(jobs, f"base-{i}", 1, "APPROVE")
    cand = lfs.draft_candidate(lfs.skill_text(root), _learned())
    lfs.start_canary(root, cand, "l", review_fn=lambda t: "VERDICT: APPROVE",
                     jobs_dir=jobs, state=state, k=3, flags_path=str(flags), home=str(home))
    assert "Prefer a failing test" in (profile / "SKILL.md").read_text()
    for i in range(3):
        _status(jobs, f"worse-{i}", 1, "CHANGES REQUESTED")
        _status(jobs, f"worse-{i}", 2, "APPROVE")
        result = lfs.record_finished_card(f"worse-{i}", jobs, state=state, root=root,
                                          flags_path=str(flags), home=str(home), k=3)
    assert result["status"] == "rejected"
    assert "No learned additions yet" in (profile / "SKILL.md").read_text()
    assert "No learned additions yet" in (root / "SKILL.md").read_text()


def test_rejected_candidate_is_not_redrafted(tmp_path):
    home, root, state, jobs, flags = _tree_and_state(tmp_path)
    current = lfs.skill_text(root)
    cand = lfs.draft_candidate(current, _learned("same lesson body"))
    rejected = lfs.start_canary(
        root, cand, "same lesson body", review_fn=lambda t: "VERDICT: CHANGES REQUESTED",
        jobs_dir=jobs, state=state, flags_path=str(flags), home=str(home),
    )
    assert rejected["status"] == "rejected"
    result = lfs.after_card_finished(
        "again", jobs_dir=jobs, state=state, home=str(home),
        flags_path=str(flags), root=root, learned_body=_learned("same lesson body"),
        review_fn=lambda t: "VERDICT: APPROVE",
    )
    assert result["status"] == "idle"
    assert result.get("reason") == "rejected candidate"
    assert lfs.read_current_name(root) == "v1"


def test_lessons_draft_waits_until_the_card_is_finished(tmp_path):
    home, root, state, jobs, flags = _tree_and_state(tmp_path)
    state.mkdir(parents=True, exist_ok=True)
    (tmp_path / "lessons.json").write_text(
        json.dumps({"lessons": [{"id": "t1", "status": "approved",
                                 "theme": "tests", "text": "Write the failing test first."}]})
    )
    _status(jobs, "open-1", 1, "CHANGES REQUESTED")
    result = lfs.after_card_finished(
        "open-1", jobs_dir=jobs, state=state, home=str(home),
        flags_path=str(flags), root=root,
    )
    assert result["status"] == "idle"
    assert result.get("reason") == "card not finished"
    assert "Write the failing test first" not in (root / "SKILL.md").read_text()


def test_process_pending_runs_the_queued_draft(tmp_path, monkeypatch):
    home, root, state, jobs, flags = _tree_and_state(tmp_path)
    for i in range(3):
        _status(jobs, f"base-{i}", 1, "APPROVE")
    monkeypatch.setattr(lfs.subprocess, "Popen", lambda *a, **k: type("P", (), {})())
    queued = lfs.queue_pending_draft(
        "fin-1", _learned(), jobs=jobs, state=state, root=root,
        flags_path=str(flags), home=str(home),
    )
    assert queued["status"] == "queued"
    result = lfs.process_pending(state=state, review_fn=lambda t: "VERDICT: APPROVE")
    assert result["status"] == "canary"
    assert "Prefer a failing test" in (root / "SKILL.md").read_text()


def test_cards_started_before_canary_are_not_counted(tmp_path):
    home, root, state, jobs, flags = _tree_and_state(tmp_path)
    import os, time
    for i in range(3):
        _status(jobs, f"base-{i}", 1, "APPROVE")
    cand = lfs.draft_candidate(lfs.skill_text(root), _learned())
    started = lfs.start_canary(root, cand, "l", review_fn=lambda t: "VERDICT: APPROVE",
                               jobs_dir=jobs, state=state, k=3, flags_path=str(flags), home=str(home))
    assert started["status"] == "canary"
    started_ts = lfs._load_canary(state)["started_ts"]
    _status(jobs, "old-1", 1, "APPROVE")
    os.utime(jobs / "old-1.r1.status", (started_ts - 60, started_ts - 60))
    result = lfs.record_finished_card("old-1", jobs, state=state, root=root,
                                      flags_path=str(flags), home=str(home), k=3)
    assert result.get("reason") == "card started before canary"
    assert result.get("waiting") is True


def test_rollback_defaults_to_highest_existing_version_below_current(tmp_path):
    home, root, state, jobs, flags = _tree_and_state(tmp_path)
    text = lfs.skill_text(root)
    lfs._write_version(root, "v3", lfs.replace_learned(text, _learned("v3")))
    lfs._point_current(root, "v3", home / ".hermes" / "backups", "t")
    lfs._refresh_loaded_skill(root, "v3")
    # v2 was never written; default rollback should land on v1, not missing v2
    result = lfs.rollback(root, state=state, home=str(home))
    assert result["status"] == "rolled_back"
    assert result["to"] == "v1"


def test_rollback_does_not_redraft_the_version_it_left(tmp_path):
    home, root, state, jobs, flags = _tree_and_state(tmp_path)
    for i in range(3):
        _status(jobs, f"base-{i}", 1, "APPROVE")
    body = _learned("lesson that was rolled back")
    cand = lfs.draft_candidate(lfs.skill_text(root), body)
    lfs.start_canary(root, cand, "l", review_fn=lambda t: "VERDICT: APPROVE",
                     jobs_dir=jobs, state=state, k=3, flags_path=str(flags), home=str(home))
    for i in range(3):
        _status(jobs, f"ok-{i}", 1, "APPROVE")
        lfs.record_finished_card(f"ok-{i}", jobs, state=state, root=root,
                                 flags_path=str(flags), home=str(home), k=3)
    assert lfs.read_current_name(root) == "v2"
    lfs.rollback(root, "v1", state=state, home=str(home), reason="operator")
    result = lfs.after_card_finished(
        "again", jobs_dir=jobs, state=state, home=str(home),
        flags_path=str(flags), root=root, learned_body=body,
        review_fn=lambda t: "VERDICT: APPROVE",
    )
    assert result["status"] == "idle"
    assert result.get("reason") == "rejected candidate"
    assert lfs.read_current_name(root) == "v1"


def test_process_pending_does_not_start_a_real_child(tmp_path, monkeypatch):
    home, root, state, jobs, flags = _tree_and_state(tmp_path)
    for i in range(3):
        _status(jobs, f"base-{i}", 1, "APPROVE")
    monkeypatch.setattr(lfs.subprocess, "Popen", lambda *a, **k: (_ for _ in ()).throw(AssertionError("Popen")))
    # after monkeypatch, queue_pending should still write pending; we replace Popen
    # with a no-op that records the call without spawning.
    calls = []
    class _Proc:
        pass
    monkeypatch.setattr(lfs.subprocess, "Popen", lambda *a, **k: calls.append((a, k)) or _Proc())
    queued = lfs.queue_pending_draft(
        "fin-1", _learned(), jobs=jobs, state=state, root=root,
        flags_path=str(flags), home=str(home),
    )
    assert queued["status"] == "queued"
    assert calls, "should have attempted a detached start"
    result = lfs.process_pending(state=state, review_fn=lambda t: "VERDICT: APPROVE")
    assert result["status"] == "canary"


def test_status_and_rollback_scripts_use_factory_python_outside_repo(tmp_path, monkeypatch):
    """scripts/status and scripts/rollback work from a foreign cwd without system python3."""
    import os
    import stat
    import subprocess

    scripts = REPO_SKILL / "scripts"
    fake_root = tmp_path / "empty-cwd"
    fake_root.mkdir()
    # A decoy system python3 that must not be invoked.
    decoy_dir = tmp_path / "decoy-bin"
    decoy_dir.mkdir()
    decoy = decoy_dir / "python3"
    decoy.write_text("#!/bin/sh\necho DECOY_CALLED >&2\nexit 99\n")
    decoy.chmod(decoy.stat().st_mode | stat.S_IEXEC)
    env = dict(os.environ)
    env["PATH"] = str(decoy_dir) + ":" + env.get("PATH", "")
    env["FACTORY_PYTHON"] = sys.executable
    env["FACTORY_ROOT"] = str(REPO_ROOT)
    env.pop("PYTHONPATH", None)
    for name in ("status", "rollback"):
        r = subprocess.run(
            ["bash", str(scripts / name), "--help"],
            cwd=str(fake_root),
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        # --help may be unknown to the module (usage error) but the decoy must
        # not run, and the factory module must be importable.
        assert "DECOY_CALLED" not in r.stderr, r.stderr
        assert r.returncode != 99
        # status with no args should succeed; rollback --help or missing target
        # still has to import the module rather than fail with ModuleNotFoundError.
        assert "ModuleNotFoundError" not in r.stderr, r.stderr
        assert "No module named 'factory'" not in r.stderr, r.stderr


def test_status_script_fails_closed_without_factory_python(tmp_path, monkeypatch):
    import os
    import subprocess

    env = dict(os.environ)
    env["FACTORY_PYTHON"] = str(tmp_path / "no-such-python")
    env["FACTORY_ROOT"] = str(REPO_ROOT)
    r = subprocess.run(
        ["bash", str(REPO_SKILL / "scripts" / "status")],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert r.returncode != 0
    assert "FACTORY_PYTHON" in r.stderr or "not executable" in r.stderr
