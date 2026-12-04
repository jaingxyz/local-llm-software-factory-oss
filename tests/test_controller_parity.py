"""Tests for factory.kanban.controller_parity (factory-42c2, factory-96).

Synthetic, schema-shaped state files in a temp HERMES_HOME only; never the
real ~/.hermes or this repo's config/.  ``repo_root`` is a temp dir with no git,
so the git part of the merged set is empty unless a test passes one.
"""
import json
import os
import shutil

import pytest

from factory.inbox import processor
from factory.kanban import controller_parity as cp

needs_cargo = pytest.mark.skipif(shutil.which("cargo") is None, reason="cargo not available")

FLAGS_ON = "controller: rust-shadow\nkanban_orchestrator: on\n"


def _entry(card, after=None):
    order = "sequential" if after else "listed"
    return {"card": card, "after": after, "order": order, "rebase_to": "main",
            "source": f"{card}.yaml", "ts": "2026-11-03T00:00:00"}


def _home(tmp_path, cards, waiting=None, holds=(), flags=FLAGS_ON, specs=None):
    """Lay out a temp HERMES_HOME + repo config; return live_paths for it.

    Every queue card gets a plain ``tasks/<card>.md`` spec unless ``specs``
    maps it to a body (None: no spec at all).
    """
    paths = cp.live_paths(str(tmp_path / "hermes"), str(tmp_path / "repo"))
    os.makedirs(os.path.dirname(paths["queue"]))
    os.makedirs(paths["tasks_dir"])
    os.makedirs(paths["jobs_dir"])
    os.makedirs(paths["scripts_dir"])
    os.makedirs(os.path.dirname(paths["flags"]))
    with open(paths["queue"], "w") as f:
        json.dump({"cards": cards}, f)
    bodies = {e["card"]: "" for e in cards}
    bodies.update(specs or {})
    for card, body in bodies.items():
        if body is not None:
            with open(os.path.join(paths["tasks_dir"], f"{card}.md"), "w") as f:
                f.write(f"# {card}\n{body}")
    if waiting is not None:
        with open(paths["waiting"], "w") as f:
            json.dump(waiting, f)
    for card in holds:
        with open(os.path.join(paths["tasks_dir"], f"{card}.hold"), "w") as f:
            f.write("held by test\n")
    with open(paths["flags"], "w") as f:
        f.write(flags)
    with open(paths["caps"], "w") as f:
        f.write("version: 1\ncaps:\n  per_card: { max_paid_usd: 0, max_wall_minutes: 45 }\n")
    return paths


def _repo(tmp_path):
    return str(tmp_path / "repo")


def _mtimes(root):
    out = {}
    for d, _, files in os.walk(root):
        for n in files:
            p = os.path.join(d, n)
            out[p] = os.stat(p).st_mtime_ns
    return out


@pytest.fixture(scope="module")
def binary():
    if shutil.which("cargo") is None:
        pytest.skip("cargo not available")
    return cp.build_binary()


# ---------------------------------------------------------------------------
# Python side and diff (no cargo)
# ---------------------------------------------------------------------------


def test_python_ready_set_order_hold_and_after(tmp_path):
    paths = _home(tmp_path, [_entry("factory-a"), _entry("factory-b", "factory-a"),
                             _entry("factory-c"), _entry("factory-d")], holds=["factory-d"])
    assert cp.python_ready_set(paths, set()) == ["factory-a", "factory-c"]


def test_python_ready_set_orchestrator_off_is_empty(tmp_path):
    paths = _home(tmp_path, [_entry("factory-a")], flags="kanban_orchestrator: off\n")
    assert cp.python_ready_set(paths, set()) == []


def test_diff_sets_names_only():
    rc, msg = cp.diff_sets(["a", "b"], ["a", "b"])
    assert (rc, msg) == (0, "MATCH (start pick: a; 2 ready: a, b)")
    rc, msg = cp.diff_sets(["a", "b"], ["a", "c"])
    assert rc == 1 and "only python: b" in msg and "only rust:   c" in msg and "start pick" not in msg
    rc, msg = cp.diff_sets(["a", "b"], ["b", "a"])
    assert rc == 1 and "order python: a, b" in msg
    assert "start pick python: a; rust: b" in msg


def test_no_cargo_returns_rc2(tmp_path, monkeypatch):
    paths = _home(tmp_path, [_entry("factory-a")])
    monkeypatch.setattr(cp.shutil, "which", lambda name: None)
    rc, msg = cp.check(paths, set())
    assert rc == 2 and "cargo not available" in msg


def test_cli_without_live_is_usage_error(capsys):
    assert cp.main([]) == 2


def test_cli_missing_crate_returns_rc2(tmp_path, capsys):
    _home(tmp_path, [_entry("factory-a")])
    rc = cp.main(["--live", "--hermes-home", str(tmp_path / "hermes"),
                  "--repo-root", str(tmp_path / "repo")])
    assert rc == 2
    assert capsys.readouterr().out.startswith("ERROR")


def _fail(paths, card):
    with open(os.path.join(paths["tasks_dir"], f"{card}.failed"), "w") as f:
        f.write("stuck: test\n")


def test_python_ready_set_skips_failed_and_its_sequence(tmp_path):
    paths = _home(tmp_path, [_entry("factory-a"), _entry("factory-b", "factory-a"),
                             _entry("factory-c")])
    _fail(paths, "factory-a")
    assert cp.python_ready_set(paths, set()) == ["factory-c"]


# ---------------------------------------------------------------------------
# Python vs Rust (needs cargo)
# ---------------------------------------------------------------------------


@needs_cargo
def test_matching_sets_rc0(tmp_path, binary):
    paths = _home(tmp_path, [_entry("factory-a"), _entry("factory-b", "factory-a"),
                             _entry("factory-c"), _entry("factory-d")],
                  holds=["factory-c"])
    rc, msg = cp.check(paths, set(), binary=binary, repo_root=_repo(tmp_path))
    assert rc == 0, msg
    assert msg == "MATCH (start pick: factory-a; 2 ready: factory-a, factory-d)"


@needs_cargo
def test_failed_card_and_sequence_match_rc0(tmp_path, binary):
    # factory-95 (tick 1560): a .failed head card and the sequence after it.
    paths = _home(tmp_path, [_entry("factory-56a"), _entry("factory-57", "factory-56a"),
                             _entry("factory-65"), _entry("factory-66", "factory-65"),
                             _entry("factory-70")],
                  holds=["factory-65"])
    _fail(paths, "factory-56a")
    rc, msg = cp.check(paths, set(), binary=binary, repo_root=_repo(tmp_path))
    assert rc == 0, msg
    assert msg == "MATCH (start pick: factory-70; 1 ready: factory-70)"


@needs_cargo
def test_matching_after_merged_card_rc0(tmp_path, binary):
    # factory-b's `after` left the queue because it merged: both sides ready it.
    paths = _home(tmp_path, [_entry("factory-b", "factory-a"), _entry("factory-c")])
    rc, msg = cp.check(paths, {"factory-a"}, binary=binary, repo_root=_repo(tmp_path))
    assert rc == 0, msg
    assert "factory-b, factory-c" in msg


@needs_cargo
def test_empty_queue_and_no_specs_rc0(tmp_path, binary):
    rc, msg = cp.check(_home(tmp_path, []), set(), binary=binary, repo_root=_repo(tmp_path))
    assert (rc, msg) == (0, "MATCH (start pick: none; 0 ready: none)")


@needs_cargo
def test_typo_after_matches_rc0(tmp_path, binary):
    # #139 MINOR: factory-b waits on factory-z, which is neither a card nor
    # merged.  Python keeps waiting; Rust used to treat it as done.
    paths = _home(tmp_path, [_entry("factory-a"), _entry("factory-b", "factory-z")])
    rc, msg = cp.check(paths, set(), binary=binary, repo_root=_repo(tmp_path))
    assert (rc, msg) == (0, "MATCH (start pick: factory-a; 1 ready: factory-a)"), msg


@needs_cargo
def test_cards_outside_the_queue_match_rc0(tmp_path, binary):
    paths = _home(tmp_path, [_entry("factory-9")],
                  specs={"factory-3-x": "", "factory-4-y": "Depends: factory-90.\n"})
    rc, msg = cp.check(paths, set(), binary=binary, repo_root=_repo(tmp_path))
    assert (rc, msg) == (0, "MATCH (start pick: factory-9; 2 ready: factory-9, factory-3-x)"), msg
    rc, msg = cp.check(paths, {"factory-90-hermes-builder-reliability"}, binary=binary,
                       repo_root=_repo(tmp_path))
    assert rc == 0 and "3 ready: factory-9, factory-3-x, factory-4-y" in msg, msg


@needs_cargo
def test_divergent_orchestrator_flag_missing_rc1(tmp_path, binary):
    paths = _home(tmp_path, [_entry("factory-a")], flags="controller: launchd\n")
    rc, msg = cp.check(paths, set(), binary=binary, repo_root=_repo(tmp_path))
    assert rc == 1 and "only rust:   factory-a" in msg


@needs_cargo
def test_rust_mode_parity_rc0(tmp_path, binary):
    paths = _home(tmp_path, [_entry("factory-a")], flags="controller: rust\nkanban_orchestrator: on\n")
    rc, msg = cp.check(paths, set(), binary=binary, repo_root=_repo(tmp_path))
    # rust mode now succeeds (appends to shadow); parity check uses --dry-run
    # so no live state is written.
    assert rc == 0, msg


@needs_cargo
def test_no_state_file_changes_and_no_ack(tmp_path, binary, monkeypatch):
    # The Python side is order_by_queue (no pruning, no waiting.json, no ack)
    # even with a merged card to prune, a stale waiting.json and a card stuck
    # behind a held one.
    acks = []
    monkeypatch.setattr(processor, "send_ack", lambda summary, runner=None: acks.append(summary))
    paths = _home(tmp_path, [_entry("factory-m"), _entry("factory-a"),
                             _entry("factory-b", "factory-a"), _entry("factory-c")],
                  waiting={"factory-x": {"after": "factory-y", "after_state": "queued"}},
                  holds=["factory-a"])
    with open(paths["queue"]) as f:
        queue_before = f.read()
    before = _mtimes(str(tmp_path))
    rc, msg = cp.check(paths, {"factory-m"}, binary=binary, repo_root=_repo(tmp_path))
    # Both sides now see the merged set: the not-yet-pruned card is skipped.
    assert (rc, msg) == (0, "MATCH (start pick: factory-c; 1 ready: factory-c)"), msg
    assert _mtimes(str(tmp_path)) == before
    with open(paths["queue"]) as f:
        assert f.read() == queue_before
    assert acks == []
    assert not os.path.exists(os.path.join(paths["inbox_dir"], "state", "inbox.log"))


@needs_cargo
def test_cli_live_match(tmp_path, binary, monkeypatch, capsys):
    _home(tmp_path, [_entry("factory-a")])
    monkeypatch.setattr(cp, "build_binary", lambda repo_root: binary)
    rc = cp.main(["--live", "--hermes-home", str(tmp_path / "hermes"),
                  "--repo-root", str(tmp_path / "repo")])
    assert rc == 0
    assert capsys.readouterr().out.strip() == "MATCH (start pick: factory-a; 1 ready: factory-a)"
