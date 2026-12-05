"""Tests for the fail-closed leak check (recalled KB text, class-P content)."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from factory import leak_check
from factory.leak_check import (
    check_branch_commits,
    check_commit_messages,
    check_export_tree,
    check_pr_text,
    check_text,
    load_context,
)

CARD = "factory-147-leak-check-fixture"
RECALLED = "Recalled lesson text: always verify before commit."
MULTI = ("Run the focused tests before the full suite every time.\n"
         "Never push a branch that has not been rebased onto main first.\n"
         "Short line.")


def test_recalled_text_in_pr_body_fails():
    body = f"Summary\n\n{RECALLED}\n\n<!-- factory-card: {CARD} -->\n"
    problems = check_pr_text("Add leak check", body, [RECALLED])
    assert any("recalled KB text" in p for p in problems)


def test_recalled_text_in_commit_message_fails():
    assert check_commit_messages([f"fix: {RECALLED}"], [RECALLED])


def test_recalled_text_in_export_tree_fails(tmp_path):
    (tmp_path / "file.txt").write_text(f"contents {RECALLED}\n")
    assert any("recalled KB text" in p for p in check_export_tree(tmp_path, [RECALLED]))


def test_body_with_only_hidden_card_comment_and_ids_passes():
    body = f"Summary of the change.\n\n<!-- factory-card: {CARD} -->\n"
    assert check_pr_text("Add leak check", body, [RECALLED]) == []


def test_hidden_card_comment_is_not_a_hit():
    body = f"Summary\n\n<!-- factory-card: {CARD} -->\n"
    assert check_pr_text("Add leak check", body, [CARD]) == []


def test_recall_artifact_ids_are_not_hits(tmp_path):
    artifact = {"mode": "on", "recalled": [{"id": "fact-20261201-a", "type": "fact", "name": "fact-a.md"}]}
    text = json.dumps(artifact)
    (tmp_path / f"{CARD}.r1.kb-recall.json").write_text(text)
    assert check_text(text, [RECALLED]) == []
    assert check_export_tree(tmp_path, [RECALLED]) == []


def test_partial_leak_of_one_line_is_caught():
    msg = "docs: note\n\nNever   push a branch that has not been\nrebased onto main first."
    assert check_text(msg, [MULTI])
    assert check_commit_messages([
        "docs: Never push a branch that has not been   rebased onto main first."], [MULTI])


def test_partial_leak_of_one_sentence_is_caught():
    entry = "Policy one. Always run the focused tests before the full suite. Done."
    assert check_text("We always run the focused tests before the full suite.", [entry])


def test_short_fragment_alone_is_not_a_hit():
    assert check_text("Short line.", [MULTI]) == []


def test_stall_id_and_first_name_are_not_rejected():
    """The OSS forbid-list is not applied to PR text or commit messages."""
    body = f"The owner approved this after stall t-ref; the maintainer signed off.\n\n<!-- factory-card: {CARD} -->\n"
    assert check_pr_text("Recover from the t-ref stall", body, [RECALLED]) == []
    assert check_commit_messages(["Fix t-ref stall, approved by the maintainer"], [RECALLED]) == []


def test_class_p_content_in_body_fails():
    assert check_pr_text("Add leak check", "Contact: someone@private-mail.net\n", [])


def test_co_author_trailer_is_not_a_hit():
    msg = "Add leak check\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n"
    assert check_commit_messages([msg], [RECALLED]) == []


def test_private_terms_from_kb_root_apply_to_commit_messages(tmp_path):
    from factory.memory.dreaming.job import PRIVATE_TERMS_FILE
    (tmp_path / PRIVATE_TERMS_FILE).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / PRIVATE_TERMS_FILE).write_text("Zanzibarco\n")
    assert check_commit_messages(["mention zanzibarco here"], [], kb_root=tmp_path)


def test_private_terms_load_error_fails_closed(monkeypatch, tmp_path):
    def boom(_root):
        raise ValueError("bad terms file")
    monkeypatch.setattr(leak_check, "_load_private_terms", boom)
    assert any("could not load private terms" in p for p in check_text("hello", [], kb_root=tmp_path))


def test_export_tree_runs_forbid_list_scan(tmp_path, monkeypatch):
    import factory.export_pipeline as ep
    monkeypatch.setattr(ep, "_scan_tree", lambda root: [{"file": "a.txt", "line": 1, "kind": "k", "match": "m"}])
    (tmp_path / "a.txt").write_text("clean\n")
    assert check_export_tree(tmp_path, []) == ["a.txt: forbid-list hit (k)"]


# --- loading the round's recalled text ---------------------------------------------------------
def test_load_context_off_and_shadow_read_nothing(monkeypatch):
    def no_recall(*a, **k):
        raise AssertionError("recall must not run")
    monkeypatch.setattr(leak_check, "recall_kb", no_recall)
    for mode in ("off", "shadow"):
        monkeypatch.setattr(leak_check, "factory_kb_recall_mode", lambda *a, m=mode: m)
        ctx = load_context(CARD)
        assert ctx.recalled_texts == [] and ctx.problems == []


def test_load_context_on_uses_temp_jobs_dir(monkeypatch, tmp_path):
    seen = {}

    def fake_recall(card, round_num, jobs_dir, **kw):
        seen["jobs_dir"] = jobs_dir
        Path(jobs_dir, f"{card}.r{round_num}.kb-recall.json").write_text("{}")
        return {"mode": "on", "timeout": False, "entry_texts": [RECALLED]}
    monkeypatch.setattr(leak_check, "factory_kb_recall_mode", lambda *a: "on")
    monkeypatch.setattr(leak_check, "recall_kb", fake_recall)
    ctx = load_context(CARD, kb_root=str(tmp_path))
    assert ctx.recalled_texts == [RECALLED] and ctx.problems == []
    assert not Path(seen["jobs_dir"]).exists()  # temp dir removed; no real artifact rewritten


@pytest.mark.parametrize("result", [
    {"mode": "on", "timeout": True, "entry_texts": []},
    {"mode": "on", "timeout": False, "error": "OSError", "entry_texts": []},
])
def test_load_context_on_fails_closed_on_timeout_or_error(monkeypatch, result):
    monkeypatch.setattr(leak_check, "factory_kb_recall_mode", lambda *a: "on")
    monkeypatch.setattr(leak_check, "recall_kb", lambda *a, **k: result)
    assert load_context(CARD).problems


# --- commit range --------------------------------------------------------------------------------
def _git(cwd, *args):
    env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t", "HOME": str(cwd), "PATH": "/usr/bin:/bin"}
    subprocess.run(["git", *args], cwd=str(cwd), env=env, check=True, capture_output=True, text=True)


def _repo_with_commit(tmp_path: Path, msg: str) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "a").write_text("a")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "base")
    _git(repo, "checkout", "-qb", "card")
    (repo / "b").write_text("b")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", msg)
    return repo


def test_branch_commits_hit(tmp_path):
    repo = _repo_with_commit(tmp_path, f"feat: {RECALLED}")
    assert check_branch_commits(str(repo), "main..HEAD", [RECALLED])
    assert check_branch_commits(str(repo), "main..HEAD", ["something else entirely here"]) == []


def test_branch_commits_git_failure_fails_closed(tmp_path):
    assert check_branch_commits(str(tmp_path / "missing"), "main..HEAD", [])
