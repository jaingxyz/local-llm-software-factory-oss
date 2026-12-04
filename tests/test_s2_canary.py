"""Tests for S2 canary harness (bench/s2_canary.py).

Covers:
- Dry-run path end-to-end with fake runner
- JSONL output schema validation
- Class-P refusal guard (both Python API and CLI)
- Refusal of --live when another local agent is detected (injected detector)
- Dry-run unaffected by detected local agent
- Strands engine behavior
Do NOT run --live in this card.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from bench.s2_canary import (
    default_fake_runner,
    is_local_agent_running,
    load_cards,
    main,
    run_canary,
)
from factory.engine.base import Card


def _create_passing_fake_runner():
    """Return a fake runner that creates a passing test and commits it."""
    def runner(cmd: list[str], cwd: str, timeout: int) -> Any:
        repo_dir = Path(cwd)
        test_file = repo_dir / "test_sample.py"
        test_file.write_text("def test_dummy(): assert 1 + 1 == 2\n")
        subprocess.run(["git", "add", "test_sample.py"], cwd=cwd, capture_output=True, check=True)
        subprocess.run(["git", "commit", "-m", "add test"], cwd=cwd, capture_output=True, check=True)

        res = type("Result", (), {})()
        res.returncode = 0
        res.stdout = b"ok\n"
        res.stderr = b""
        return res
    return runner


def _validate_jsonl_schema(row: dict[str, Any]) -> None:
    """Validate JSONL schema according to S2 canary spec."""
    required_keys = {"card_id", "engine", "status", "wall_time_s", "commits", "tests_rc"}
    assert required_keys.issubset(row.keys()), f"Row missing keys: {required_keys - set(row.keys())}"
    assert "tests rc" not in row, "Duplicate 'tests rc' key must not be present in row"

    assert isinstance(row["card_id"], str) and len(row["card_id"]) > 0
    assert row["engine"] in ("hermes", "strands")
    assert row["status"] in ("ok", "failed", "timeout")
    assert isinstance(row["wall_time_s"], (int, float)) and row["wall_time_s"] >= 0
    assert isinstance(row["commits"], list)
    for c in row["commits"]:
        assert isinstance(c, str)
    assert isinstance(row["tests_rc"], int)


class TestS2CanaryDryRun:
    def test_dry_run_end_to_end_with_custom_fake_runner(self, tmp_path):
        """Dry-run with a runner that produces a commit and passing test."""
        out_file = tmp_path / "results.jsonl"
        cards = [
            Card("card-c1", "Task 1", "Spec 1", "", "main", data_class="O"),
            Card("card-c2", "Task 2", "Spec 2", "", "main", data_class="O"),
        ]

        rows, written_path = run_canary(
            engine_name="hermes",
            cards_source=cards,
            live=False,
            output_path=out_file,
            runner=_create_passing_fake_runner(),
        )

        assert len(rows) == 2
        assert written_path == out_file
        assert out_file.exists()

        lines = out_file.read_text().strip().splitlines()
        assert len(lines) == 2

        for row, line in zip(rows, lines):
            parsed = json.loads(line)
            assert parsed == row
            _validate_jsonl_schema(parsed)
            assert parsed["engine"] == "hermes"
            assert parsed["status"] == "ok"
            assert len(parsed["commits"]) == 1
            assert parsed["tests_rc"] == 0

    def test_dry_run_with_default_fake_runner(self, tmp_path):
        """Dry-run using the default fake runner on canary cards directory."""
        repo_root = Path(__file__).resolve().parent.parent
        canary_cards_dir = repo_root / "bench" / "canary-cards"
        out_file = tmp_path / "results.jsonl"

        rows, written_path = run_canary(
            engine_name="hermes",
            cards_source=canary_cards_dir,
            live=False,
            output_path=out_file,
        )

        assert len(rows) == 5
        assert written_path == out_file
        for row in rows:
            _validate_jsonl_schema(row)
            assert row["engine"] == "hermes"
            assert row["status"] == "ok"
            assert isinstance(row["commits"], list)
            # Without tests committed by default fake runner, pytest returns rc 5 (no tests found)
            assert row["tests_rc"] == 5

    def test_cli_dry_run(self, tmp_path):
        """CLI invocation in dry-run mode."""
        repo_root = Path(__file__).resolve().parent.parent
        canary_cards_dir = repo_root / "bench" / "canary-cards"
        out_file = tmp_path / "cli_results.jsonl"

        rc = main([
            "--engine", "hermes",
            "--cards", str(canary_cards_dir),
            "--dry-run",
            "--out", str(out_file),
        ])

        assert rc == 0
        assert out_file.exists()
        lines = out_file.read_text().strip().splitlines()
        assert len(lines) == 5
        for line in lines:
            _validate_jsonl_schema(json.loads(line))

    def test_strands_engine_configured_dry_run(self, tmp_path):
        """Strands engine with real config command and fake runner reports 'ok'."""
        out_file = tmp_path / "strands.jsonl"
        cards = [Card("strands-c1", "Title", "Spec", "", "main", data_class="O")]

        rows, _ = run_canary(
            engine_name="strands",
            cards_source=cards,
            live=False,
            output_path=out_file,
        )

        assert len(rows) == 1
        row = rows[0]
        _validate_jsonl_schema(row)
        assert row["engine"] == "strands"
        assert row["status"] == "ok"  # Config now has a real command; fake runner returns ok


class TestS2CanaryRefusals:
    def test_class_p_refused_python_api(self, tmp_path):
        """Class-P cards must be strictly refused in canary harness."""
        cards = [
            Card("card-o", "Open task", "Spec", "", "main", data_class="O"),
            Card("card-p", "Personal task", "Spec", "", "main", data_class="P"),
        ]

        with pytest.raises(ValueError, match="Class-P card.*refused"):
            run_canary(
                engine_name="hermes",
                cards_source=cards,
                live=False,
                output_path=tmp_path / "out.jsonl",
            )

    def test_class_p_refused_cli(self, tmp_path):
        """CLI exits with error code 2 when a class-P card is present in directory."""
        cards_dir = tmp_path / "mixed_cards"
        cards_dir.mkdir()
        (cards_dir / "card-p.yaml").write_text(
            "id: p1\ntitle: Secret task\ndata_class: P\nspec: personal\n"
        )

        rc = main([
            "--engine", "hermes",
            "--cards", str(cards_dir),
            "--dry-run",
            "--out", str(tmp_path / "out.jsonl"),
        ])
        assert rc == 2

    def test_live_refused_when_local_agent_detected(self, tmp_path):
        """When live=True, refusal occurs if agent detector reports an active local agent."""
        cards = [Card("c1", "Task", "Spec", "", "main", data_class="O")]

        with pytest.raises(RuntimeError, match="Another local agent is running"):
            run_canary(
                engine_name="hermes",
                cards_source=cards,
                live=True,
                output_path=tmp_path / "out.jsonl",
                agent_detector=lambda: True,
            )

    def test_dry_run_permitted_when_local_agent_detected(self, tmp_path):
        """Dry-run does not consume model slots and is allowed even when an agent runs."""
        cards = [Card("c1", "Task", "Spec", "", "main", data_class="O")]

        rows, _ = run_canary(
            engine_name="hermes",
            cards_source=cards,
            live=False,
            output_path=tmp_path / "out.jsonl",
            agent_detector=lambda: True,
        )
        assert len(rows) == 1
        assert rows[0]["status"] == "ok"

    def test_cli_live_refused_with_detected_agent(self, tmp_path, monkeypatch):
        """CLI with --live returns non-zero when agent detector triggers."""
        import bench.s2_canary as canary_mod
        monkeypatch.setattr(canary_mod, "is_local_agent_running", lambda: True)

        repo_root = Path(__file__).resolve().parent.parent
        canary_cards_dir = repo_root / "bench" / "canary-cards"

        rc = main([
            "--engine", "hermes",
            "--cards", str(canary_cards_dir),
            "--live",
            "--out", str(tmp_path / "out.jsonl"),
        ])
        assert rc == 2


    def test_run_canary_does_not_mutate_caller_cards(self, tmp_path):
        """#42 06#5: run_canary must not mutate caller Card objects."""
        orig_repo = "/original/repo/path"
        orig_workdir = "/original/workdir"
        card = Card("card-mut-test", "Title", "Spec", orig_repo, "main", data_class="O", workdir=orig_workdir)

        out_file = tmp_path / "results.jsonl"
        rows, _ = run_canary(
            engine_name="hermes",
            cards_source=[card],
            live=False,
            output_path=out_file,
            runner=_create_passing_fake_runner(),
        )

        assert len(rows) == 1
        assert card.repo_path == orig_repo, f"Expected {orig_repo}, got {card.repo_path}"
        assert card.workdir == orig_workdir, f"Expected {orig_workdir}, got {card.workdir}"


class TestAgentDetector:
    def test_detector_fails_closed_on_pgrep_error_returncode(self, monkeypatch):
        """#38 06#1: pgrep error returncode (e.g. 2) counts as agent present (fails closed)."""
        def fake_run(cmd, capture_output=True, text=True, check=False):
            res = type("CompletedProcess", (), {})()
            res.returncode = 2
            res.stdout = ""
            res.stderr = "pgrep: internal error"
            return res

        monkeypatch.setattr(subprocess, "run", fake_run)
        assert is_local_agent_running() is True

    def test_detector_fails_closed_on_pgrep_exception(self, monkeypatch):
        """#38 06#1: pgrep exception (e.g. FileNotFoundError) counts as agent present."""
        def fake_run(cmd, capture_output=True, text=True, check=False):
            raise FileNotFoundError("pgrep not found")

        monkeypatch.setattr(subprocess, "run", fake_run)
        assert is_local_agent_running() is True

    def test_detector_excludes_my_pid_and_parent_pid(self, monkeypatch):
        """#39 06#2: parent PID and self PID are excluded from detection."""
        my_pid = os.getpid()
        parent_pid = os.getppid()

        def fake_run(cmd, capture_output=True, text=True, check=False):
            res = type("CompletedProcess", (), {})()
            res.returncode = 0
            # stdout returns only our own pid and parent pid
            res.stdout = f"{my_pid}\n{parent_pid}\n"
            res.stderr = ""
            return res

        monkeypatch.setattr(subprocess, "run", fake_run)
        assert is_local_agent_running() is False

    def test_detector_detects_other_pids(self, monkeypatch):
        """#39 06#2: other matching pids report agent running."""
        my_pid = os.getpid()

        def fake_run(cmd, capture_output=True, text=True, check=False):
            res = type("CompletedProcess", (), {})()
            res.returncode = 0
            res.stdout = f"{my_pid}\n99999\n"
            res.stderr = ""
            return res

        monkeypatch.setattr(subprocess, "run", fake_run)
        assert is_local_agent_running() is True

    def test_detector_pattern_narrows_strands(self, monkeypatch):
        """#39 06#2: pattern uses strands_session.py rather than broad strands."""
        patterns_checked = []

        def fake_run(cmd, capture_output=True, text=True, check=False):
            patterns_checked.append(cmd[2])
            res = type("CompletedProcess", (), {})()
            res.returncode = 1
            res.stdout = ""
            res.stderr = ""
            return res

        monkeypatch.setattr(subprocess, "run", fake_run)
        assert is_local_agent_running() is False
        assert "strands_session.py" in patterns_checked
        assert "strands" not in patterns_checked


class TestCardLoading:
    def test_load_cards_from_canary_dir(self):
        """Verify the 5 canary cards in bench/canary-cards load properly as class-O."""
        repo_root = Path(__file__).resolve().parent.parent
        canary_cards_dir = repo_root / "bench" / "canary-cards"

        cards = load_cards(canary_cards_dir)
        assert len(cards) == 5
        for card in cards:
            assert card.data_class == "O"
            assert card.id.startswith("canary-")
            assert len(card.spec) > 0
            assert card.base_branch == "main"

    def test_explicit_o_data_class_loads(self, tmp_path):
        """#40 06#3: an explicit data_class: O is kept as-is."""
        cards_dir = tmp_path / "cards"
        cards_dir.mkdir()
        (cards_dir / "card1.yaml").write_text(
            "id: c1\ntitle: Test\ndata_class: O\nspec: spec text\n"
        )
        cards = load_cards(cards_dir)
        assert len(cards) == 1
        assert cards[0].data_class == "O"

    def test_invalid_data_class_refused_in_canary(self, tmp_path):
        """#40 06#3: canary refuses non-O/P data_class values (fail-closed)."""
        cards_dir = tmp_path / "cards"
        cards_dir.mkdir()
        (cards_dir / "card1.yaml").write_text(
            "id: c1\ntitle: Test\ndata_class: confidential\nspec: spec text\n"
        )
        with pytest.raises(ValueError, match="Class-P card.*refused"):
            run_canary(
                engine_name="hermes",
                cards_source=cards_dir,
                live=False,
                output_path=tmp_path / "out.jsonl",
            )

    def test_load_cards_warns_on_non_mapping_file(self, tmp_path):
        """#46 06#9: non-mapping card files emit a warning and are skipped."""
        cards_dir = tmp_path / "cards"
        cards_dir.mkdir()
        (cards_dir / "valid.yaml").write_text(
            "id: c1\ntitle: Valid\ndata_class: O\nspec: valid card\n"
        )
        (cards_dir / "invalid_list.yaml").write_text(
            "- item1\n- item2\n"
        )
        with pytest.warns(UserWarning, match="Skipping non-mapping card file"):
            cards = load_cards(cards_dir)

        assert len(cards) == 1
        assert cards[0].id == "c1"

    def test_empty_data_class_refused_in_canary(self, tmp_path):
        """#40 06#3: canary refuses cards with empty data_class (fail-closed)."""
        cards_dir = tmp_path / "cards"
        cards_dir.mkdir()
        (cards_dir / "card1.yaml").write_text(
            "id: c1\ntitle: Test\nspec: spec text\n"
        )
        cards = load_cards(cards_dir)
        # load_cards defaults data_class to "" when not specified
        assert cards[0].data_class == ""
        with pytest.raises(ValueError, match="Class-P card.*refused"):
            run_canary(
                engine_name="hermes",
                cards_source=cards_dir,
                live=False,
                output_path=tmp_path / "out.jsonl",
            )
