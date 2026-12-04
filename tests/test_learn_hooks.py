"""Tests for hooks.py advise, record-outcome, and card-memory subcommands."""
import json
from factory.runner.hooks import main


def test_hooks_flag_off_noop(capsys, tmp_path):
    # Flag off: all subcommands must be no-ops (return 0, no output)
    flags_file = tmp_path / "factory-flags.yaml"
    flags_file.write_text("learning_loop: false\n")

    rc = main(["advise", "--card", "c1", "--flags-path", str(flags_file)])
    assert rc == 0
    captured = capsys.readouterr()
    assert captured.out == ""

    rc = main(["record-outcome", "--card", "c1", "--flags-path", str(flags_file)])
    assert rc == 0
    captured = capsys.readouterr()
    assert captured.out == ""

    rc = main(["card-memory", "--card", "c1", "--flags-path", str(flags_file)])
    assert rc == 0
    captured = capsys.readouterr()
    assert captured.out == ""


def test_hooks_advise_prints_json_and_logs(capsys, tmp_path):
    flags_file = tmp_path / "factory-flags.yaml"
    flags_file.write_text("learning_loop: true\nengine: strands\n")
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    # Hermetic: never fall back to ~/.hermes/handoffs/jobs (sandbox-blocked, and
    # live job history would make the advice depend on the host).
    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir()

    rc = main([
        "advise",
        "--card", "card-test",
        "--flags-path", str(flags_file),
        "--state-dir", str(state_dir),
        "--jobs-dir", str(jobs_dir),
    ])
    assert rc == 0
    captured = capsys.readouterr()
    data = json.loads(captured.out.strip())
    assert data["card"] == "card-test"
    assert "recommended_engine" in data
    assert "expected_rounds" in data

    # Verify decision logged in decisions.jsonl
    dec_file = state_dir / "decisions.jsonl"
    assert dec_file.exists()
    rows = [json.loads(line) for line in dec_file.read_text().splitlines() if line.strip()]
    assert any(r.get("row_type") == "advice" and r.get("card") == "card-test" for r in rows)


def test_hooks_record_outcome(tmp_path):
    flags_file = tmp_path / "factory-flags.yaml"
    flags_file.write_text("learning_loop: true\n")
    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir()
    state_dir = tmp_path / "state"
    state_dir.mkdir()

    # Create dummy job files
    (jobs_dir / "c1.r1.status").write_text("done engine=strands verdict=APPROVE")
    (jobs_dir / "c1.r1.review.md").write_text("VERDICT: APPROVE")

    rc = main([
        "record-outcome",
        "--card", "c1",
        "--flags-path", str(flags_file),
        "--jobs-dir", str(jobs_dir),
        "--state-dir", str(state_dir),
    ])
    assert rc == 0
    lessons_file = state_dir / "lessons.json"
    assert lessons_file.exists()
    content = json.loads(lessons_file.read_text())
    assert "by_kind" in content
    assert "lessons" in content


def test_hooks_card_memory(capsys, tmp_path, monkeypatch):
    monkeypatch.setattr(
        "factory.learn.card_memory._default_gh_runner",
        lambda args: '{"comments": []}',
    )
    flags_file = tmp_path / "factory-flags.yaml"
    flags_file.write_text("learning_loop: true\n")
    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir()
    state_dir = tmp_path / "state"
    state_dir.mkdir()

    (jobs_dir / "c2.r1.status").write_text("done engine=hermes tests=0 verdict=APPROVE")
    (jobs_dir / "c2.r1.review.md").write_text("1. MINOR: `file.py:1` - clean up\nVERDICT: APPROVE")

    rc = main([
        "card-memory",
        "--card", "c2",
        "--flags-path", str(flags_file),
        "--jobs-dir", str(jobs_dir),
        "--state-dir", str(state_dir),
    ])
    assert rc == 0
    captured = capsys.readouterr()
    assert "# Card Memory: c2" in captured.out
    assert "Round 1" in captured.out


def test_hooks_postflight_card_memory(tmp_path, monkeypatch):
    flags_file = tmp_path / "factory-flags.yaml"
    flags_file.write_text("learning_loop: true\n")
    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir()
    state_dir = tmp_path / "state"
    state_dir.mkdir()

    (jobs_dir / "c3.r1.status").write_text("done engine=hermes tests=0 verdict=APPROVE\n")
    (jobs_dir / "c3.r1.review.md").write_text("VERDICT: APPROVE\n")
    monkeypatch.setattr(
        "factory.learn.card_memory._default_gh_runner",
        lambda args: '{"comments": []}',
    )
    rc = main([
        "postflight",
        "--card", "c3",
        "--engine", "hermes",
        "--round", "1",
        "--flags-path", str(flags_file),
        "--jobs-dir", str(jobs_dir),
        "--state-dir", str(state_dir),
    ])
    assert rc == 0
    cache_file = state_dir / "cards" / "c3.md"
    assert cache_file.exists()


# ── factory-110: record-outcome auto-approve wiring ─────────────────────────

def _auto_fixture(tmp_path, flags_text):
    flags_file = tmp_path / "factory-flags.yaml"
    flags_file.write_text(flags_text)
    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir()
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    blocker = "1. BLOCKING: wrong arg order in call to run()\nVERDICT: CHANGES REQUESTED\n"
    for card in ("ca", "cb"):
        (jobs_dir / f"{card}.r1.review.md").write_text(blocker)
    (jobs_dir / "ca.r2.review.md").write_text("VERDICT: APPROVE\n")
    argv = ["record-outcome", "--card", "ca", "--flags-path", str(flags_file),
            "--jobs-dir", str(jobs_dir), "--tasks-dir", str(tasks_dir),
            "--state-dir", str(state_dir)]
    return argv, state_dir


def _lesson_status(state_dir):
    data = json.loads((state_dir / "lessons.json").read_text())
    return {l["id"]: l["status"] for l in data["lessons"]}["lesson-wrong-arg-order"]


def test_hooks_record_outcome_auto_approves(tmp_path):
    argv, state_dir = _auto_fixture(tmp_path, "learning_loop: on\nlesson_auto_approve: on\n")
    assert main(argv) == 0
    assert _lesson_status(state_dir) == "approved"
    log = (state_dir / "lesson-status.log").read_text().splitlines()
    assert len(log) == 1 and json.loads(log[0])["new_status"] == "approved"
    # Second run: previous lessons.json backed up, no duplicate audit line.
    assert main(argv) == 0
    assert list(state_dir.glob("lessons.json.bak-*"))
    assert len((state_dir / "lesson-status.log").read_text().splitlines()) == 1


def test_hooks_record_outcome_opt_out(tmp_path):
    for i, text in enumerate(("learning_loop: on\nlesson_auto_approve: off\n", "learning_loop: on\n")):
        d = tmp_path / f"case{i}"
        d.mkdir()
        argv, state_dir = _auto_fixture(d, text)
        assert main(argv) == 0
        assert _lesson_status(state_dir) == "proposed"
        assert not (state_dir / "lesson-status.log").exists()


def test_hooks_record_outcome_learning_loop_off_noop(tmp_path):
    argv, state_dir = _auto_fixture(tmp_path, "learning_loop: off\nlesson_auto_approve: on\n")
    assert main(argv) == 0
    assert list(state_dir.iterdir()) == []


def test_hooks_advise_logs_lesson_ids_and_round(capsys, tmp_path):
    flags_file = tmp_path / "factory-flags.yaml"
    flags_file.write_text("learning_loop: on\nengine: strands\n")
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir()
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    (state_dir / "lessons.json").write_text(json.dumps({"by_kind": {}, "lessons": [
        {"id": "lesson-x", "text": "Do X.", "status": "approved",
         "evidence": {"count": 2, "source_cards": ["a", "b"]}},
    ]}))
    rc = main(["advise", "--card", "card-r", "--round", "2", "--data-class", "O",
               "--flags-path", str(flags_file), "--state-dir", str(state_dir),
               "--jobs-dir", str(jobs_dir), "--tasks-dir", str(tasks_dir)])
    assert rc == 0
    capsys.readouterr()
    rows = [json.loads(l) for l in (state_dir / "decisions.jsonl").read_text().splitlines()]
    adv = [r for r in rows if r.get("row_type") == "advice"][-1]
    assert adv["lesson_ids"] == ["lesson-x"] and adv["round"] == 2
    assert adv["lessons"] == ["Do X."]
