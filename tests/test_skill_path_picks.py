"""Path-picked builder skills (docs/design/skills-hub-and-spoke.md, section 11): paths a card names, and on fix rounds
the paths the previous round touched, pick spokes deterministically on top of the Hermes/rules choice.
Uses the fixture skills tree; no model server, no jobs directory, no ~/.hermes."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from factory.runner import skill_packs as sp

REPO = Path(__file__).resolve().parents[1]
FIX = REPO / "tests" / "fixtures" / "factory-skills"
NOHOME = Path("/nonexistent-home")
ENV = {"HOME": str(NOHOME), "FACTORY_SKILLS_DIR": str(FIX), "FACTORY_SKILL_FULL_SET": "off"}  # path picks apply in chooser mode

# Representative card text (the wording of the card that asked for this feature).
CARD = (
    "# skill selection\nRepo: local-llm-software-factory (and jaingxyz/factory-skills for the hub rule).\n\n"
    "## Scope\n"
    "1. Builder skill selection also uses the files a card touches or names: map paths to skills deterministically "
    "(e.g. `ops/**`, `*.sh`, cron/merge scripts -> factory-ops; `rust/**`, `*.rs`, Cargo files -> factory-rust; "
    "`*.py` -> factory-python).\n"
    "3. Tests: selection picks factory-ops and factory-rust for a card whose spec/diff touches "
    "`ops/hermes/factory-merge-pr.sh` and `rust/...`; ceiling drop recorded.\n"
)
NO_PATHS = "## Goal\nUpdate docs/design/factory-design-consolidated.md section 5 wording; see cron/merge notes.\n"
UI_TASK = "## Goal\nBuild the settings page: a responsive dashboard UI with CSS in static/app.css and templates/index.html.\n"


def _build(task, call=None, round_num=1, env=None, prior=None, diff_paths=(), path_note=""):
    return sp.choose_builder(card="c1", round_num=round_num, task=task, files=sp.files_from_text(sp.signal_text(task)),
                             engine="hermes", repo=REPO, home=NOHOME, env=env or dict(ENV), call_model=call,
                             model_info=lambda: ("m", 65536), prior=prior, diff_paths=diff_paths, path_note=path_note)


def _names(rec):
    return [u["name"] for u in rec["skills"]]


def _reason(rec, name):
    return next(u["reason"] for u in rec["skills"] if u["name"] == name)


def _hermes(*names):
    return lambda p: json.dumps({"spokes": [{"name": n, "reason": "hermes pick"} for n in names]})


# --- extraction ------------------------------------------------------------------------------------------------------

def test_extracts_real_paths_from_this_cards_text_and_rejects_globs_and_prose():
    got = sp.extract_paths(sp.signal_text(CARD), REPO)
    assert got == ["ops/hermes/factory-merge-pr.sh", "rust/"]
    for bad in ("ops/**", "*.sh", "rust/**", "*.rs", "*.py", "cron/merge", "jaingxyz/factory-skills", "ops/"):
        assert bad not in got


@pytest.mark.parametrize("text,want", [
    ("see ./ops/install.sh, then", ["ops/install.sh"]),
    ("(`controller/`)", ["controller/"]),
    ("`rust/...`.", ["rust/"]),
    ("README.md", ["README.md"]),                                  # an existing top-level file
    ("skills.json factory-merge-pr.sh", []),                       # bare names that are not top-level files
    ("Ops/install.sh OPS/x.sh", []),                               # case-sensitive
    ("~/.hermes/x.sh $HOME/a.sh cron/merge jaingxyz/factory-skills", []),
    ("`ops/**` `*.py` `rust/**` ops/*.sh", []),                    # glob tokens are not input
])
def test_extract_paths_cases(text, want):
    assert sp.extract_paths(text, REPO) == want


@pytest.mark.parametrize("path,want", [
    ("ops/hermes/factory-merge-pr.sh", ("ops/**", "factory-ops")),   # first match wins: ops/** before *.sh
    ("scripts/x.sh", ("*.sh", "factory-ops")),
    ("controller/Cargo.toml", ("controller/**", "factory-rust")),
    ("controller/", ("controller/**", "factory-rust")),
    ("rust/", ("rust/**", "factory-rust")),
    ("x/src/lib.rs", ("*.rs", "factory-rust")),
    ("x/Cargo.lock", ("Cargo.lock", "factory-rust")),
    ("factory/runner/skill_packs.py", ("*.py", "factory-python")),
    ("ops/x.py", ("ops/**", "factory-ops")),
    ("docs/", None), ("tests/", None), ("config/factory-skills.lock", None),
])
def test_path_table_first_match(path, want):
    assert sp.path_glob(path) == want


def test_tie_break_uses_first_path_in_text_order():
    picks = sp.path_picks(sp.extract_paths("edit `scripts/a.sh` and ops/b.py and ops/c.sh", REPO))
    assert picks == [("factory-ops", "*.sh", "scripts/a.sh")]


# --- selection ---------------------------------------------------------------------------------------------------------

def test_card_touching_merge_script_and_rust_gets_ops_and_rust_with_path_reasons():
    rec = _build(CARD, call=_hermes("factory-debugging"))
    names = _names(rec)
    assert names[0] == "factory-hub" and _reason(rec, "factory-hub") == "always on"        # always-on hub
    assert _reason(rec, "factory-debugging") == "hermes pick"                              # token/Hermes pick, kept
    assert _reason(rec, "factory-ops") == "touched path ops/**"
    assert _reason(rec, "factory-rust") == "touched path rust/**"
    assert names == ["factory-hub", "factory-debugging", "factory-ops", "factory-rust"]    # today's order, then table order
    assert rec["dropped"] == []


def test_a_spoke_already_chosen_keeps_its_place_and_reason():
    rec = _build(CARD, call=_hermes("factory-rust"))
    assert _names(rec) == ["factory-hub", "factory-rust", "factory-ops"]
    assert _reason(rec, "factory-rust") == "hermes pick" and _reason(rec, "factory-ops") == "touched path ops/**"


def test_rules_chooser_also_gets_path_picks():
    rec = _build(CARD, env={**ENV, "FACTORY_SKILL_PACKS_CHOOSER": "rules"})
    assert {"factory-ops", "factory-rust"} <= set(_names(rec)) and _names(rec)[0] == "factory-hub"
    # a spoke the rules already chose keeps the rules reason; otherwise the path reason is recorded
    assert _reason(rec, "factory-ops") in ("touched path ops/**",) or _reason(rec, "factory-ops").startswith("rules:")
    assert _reason(rec, "factory-rust") in ("touched path rust/**",) or _reason(rec, "factory-rust").startswith("rules:")

def test_only_the_spec_sections_are_scanned_not_appended_lessons():
    task = NO_PATHS + "\n## Lessons from past cards\n- check ops/hermes/factory-job.sh and controller/src/main.rs\n"
    rec = _build(task, call=_hermes())
    assert _names(rec) == ["factory-hub"]


@pytest.mark.parametrize("task,call", [(NO_PATHS, _hermes()), (UI_TASK, _hermes("factory-ui-web")),
                                       (UI_TASK, None), (NO_PATHS, None)])
def test_no_path_matches_gives_exactly_todays_record(task, call, monkeypatch):
    env = {**ENV, "FACTORY_SKILL_PACKS_CHOOSER": "hermes" if call else "rules"}
    with_paths = _build(task, call=call, env=env)
    monkeypatch.setattr(sp, "path_picks", lambda paths: [])
    today = _build(task, call=call, env=env)
    assert with_paths == today


# --- fix rounds + ceiling ------------------------------------------------------------------------------------------------

def test_fix_round_diff_paths_pick_spokes_and_a_ceiling_drop_names_the_path(monkeypatch):
    first = _build(NO_PATHS, call=_hermes("factory-python"))
    assert _names(first) == ["factory-hub", "factory-python"]
    monkeypatch.setattr(sp, "tokens", lambda text: 100)                 # stubbed token cost per skill
    monkeypatch.setattr(sp, "_ceiling", lambda *a, **k: 400)            # room for exactly four skills
    rec = _build(NO_PATHS, round_num=2, prior=first, call=lambda p: pytest.fail("no model call on a fix round"),
                 diff_paths=["docs/x.md", "ops/hermes/factory-merge-pr.sh", "controller/src/main.rs"],
                 path_note="git diff --name-status b...h (branch head)")
    assert _names(rec) == ["factory-hub", "factory-python", "factory-debugging", "factory-ops"]   # debugging stays
    assert rec["dropped"] == [{"name": "factory-rust", "tokens": 100, "why": "over budget",
                               "glob": "controller/**", "path": "controller/src/main.rs"}]
    assert rec["path_source"] == "git diff --name-status b...h (branch head)"


def test_drop_of_a_token_pick_keeps_todays_format(monkeypatch):
    monkeypatch.setattr(sp, "tokens", lambda text: 100)
    monkeypatch.setattr(sp, "_ceiling", lambda *a, **k: 200)
    rec = _build(UI_TASK, env={**ENV, "FACTORY_SKILL_PACKS_CHOOSER": "rules"})
    assert all(set(d) == {"name", "tokens", "why"} for d in rec["dropped"])


def _git(cwd, *args):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false",
                           *args], cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture()
def repo(tmp_path):
    r = tmp_path / "wt"
    r.mkdir()
    _git(r, "init", "-q", "-b", "main")
    (r / "old_name.py").write_text("x = 1\n" * 20)
    _git(r, "add", "-A")
    _git(r, "commit", "-qm", "base")
    base = _git(r, "rev-parse", "HEAD")
    _git(r, "mv", "old_name.py", "new_name.py")
    (r / "ops").mkdir()
    (r / "ops" / "run.sh").write_text("#!/usr/bin/env bash\n")
    _git(r, "add", "-A")
    _git(r, "commit", "-qm", "round 1")
    return r, base, _git(r, "rev-parse", "HEAD")


def test_fix_round_paths_from_git_diff_include_both_rename_sides(repo):
    r, base, head = repo
    paths, note = sp.fix_round_paths(str(r), base, None)
    assert set(paths) == {"old_name.py", "new_name.py", "ops/run.sh"}
    assert note == f"git diff --name-status {base}...{head} (branch head)"
    paths, note = sp.fix_round_paths(str(r), base, {"head_sha": head})
    assert "ops/run.sh" in paths and note.endswith("(prior-round record)")


@pytest.mark.parametrize("case", ["no-artifact", "unresolvable-recorded", "no-commits"])
def test_fix_round_paths_fall_back_to_spec_only(case, tmp_path, repo):
    r, base, _ = repo
    if case == "no-artifact":
        paths, note = sp.fix_round_paths(None, None, None)
        assert note.startswith("spec only: no prior-round artifact")
    elif case == "unresolvable-recorded":
        paths, note = sp.fix_round_paths(str(r), base, {"head_sha": "0" * 40})
        assert note == "spec only: prior-round head SHA cannot be resolved (prior-round record)"
    else:
        empty = tmp_path / "empty"
        empty.mkdir()
        _git(empty, "init", "-q")
        paths, note = sp.fix_round_paths(str(empty), base, None)
        assert note == "spec only: prior-round head SHA cannot be resolved (branch head)"
    assert paths == []


def test_cli_fix_round_uses_previous_round_diff(tmp_path, repo):
    r, base, _ = repo
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    (jobs / "c1.r1.skills.json").write_text(json.dumps({"card": "c1", "round": 1, "builder": {
        "source": "rules", "round": 1, "skills": [{"name": "factory-hub", "reason": "always on", "tokens": 1}]}}))
    task = tmp_path / "c1.md"
    task.write_text(NO_PATHS)
    env = {**os.environ, "HOME": str(tmp_path / "h"), "PYTHONPATH": str(REPO), "FACTORY_SKILLS_DIR": str(FIX),
           "FACTORY_SKILL_PACKS_CHOOSER": "rules", "FACTORY_SKILL_FULL_SET": "off"}
    out = subprocess.run([sys.executable, "-m", "factory.runner.skill_packs", "builder", "--card", "c1", "--round", "2",
                          "--task-file", str(task), "--jobs-dir", str(jobs), "--repo", str(REPO),
                          "--worktree", str(r), "--base", base], capture_output=True, text=True, env=env, cwd=str(REPO))
    assert out.returncode == 0, out.stderr
    rec = json.loads((jobs / "c1.r2.skills.json").read_text())["builder"]
    assert _names(rec) == ["factory-hub", "factory-debugging", "factory-ops", "factory-python"]
    assert _reason(rec, "factory-ops") == "touched path ops/**" and _reason(rec, "factory-python") == "touched path *.py"
    assert rec["path_source"].endswith("(branch head)")


def test_factory_job_passes_worktree_and_base_to_the_builder_chooser():
    job = (REPO / "ops" / "hermes" / "factory-job.sh").read_text()
    line = next(ln for ln in job.splitlines() if "factory.runner.skill_packs builder" in ln)
    assert '--worktree "$WT" --base "$base"' in line
    assert job.index("base=${BASE:-") < job.index("factory.runner.skill_packs builder")
