"""Lessons and delivery-impact section of the factory-metrics dashboard.

Fixture recall artifacts and a fixture dreaming report in tmp; the collector writes a
temp snapshot.  Never reads or writes live jobs, the live KB or the live state tree.
"""
from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from factory.metrics import collector as col
from factory.metrics import lessons_view as lv
from factory.metrics import window as win
from test_factory_58_metrics import T0, world  # noqa: F401 - fixture reuse

REPO = Path(__file__).resolve().parent.parent
FIX_KB = REPO / "tests" / "fixtures" / "kb"
PLUGIN = REPO / "ops" / "hermes" / "plugins" / "factory-metrics"

PERSONAL_BODY = "PERSONAL-BODY my partner's surgery is on Friday"
PERSONAL_NAME = "contact-jane.doe@gmail.com.md"


def _artifact(jobs: Path, card: str, n: int, mode: str, injected: bool, recalled: list, dropped=(), ts=None):
    p = jobs / f"{card}.r{n}.kb-recall.json"
    p.write_text(json.dumps({"mode": mode, "injection_happened": injected, "considered": 5,
                             "recalled": recalled, "dropped": list(dropped), "truncated": ["t-1"],
                             "token_count": 120, "elapsed_seconds": 0.2, "timeout": False}))
    if ts is not None:
        import os
        os.utime(p, (ts, ts))


def _lesson(i: str, name: str, **extra) -> dict:
    return {"id": i, "type": "policy", "name": name, "tokens": 40, **extra}


@pytest.fixture
def kb(tmp_path: Path, monkeypatch) -> Path:
    root = tmp_path / "kb"
    shutil.copytree(FIX_KB, root)
    monkeypatch.setenv("KB_MEMORY_ROOT", str(root))
    return root


@pytest.fixture
def lessons_world(world, kb):  # noqa: F811
    # card A (strands r1 changes requested, claude r2 approve, merged): lessons injected -> "on"
    _artifact(world.jobs, "factory-01-a", 1, "on", True,
              [_lesson("L-1", "run-tests-first.md"), _lesson("L-2", "small-commits.md")],
              dropped=[{"id": "p-1", "type": "preference", "name": "x", "reason": "type preference is denied"}],
              ts=T0 + 50)
    _artifact(world.jobs, "factory-01-a", 2, "on", True, [_lesson("L-1", "run-tests-first.md")], ts=T0 + 1300)
    # card B (agy r1 approve, merged): recall computed, not injected -> "shadow"
    _artifact(world.jobs, "factory-02-b", 1, "shadow", False,
              [_lesson("L-1", "run-tests-first.md"), _lesson("L-3", "check-imports.md"),
               {"id": "pref-9", "type": "preference", "name": "home-routine.md", "content": PERSONAL_BODY},
               _lesson("L-4", PERSONAL_NAME, content=PERSONAL_BODY, text=PERSONAL_BODY)],
              dropped=[{"id": "q", "type": "fact", "name": PERSONAL_NAME,
                        "reason": "matches class-P content guard (email)"}],
              ts=T0 + 86400 * 7)
    # card C: no artifacts -> "off"
    return world


def _refresh(w):
    return col.refresh(w.src, runner=w.git, now=T0 + 86400 * 8)


# --------------------------------------------------------------------------- cohorts

def test_cohort_split_on_shadow_off(lessons_world):
    snap = _refresh(lessons_world)
    co = snap["lessons"]["cohorts"]
    assert (co["on"]["cards"], co["shadow"]["cards"], co["off"]["cards"]) == (1, 1, 1)
    # on: card A, round 1 changes requested, 2 rounds to merge, one claude round
    assert co["on"]["first_pass"] == {"reviewed": 1, "approved": 0, "rate": 0.0}
    assert co["on"]["rounds_to_merge_median"] == 2 and co["on"]["escalation_rounds"] == 1
    assert co["on"]["merged"] == 1 and co["on"]["time_to_merge_h_median"] == 1.0
    # shadow: card B, first-pass approval on an agy round
    assert co["shadow"]["first_pass"]["rate"] == 1.0 and co["shadow"]["escalated_cards"] == 1
    assert co["shadow"]["rounds_to_merge_median"] == 1
    # off: card C, never merged, no review
    assert co["off"]["merged"] == 0 and co["off"]["first_pass"]["rate"] is None
    assert co["off"]["time_to_merge_h_median"] is None


def test_on_mode_without_injection_is_shadow_baseline():
    rows = [{"card": "c", "round": 1, "mode": "on", "injected": False, "ts": 1.0}]
    assert lv.card_cohorts(rows) == {"c": "shadow"}
    rows.append({"card": "c", "round": 2, "mode": "on", "injected": True, "ts": 2.0})
    assert lv.card_cohorts(rows) == {"c": "on"}


# --------------------------------------------------------------------------- recalls and top lessons

def test_recalls_per_round_counts(lessons_world):
    les = _refresh(lessons_world)["lessons"]
    t = les["recall_totals"]
    assert (t["rounds"], t["injected_rounds"], t["shadow_rounds"]) == (3, 2, 1)
    assert (t["injected"], t["shadow"], t["dropped"], t["truncated"]) == (3, 4, 2, 3)
    assert t["dropped_by"] == {"denied_type": 1, "class_p": 1}
    r = {(x["card"], x["round"]): x for x in les["recalls"]}
    assert r[("factory-01-a", 1)]["injected_count"] == 2 and r[("factory-01-a", 1)]["dropped_count"] == 1
    assert r[("factory-02-b", 1)]["shadow_count"] == 4 and r[("factory-02-b", 1)]["injected_count"] == 0


def test_top_lessons_ranking(lessons_world):
    top = _refresh(lessons_world)["lessons"]["top_lessons"]
    assert top[0]["id"] == "L-1" and top[0]["name"] == "run-tests-first.md"
    assert (top[0]["uses"], top[0]["injected_uses"], top[0]["shadow_uses"], top[0]["cards"]) == (3, 2, 1, 2)
    assert top[1]["id"] == "L-2"  # injected use ranks above a shadow-only use with the same count
    assert {u["id"] for u in top[2:] if not u["withheld"]} == {"L-3"}


# --------------------------------------------------------------------------- dreaming

def test_lessons_per_day_from_fixture_report(lessons_world):
    les = _refresh(lessons_world)["lessons"]
    assert les["lessons_per_day"] == [{"date": "2026-12-01", "added": 5, "runs": 2}]
    assert les["lessons_added_total"] == 5


# --------------------------------------------------------------------------- gaps

def test_missing_artifacts_and_reports_are_gaps_not_zero(world, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setenv("KB_MEMORY_ROOT", str(tmp_path / "empty-kb"))
    snap = _refresh(world)
    les = snap["lessons"]
    assert les["recall_totals"] is None and les["recalls"] is None and les["top_lessons"] is None
    assert les["lessons_per_day"] is None and les["lessons_added_total"] is None
    srcs = {g["source"] for g in snap["gaps"]}
    assert {"kb_recall", "dreaming"} <= srcs
    # the rest of the page still renders, and delivery for the off cohort is still there
    assert snap["headline"]["merged_prs"] == 3 and snap["lora"] is not None
    assert les["cohorts"]["off"]["cards"] == 3 and les["cohorts"]["on"]["cards"] == 0


def test_unreadable_artifact_is_gap(lessons_world):
    (lessons_world.jobs / "factory-03-c.r1.kb-recall.json").write_text("{not json")
    snap = _refresh(lessons_world)
    assert any(g["source"] == "kb_recall" and "factory-03-c.r1" in g["detail"] for g in snap["gaps"])
    assert snap["lessons"]["cohorts"]["off"]["cards"] == 1


# --------------------------------------------------------------------------- class-P

def test_personal_class_body_never_in_snapshot_or_events(lessons_world):
    snap = _refresh(lessons_world)
    for text in (json.dumps(snap), Path(lessons_world.src.snapshot_path()).read_text(),
                 Path(lessons_world.src.events_path()).read_text()):
        assert PERSONAL_BODY not in text
        assert "jane.doe@gmail.com" not in text
        assert "home-routine.md" not in text
        assert "content guard (email)" not in text  # drop reasons shown as categories only
    withheld = [u for u in snap["lessons"]["top_lessons"] if u["withheld"]]
    assert len(withheld) == 2 and all(u["name"] is None and u["id"].startswith("withheld-") for u in withheld)


# --------------------------------------------------------------------------- windows

def test_window_view_filters_recalls_and_keeps_cohorts(lessons_world):
    _refresh(lessons_world)
    ev = win.load_events(lessons_world.src.events_path())
    w = win.parse_window(from_="2026-10-25T00:00", to="2026-10-28T00:00")
    v = win.window_view(ev, w, now=T0 + 86400 * 8)
    les = v["lessons"]
    assert {r["card"] for r in les["recalls"]} == {"factory-01-a"}
    assert les["lessons_per_day"] == []
    assert les["cohorts"]["on"]["cards"] == 1 and les["cohorts"]["shadow"]["cards"] == 0
    assert any("shadow cohort" in g["detail"] for g in v["gaps"])


# --------------------------------------------------------------------------- page and docs

def test_plugin_renders_lessons_section_without_entry_text():
    js = (PLUGIN / "dashboard" / "dist" / "index.js").read_text()
    assert "function LessonsView" in js and "h(LessonsView, { lessons: data.lessons })" in js
    for label in ("Delivery by recall cohort", "Top lessons used", "Lessons added per day", "Shadow (baseline)"):
        assert label in js
    body = js[js.index("function LessonsView"):js.index("function MemoryView")]
    assert ".content" not in body and ".text" not in body and "fetch" not in body


def test_docs_describe_lessons_section():
    doc = (REPO / "docs" / "factory-metrics-dashboard.md").read_text()
    for needle in ("Lessons and delivery impact", "kb-recall.json", "dreaming-", "shadow", "withheld"):
        assert needle in doc, needle
