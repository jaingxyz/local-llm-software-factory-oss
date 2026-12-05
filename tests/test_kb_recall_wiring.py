"""KB recall wiring into local coding prompts (factory_kb_recall off|shadow|on)."""
from __future__ import annotations

import re
from pathlib import Path

import pytest

import factory.memory.kb_recall as kb_recall
from factory.runner import kb_recall_prompt as krp

REPO = Path(__file__).resolve().parent.parent
BASE_PROMPT = "CARD TEXT\n\nYou are working in the git worktree /tmp/wt.\n"


def _flags(tmp_path, mode):
    p = tmp_path / "flags.yaml"
    p.write_text(f"factory_kb_recall: {mode}\n")
    return str(p)


@pytest.fixture
def fake_recall(monkeypatch):
    calls = []

    def fake(card, round_num, jobs_dir, flags_path=None, kb_root=None, engine="hermes", now=None):
        calls.append({"card": card, "round": round_num, "engine": engine})
        from factory.flags import factory_kb_recall_mode
        mode = factory_kb_recall_mode(flags_path)
        return {"mode": mode, "text": "Always run the name guard." if mode == "on" else ""}

    monkeypatch.setattr(kb_recall, "recall_kb", fake)
    return calls


def _run(tmp_path, mode, engine="hermes"):
    prompt = tmp_path / "p.prompt"
    prompt.write_text(BASE_PROMPT)
    added = krp.apply(str(prompt), "c1", 2, str(tmp_path), engine, _flags(tmp_path, mode))
    return added, prompt.read_text()


def test_on_adds_delimited_section_for_hermes_and_strands(tmp_path, fake_recall):
    for eng in ("hermes", "strands"):
        added, text = _run(tmp_path, "on", eng)
        assert added
        assert text.startswith(BASE_PROMPT.rstrip("\n"))
        assert text.count("## Lessons from KB") == 1
        assert text.rstrip().endswith("Always run the name guard.")


def test_shadow_calls_recall_but_prompt_equals_off(tmp_path, fake_recall):
    _, off_text = _run(tmp_path, "off")
    n_off = len(fake_recall)
    added, shadow_text = _run(tmp_path, "shadow")
    assert not added and shadow_text == off_text == BASE_PROMPT
    assert n_off == 0 and len(fake_recall) == 1  # off never calls recall; shadow does


def test_off_never_calls_recall(tmp_path, fake_recall):
    added, text = _run(tmp_path, "off")
    assert not added and text == BASE_PROMPT and fake_recall == []


@pytest.mark.parametrize("engine", ["claude", "agy", "review", ""])
def test_non_local_engines_never_get_recall(tmp_path, fake_recall, engine):
    added, text = _run(tmp_path, "on", engine)
    assert not added and text == BASE_PROMPT
    assert fake_recall == []  # recall is not even called


def test_recall_exception_leaves_prompt_unchanged(tmp_path, monkeypatch, capsys):
    def boom(*a, **k):
        raise RuntimeError("kb down")

    monkeypatch.setattr(kb_recall, "recall_kb", boom)
    added, text = _run(tmp_path, "on")
    assert not added and text == BASE_PROMPT
    err = capsys.readouterr().err
    assert err.count("KB recall failed") == 1


def test_on_with_empty_recall_leaves_prompt_unchanged(tmp_path, monkeypatch):
    monkeypatch.setattr(kb_recall, "recall_kb", lambda **k: {"mode": "on", "text": ""})
    added, text = _run(tmp_path, "on")
    assert not added and text == BASE_PROMPT


def test_cli_main_appends_in_place(tmp_path, fake_recall, capsys):
    prompt = tmp_path / "p.prompt"
    prompt.write_text(BASE_PROMPT)
    rc = krp.main(["--prompt-file", str(prompt), "--card", "c1", "--round", "1",
                   "--jobs-dir", str(tmp_path), "--engine", "hermes",
                   "--flags-path", _flags(tmp_path, "on")])
    assert rc == 0 and "## Lessons from KB" in prompt.read_text()
    assert "section added" in capsys.readouterr().out


def test_cli_main_never_fails_on_missing_prompt(tmp_path, fake_recall):
    rc = krp.main(["--prompt-file", str(tmp_path / "nope"), "--card", "c", "--round", "1",
                   "--jobs-dir", str(tmp_path), "--engine", "hermes",
                   "--flags-path", _flags(tmp_path, "on")])
    assert rc == 0


def test_job_script_calls_hook_after_engine_is_final_and_before_engine_start():
    src = (REPO / "ops/hermes/factory-job.sh").read_text()
    hook = src.index("factory.runner.kb_recall_prompt")
    start = src.index('echo "ENGINE START engine=$engine')
    last_route = max(src.rindex('engine="hermes"; fi', 0, hook), src.rindex("engine=agy;;", 0, hook))
    assert last_route < hook < start
    line = [l for l in src.splitlines() if "factory.runner.kb_recall_prompt" in l][0]
    assert '--engine "$engine"' in line and "|| true; echo engine >" in line  # failure ignored, then the phase marker
    assert src.count("factory.runner.kb_recall_prompt") == 1


def test_review_prompt_builders_do_not_reference_recall():
    src = (REPO / "ops/hermes/factory-job.sh").read_text()
    review_part = src[src.index('PREV="" ; [ $round -gt 1 ]') if 'PREV="" ; [ $round -gt 1 ]' in src else src.index('PREV=""; [ $round -gt 1 ]'):]
    assert "kb_recall" not in review_part
