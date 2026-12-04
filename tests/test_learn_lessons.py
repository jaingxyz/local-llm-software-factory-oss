"""Tests for factory/learn/lessons.py — aggregation and status preservation."""
import json
from factory.learn.history import CardOutcome
from factory.learn.lessons import aggregate_lessons, get_approved_lessons, load_lessons


def test_aggregate_lessons_stats_and_themes(tmp_path):
    lessons_path = str(tmp_path / "lessons.json")

    # 4 cards of kind 'runner'
    c1 = CardOutcome(
        card="card-1", card_kind="runner", engine_per_round={1: "strands"},
        rounds_to_merge=1, claude_verdict="APPROVE", blocker_categories=["wrong arg order"]
    )
    c2 = CardOutcome(
        card="card-2", card_kind="runner", engine_per_round={1: "strands"},
        rounds_to_merge=2, claude_verdict="APPROVE", blocker_categories=["wrong arg order"]
    )
    c3 = CardOutcome(
        card="card-3", card_kind="runner", engine_per_round={1: "hermes"},
        rounds_to_merge=3, claude_verdict="APPROVE", blocker_categories=["tests writing into real state"]
    )
    c4 = CardOutcome(
        card="card-4", card_kind="runner", engine_per_round={1: "hermes"},
        rounds_to_merge=None, claude_verdict="CHANGES REQUESTED", blocker_categories=[]
    )

    data = aggregate_lessons([c1, c2, c3, c4], lessons_path=lessons_path)

    # Check stats by kind
    runner_stats = data["by_kind"]["runner"]
    assert runner_stats["strands"]["total"] == 2
    assert runner_stats["strands"]["merged"] == 2
    assert runner_stats["strands"]["success_rate"] == 1.0
    assert runner_stats["strands"]["median_rounds"] == 1.5

    assert runner_stats["hermes"]["total"] == 2
    assert runner_stats["hermes"]["merged"] == 1
    assert runner_stats["hermes"]["success_rate"] == 0.5

    # Check recurring lessons: new start proposed
    lessons = data["lessons"]
    lesson_map = {l["id"]: l for l in lessons}
    assert "lesson-wrong-arg-order" in lesson_map
    arg_lesson = lesson_map["lesson-wrong-arg-order"]
    assert arg_lesson["status"] == "proposed"
    assert arg_lesson["evidence"]["count"] == 2
    assert arg_lesson["evidence"]["source_cards"] == ["card-1", "card-2"]


def test_aggregate_lessons_preserves_status(tmp_path):
    lessons_file = tmp_path / "lessons.json"
    # Seed an approved lesson and a rejected lesson
    seed = {
        "by_kind": {},
        "lessons": [
            {
                "id": "lesson-tests-writing-into-real-state",
                "text": "Keep tests isolated.",
                "evidence": {"count": 1, "source_cards": ["card-prev"]},
                "status": "approved",
            },
            {
                "id": "lesson-malformed-scripts",
                "text": "Check scripts.",
                "evidence": {"count": 1, "source_cards": ["card-old"]},
                "status": "rejected",
            },
        ],
    }
    lessons_file.write_text(json.dumps(seed))

    # New card with 'tests writing into real state'
    c1 = CardOutcome(
        card="card-5", card_kind="runner", engine_per_round={1: "strands"},
        rounds_to_merge=1, claude_verdict="APPROVE",
        blocker_categories=["tests writing into real state"]
    )

    res = aggregate_lessons([c1], lessons_path=str(lessons_file))
    res_map = {l["id"]: l for l in res["lessons"]}

    # 'tests writing into real state' remains approved with updated evidence
    assert res_map["lesson-tests-writing-into-real-state"]["status"] == "approved"
    assert "card-5" in res_map["lesson-tests-writing-into-real-state"]["evidence"]["source_cards"]
    # 'malformed scripts' remains rejected
    assert res_map["lesson-malformed-scripts"]["status"] == "rejected"

    # Only approved lessons returned
    approved = get_approved_lessons(str(lessons_file))
    assert len(approved) == 1
    assert approved[0]["id"] == "lesson-tests-writing-into-real-state"


# ── factory-110: auto-approve / auto-retire / backup / audit ──────────────

from factory.learn.lessons import MAX_INJECTED_LESSONS, apply_auto_status, backup_lessons  # noqa: E402

THEME = "wrong arg order"
LID = "lesson-wrong-arg-order"
CR = "CHANGES REQUESTED"


def _oc(card, merged_at=None, verdicts=None, blockers=None, cats=(THEME,)):
    return CardOutcome(
        card=card, card_kind="runner", engine_per_round={1: "hermes"},
        rounds_to_merge=merged_at,
        claude_verdict="APPROVE" if merged_at else CR,
        blocker_categories=list(cats),
        round_verdicts=dict(verdicts or {}), round_blockers=dict(blockers or {}),
    )


def _write_advice(path, rows):
    with open(path, "a", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(dict(row_type="advice", **r)) + "\n")


def _audit(d):
    p = d / "lesson-status.log"
    return [json.loads(l) for l in p.read_text().splitlines()] if p.exists() else []


def _status(res, lid=LID):
    return {l["id"]: l for l in res["lessons"]}[lid]["status"]


def test_auto_approve_two_sources_and_source_merge(tmp_path):
    path = str(tmp_path / "lessons.json")
    res = aggregate_lessons([_oc("a", merged_at=2), _oc("b")], lessons_path=path, auto_status=True)
    assert _status(res) == "approved"
    assert load_lessons(path)["lessons"][0]["status"] == "approved"
    log = _audit(tmp_path)
    assert len(log) == 1
    row = log[0]
    assert row["lesson_id"] == LID and row["old_status"] == "proposed"
    assert row["new_status"] == "approved"
    assert "source card a merged" in row["reason"] and row["ts"]


def test_auto_approve_via_received_then_merged(tmp_path):
    path = str(tmp_path / "lessons.json")
    _write_advice(tmp_path / "decisions.jsonl",
                  [dict(card="c", round=1, lesson_ids=[LID], lessons=[])])
    hist = [_oc("a"), _oc("b"), _oc("c", merged_at=1, cats=())]
    res = aggregate_lessons(hist, lessons_path=path, auto_status=True)
    assert _status(res) == "approved"
    assert "received by c" in _audit(tmp_path)[0]["reason"]


def test_no_approve_with_one_source_card(tmp_path):
    path = str(tmp_path / "lessons.json")
    res = aggregate_lessons([_oc("a", merged_at=1)], lessons_path=path, auto_status=True)
    assert _status(res) == "proposed"
    assert _audit(tmp_path) == []


def test_no_approve_without_later_merge(tmp_path):
    path = str(tmp_path / "lessons.json")
    # c received the lesson at r3 but merged at r2 (before injection): not "later".
    _write_advice(tmp_path / "decisions.jsonl", [dict(card="c", round=3, lesson_ids=[LID])])
    hist = [_oc("a"), _oc("b"), _oc("c", merged_at=2, cats=())]
    res = aggregate_lessons(hist, lessons_path=path, auto_status=True)
    assert _status(res) == "proposed"


def test_no_auto_status_when_disabled(tmp_path):
    path = str(tmp_path / "lessons.json")
    res = aggregate_lessons([_oc("a", merged_at=1), _oc("b", merged_at=1)], lessons_path=path)
    assert _status(res) == "proposed"
    assert _audit(tmp_path) == []


def _seed(d, status):
    p = d / "lessons.json"
    p.write_text(json.dumps({"by_kind": {}, "lessons": [{
        "id": LID, "text": "Check arg order.",
        "evidence": {"count": 2, "source_cards": ["a", "b"]}, "status": status,
    }]}))
    return str(p)


def test_auto_retire_after_consecutive_post_injection_failures(tmp_path):
    path = _seed(tmp_path, "approved")
    # Old-style advice row: lesson text only, no ids.
    _write_advice(tmp_path / "decisions.jsonl",
                  [dict(card="x", round=2, lessons=["Check arg order."])])
    fails = _oc("x", verdicts={1: CR, 2: CR, 3: CR},
                blockers={1: [THEME], 2: [THEME], 3: [THEME]})
    res = aggregate_lessons([_oc("a", merged_at=1), _oc("b"), fails], lessons_path=path,
                            auto_status=True)
    assert _status(res) == "retired"
    log = _audit(tmp_path)
    assert [(r["old_status"], r["new_status"]) for r in log] == [("approved", "retired")]
    assert "r2-r3" in log[0]["reason"]
    # Retired is kept (not deleted) and never injected.
    assert get_approved_lessons(path) == []
    assert any(l["id"] == LID for l in load_lessons(path)["lessons"])


def test_no_retire_pre_injection_non_consecutive_or_other_theme(tmp_path):
    path = _seed(tmp_path, "approved")
    _write_advice(tmp_path / "decisions.jsonl", [
        dict(card="x", round=3, lesson_ids=[LID]),
        dict(card="y", round=1, lesson_ids=[LID]),
        dict(card="z", round=1, lesson_ids=[LID]),
    ])
    # x: failures at r1-r2 before injection at r3; r3 approves.
    x = _oc("x", merged_at=3, verdicts={1: CR, 2: CR, 3: "APPROVE"},
            blockers={1: [THEME], 2: [THEME]})
    # y: theme failures at r1 and r3, separated by r2 without the theme.
    y = _oc("y", verdicts={1: CR, 2: CR, 3: CR}, blockers={1: [THEME], 3: [THEME]})
    # z: two consecutive failures but on another theme.
    z = _oc("z", verdicts={1: CR, 2: CR}, blockers={1: ["syntax error"], 2: ["syntax error"]})
    res = aggregate_lessons([x, y, z], lessons_path=path, auto_status=True)
    assert _status(res) == "approved"
    assert _audit(tmp_path) == []


def test_sticky_statuses_preserved_on_reaggregation(tmp_path):
    for status in ("retired", "rejected", "approved"):
        d = tmp_path / status
        d.mkdir()
        path = _seed(d, status)
        hist = [_oc("a", merged_at=1), _oc("b", merged_at=1)]
        for _ in range(2):
            res = aggregate_lessons(hist, lessons_path=path, auto_status=True)
            assert _status(res) == status
        assert _audit(d) == []


def test_backup_created_before_write(tmp_path):
    path = _seed(tmp_path, "proposed")
    before = (tmp_path / "lessons.json").read_text()
    aggregate_lessons([_oc("a", merged_at=1), _oc("b")], lessons_path=path, auto_status=True)
    baks = sorted(tmp_path.glob("lessons.json.bak-*"))
    assert len(baks) == 1
    assert baks[0].read_text() == before
    assert _status(load_lessons(path)) == "approved"
    assert not list(tmp_path.glob("lessons.json.tmp-*"))


def test_backup_absent_file_and_pruning(tmp_path):
    p = tmp_path / "lessons.json"
    assert backup_lessons(str(p)) is None
    p.write_text("{}")
    for _ in range(5):
        backup_lessons(str(p), keep=3)
    assert len(list(tmp_path.glob("lessons.json.bak-*"))) == 3


def test_get_approved_lessons_ranked_by_evidence(tmp_path):
    p = tmp_path / "lessons.json"
    lessons = [
        {"id": f"l{i}", "text": f"t{i}", "status": "approved",
         "evidence": {"count": i, "source_cards": [f"c{j}" for j in range(i)]}}
        for i in range(1, 12)
    ]
    lessons.append({"id": "p", "text": "p", "status": "proposed", "evidence": {"count": 99}})
    lessons.append({"id": "r", "text": "r", "status": "retired", "evidence": {"count": 99}})
    p.write_text(json.dumps({"by_kind": {}, "lessons": lessons}))
    approved = get_approved_lessons(str(p))
    assert [l["id"] for l in approved][:3] == ["l11", "l10", "l9"]
    assert len(approved) == 11
    assert MAX_INJECTED_LESSONS == 8


def test_apply_auto_status_missing_decisions(tmp_path):
    lessons = [{"id": LID, "theme": THEME, "status": "approved",
                "evidence": {"count": 2, "source_cards": ["a", "b"]}}]
    assert apply_auto_status(lessons, [], str(tmp_path / "nope.jsonl")) == []
    assert lessons[0]["status"] == "approved"
