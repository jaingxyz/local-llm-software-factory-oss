"""Live local builder: engine flag hermes vs strands (direct switch, replaces factory-88)."""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from factory.flags import get_local_builder, installed_flags_path
from factory.kanban.engine_choice import choose_engine
from factory.runner import auto_recovery
from factory.runner.auto_recovery import decide


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "ops" / "hermes" / "factory-requests.py"


def _flags(tmp_path: Path, **vals: str) -> str:
    p = tmp_path / "factory-flags.yaml"
    body = "".join(f"{k}: {v}\n" for k, v in vals.items())
    p.write_text(body)
    return str(p)


def test_get_local_builder_reads_explicit_flags(tmp_path: Path):
    assert get_local_builder(_flags(tmp_path, engine="hermes")) == "hermes"
    assert get_local_builder(_flags(tmp_path, engine="strands")) == "strands"
    assert get_local_builder(_flags(tmp_path, engine="claude")) == "hermes"  # not allowed
    assert get_local_builder(_flags(tmp_path, kill_switch="off")) == "hermes"  # missing key


def test_installed_flags_path_is_this_checkout():
    path = Path(installed_flags_path())
    assert path == ROOT / "config" / "factory-flags.yaml"
    assert get_local_builder() == "hermes"


def test_choose_engine_class_o_sample_is_hermes(tmp_path: Path):
    """A sample class-O card with the committed flag is hermes (verification)."""
    eng = choose_engine(
        card="factory-99-sample",
        data_class="O",
        allowlist=["claude", "strands"],
        merged_cards={"factory-22"},
        flags_path=_flags(tmp_path, engine="hermes"),
    )
    assert eng == "hermes"


def test_fallback_chain_skips_strands_when_flag_is_hermes(tmp_path: Path):
    hermes = _flags(tmp_path, engine="hermes")
    walk, e = [], "hermes"
    while e and len(walk) < 10:
        walk.append(e)
        e = auto_recovery.next_fallback_coder(e, hermes)
    assert walk == ["hermes", "claude"]  # no automatic claude -> agy hop
    assert auto_recovery.next_fallback_coder("strands", hermes) == "claude"
    assert auto_recovery.CODER_FALLBACK_CHAIN["hermes"] == "strands"  # historical / flag-off map


def test_fallback_chain_restored_when_flag_is_strands(tmp_path: Path):
    strands = _flags(tmp_path, engine="strands")
    walk, e = [], "hermes"
    while e and len(walk) < 10:
        walk.append(e)
        e = auto_recovery.next_fallback_coder(e, strands)
    assert walk == ["hermes", "strands", "claude"]  # no automatic claude -> agy hop


def test_auto_recovery_does_not_queue_strands_when_flag_is_hermes(tmp_path: Path):
    flags = _flags(tmp_path, auto_stall_recovery="on", engine="hermes")
    jobs, tasks = tmp_path / "jobs", tmp_path / "tasks"
    jobs.mkdir(); tasks.mkdir()
    plan = decide(
        card="card-088", round=1, engine="hermes",
        status="aborted stalled", jobs_dir=str(jobs),
        tasks_dir=str(tasks), flags_path=flags,
    )
    assert plan is None


def test_auto_recovery_still_queues_strands_when_flag_is_strands(tmp_path: Path):
    flags = _flags(tmp_path, auto_stall_recovery="on", engine="strands")
    jobs, tasks = tmp_path / "jobs", tmp_path / "tasks"
    jobs.mkdir(); tasks.mkdir()
    plan = decide(
        card="card-088", round=1, engine="hermes",
        status="aborted stalled", jobs_dir=str(jobs),
        tasks_dir=str(tasks), flags_path=flags,
    )
    assert plan is not None
    assert plan.engine == "strands"
    assert plan.next_round == 2


def _load_requests():
    spec = importlib.util.spec_from_file_location("factory_requests_hermes_builder", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_fix_round_accepts_hermes_and_rejects_unknown(tmp_path: Path, monkeypatch):
    h = tmp_path / "hermes"
    repo = tmp_path / "repo"
    (repo / "config").mkdir(parents=True)
    (repo / "config" / "factory-flags.yaml").write_text("kill_switch: off\nengine: hermes\n")
    (h / "handoffs" / "tasks").mkdir(parents=True)
    (h / "handoffs" / "tasks" / "factory-01-sample.md").write_text(
        "# factory-01-sample\nRound cap: 3\nEngine allowlist: claude, hermes, strands.\n"
    )
    monkeypatch.setenv("FACTORY_HERMES_HOME", str(h))
    monkeypatch.setenv("FACTORY_REPO", str(repo))
    m = _load_requests()
    assert m.validate_fix_round({
        "card": "factory-01-sample", "round": 2, "engine": "hermes", "reviewer": "claude",
    }) == ""
    assert m.validate_fix_round({
        "card": "factory-01-sample", "round": 2, "engine": "strands", "reviewer": "claude",
    }) == ""
    assert m.validate_fix_round({
        "card": "factory-01-sample", "round": 2, "engine": "agy", "reviewer": "agy",
    }) == ""
    err = m.validate_fix_round({
        "card": "factory-01-sample", "round": 2, "engine": "gpt", "reviewer": "claude",
    })
    assert err == "engine must be claude|strands|hermes|agy"


def test_scan_engine_prefers_hermes_over_strands_when_flag_is_hermes(tmp_path: Path, monkeypatch):
    repo = tmp_path / "repo"
    (repo / "config").mkdir(parents=True)
    (repo / "config" / "factory-flags.yaml").write_text("engine: hermes\n")
    monkeypatch.setenv("FACTORY_REPO", str(repo))
    monkeypatch.setenv("FACTORY_HERMES_HOME", str(tmp_path / "h"))
    (tmp_path / "h" / "handoffs" / "tasks").mkdir(parents=True)
    m = _load_requests()
    # claude still wins when listed (cloud); hermes beats strands when claude is absent,
    # even if the allowlist omits hermes.
    assert m._scan_engine("Engine allowlist: claude, strands.\n") == "claude"
    assert m._scan_engine("Engine allowlist: strands, hermes.\n") == "hermes"
    assert m._scan_engine("Engine allowlist: strands.\n") == "strands"
    assert m._scan_engine("Engine allowlist: claude, strands.\n") == "claude"
    body = "Engine allowlist: strands, agy.\n"  # omits hermes, not only-strands
    assert m._scan_engine(body) == "hermes"
    assert m._scan_engine("Engine allowlist: agy.\n") == ""
    assert m._scan_engine("Engine allowlist: claude, agy.\n") == "claude"


def test_scan_engine_strands_first_when_flag_is_strands(tmp_path: Path, monkeypatch):
    repo = tmp_path / "repo"
    (repo / "config").mkdir(parents=True)
    (repo / "config" / "factory-flags.yaml").write_text("engine: strands\n")
    monkeypatch.setenv("FACTORY_REPO", str(repo))
    monkeypatch.setenv("FACTORY_HERMES_HOME", str(tmp_path / "h"))
    (tmp_path / "h" / "handoffs" / "tasks").mkdir(parents=True)
    m = _load_requests()
    assert m._scan_engine("Engine allowlist: hermes, strands.\n") == "strands"
    assert m._scan_engine("Engine allowlist: claude, strands.\n") == "claude"
