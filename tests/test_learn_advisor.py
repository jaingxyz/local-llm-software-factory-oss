"""Tests for factory/learn/advisor.py — engine recommendation and lesson injection."""
import json
from factory.learn.advisor import advise
from factory.learn.history import CardOutcome


def test_advisor_insufficient_data_fallback(tmp_path):
    # Only 1 card in history (< 3 similar cards)
    h = [CardOutcome(card="card-1", card_kind="runner", engine_per_round={1: "hermes"}, rounds_to_merge=1)]
    advice = advise(card="card-2", card_kind="runner", history=h)
    assert advice.fallback is True
    assert "insufficient data" in advice.reason
    assert advice.recommended_engine in ("strands", "hermes")
    assert advice.expected_rounds == 2.0


def test_advisor_selects_best_engine(tmp_path):
    lessons_path = tmp_path / "lessons.json"
    # Lessons data showing strands performs better than hermes on kind 'runner'
    lessons_path.write_text(json.dumps({
        "by_kind": {
            "runner": {
                "hermes": {"total": 4, "merged": 2, "success_rate": 0.5, "median_rounds": 3.0},
                "strands": {"total": 3, "merged": 3, "success_rate": 1.0, "median_rounds": 1.0},
            }
        },
        "lessons": [],
    }))

    # 3 historical cards with engine runs to satisfy min threshold
    h = [
        CardOutcome(card="c1", card_kind="runner", engine_per_round={1: "strands"}),
        CardOutcome(card="c2", card_kind="runner", engine_per_round={1: "hermes"}),
        CardOutcome(card="c3", card_kind="runner", engine_per_round={1: "strands"}),
    ]

    advice = advise(card="target-card", card_kind="runner", history=h, lessons_path=str(lessons_path))
    assert advice.fallback is False
    assert advice.recommended_engine == "strands"
    assert advice.expected_rounds == 1.0


def test_advisor_class_p_never_agy(tmp_path):
    lessons_path = tmp_path / "lessons.json"
    # Even if agy has 100% success rate on 10 cards
    lessons_path.write_text(json.dumps({
        "by_kind": {
            "runner": {
                "agy": {"total": 10, "merged": 10, "success_rate": 1.0, "median_rounds": 1.0},
                "strands": {"total": 4, "merged": 3, "success_rate": 0.75, "median_rounds": 2.0},
                "hermes": {"total": 4, "merged": 2, "success_rate": 0.5, "median_rounds": 3.0},
            }
        },
        "lessons": [],
    }))

    h = [CardOutcome(card=f"c{i}", card_kind="runner", engine_per_round={1: "agy"}) for i in range(5)]

    advice = advise(
        card="personal-card",
        data_class="class-P",
        card_kind="runner",
        history=h,
        lessons_path=str(lessons_path),
    )
    assert advice.recommended_engine != "agy"
    assert advice.recommended_engine == "strands"
    assert advice.data_class == "class-P"


def test_advisor_only_approved_lessons_injected(tmp_path):
    lessons_path = tmp_path / "lessons.json"
    lessons_path.write_text(json.dumps({
        "by_kind": {},
        "lessons": [
            {"id": "l1", "text": "Approved lesson 1", "status": "approved"},
            {"id": "l2", "text": "Proposed lesson 2", "status": "proposed"},
            {"id": "l3", "text": "Rejected lesson 3", "status": "rejected"},
            {"id": "l4", "text": "Approved lesson 4", "status": "approved"},
        ],
    }))

    advice = advise(card="c1", card_kind="runner", history=[], lessons_path=str(lessons_path))
    assert len(advice.lessons) == 2
    assert "Approved lesson 1" in advice.lessons
    assert "Approved lesson 4" in advice.lessons
    assert "Proposed lesson 2" not in advice.lessons
    assert "Rejected lesson 3" not in advice.lessons
    assert "## Lessons from past cards" in advice.prompt_addition


def test_advisor_ignores_in_flight_cards(tmp_path):
    # Cards without engine_per_round are in-flight and should not satisfy threshold
    h = [CardOutcome(card=f"c{i}", card_kind="runner") for i in range(5)]
    advice = advise(card="target", card_kind="runner", history=h)
    assert advice.fallback is True
    assert "insufficient data" in advice.reason


def test_advisor_class_p_from_task_file(tmp_path):
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    (tasks_dir / "p-card.md").write_text("# Card\nData class: P\n")
    advice = advise(card="p-card", tasks_dir=str(tasks_dir), history=[])
    assert advice.data_class == "class-P"
    assert advice.recommended_engine != "agy"


def test_advisor_injects_max_8_highest_evidence(tmp_path):
    """factory-110: at most 8 approved lessons, highest evidence first (not file order)."""
    lessons_path = tmp_path / "lessons.json"
    lessons = [
        {"id": f"l{i}", "text": f"lesson {i}", "status": "approved",
         "evidence": {"count": i, "source_cards": []}}
        for i in range(1, 11)
    ]
    lessons.append({"id": "ret", "text": "retired one", "status": "retired",
                    "evidence": {"count": 50, "source_cards": []}})
    lessons_path.write_text(json.dumps({"by_kind": {}, "lessons": lessons}))
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    advice = advise(card="c", data_class="O", card_kind="runner", history=[],
                    lessons_path=str(lessons_path), state_dir=str(tmp_path),
                    tasks_dir=str(tasks_dir), jobs_dir=str(tmp_path))
    assert advice.lessons == [f"lesson {i}" for i in range(10, 2, -1)]
    assert advice.lesson_ids == [f"l{i}" for i in range(10, 2, -1)]
    assert "retired one" not in advice.prompt_addition
    assert advice.prompt_addition.startswith("## Lessons from past cards")
