"""Tests: Card metadata parsing and eligibility gating."""
import os
from pathlib import Path

from factory.kanban.cards import (
    CardMetadata,
    is_card_eligible,
    is_dep_merged,
    parse_card_metadata,
)


def test_parse_metadata_full():
    content = """# factory-19-kanban-board — board orchestrator
Repo: local-llm-software-factory. Data class: O.
Order: 5
Depends: factory-21-auto-stall-recovery, factory-22-strands-fix
allowlist: strands, hermes
"""
    meta = parse_card_metadata("factory-19-kanban-board", content)
    assert meta.card == "factory-19-kanban-board"
    assert meta.order == 5
    assert "factory-21-auto-stall-recovery" in meta.depends
    assert "factory-22-strands-fix" in meta.depends
    assert meta.data_class == "O"
    assert meta.engine_allowlist == ["strands", "hermes"]


def test_parse_metadata_fallback_and_class_p():
    content = """# factory-16-garvis-memory
Data class: P (personal data).
Engine: hermes (local) ONLY — never agy/cloud.
DEPENDENCY: run only after factory-11-repos merged.
"""
    meta = parse_card_metadata("factory-16-garvis-memory", content)
    assert meta.order == 16
    assert meta.data_class == "P"
    assert meta.engine_allowlist == ["hermes"]
    assert "factory-11-repos" in meta.depends


def test_parse_real_card_headers():
    c1 = "Engine: hermes (local). HELD until factory-07 merged.\n"
    m1 = parse_card_metadata("factory-08", c1)
    assert "factory-07" in m1.depends
    assert m1.engine_allowlist == ["hermes"]

    c2 = "Chain after factory-14.\nEngine: agy\n"
    m2 = parse_card_metadata("factory-15", c2)
    assert "factory-14" in m2.depends
    assert m2.engine_allowlist == ["agy"]

    c3 = "Depends on factory-11.\n"
    m3 = parse_card_metadata("factory-12", c3)
    assert "factory-11" in m3.depends

    c4 = "Runs after factory-19.\n"
    m4 = parse_card_metadata("factory-20", c4)
    assert "factory-19" in m4.depends

    # Spec prose must not create false dependencies on card-id or card-ids
    c5 = "1. Card metadata: tasks/<card>.md header lines give order, Depends: (card ids), data class (O/P) and engine allowlist; parse them (fallback: card-id order)."
    m5 = parse_card_metadata("factory-19-kanban-board", c5)
    assert "card-id" not in m5.depends
    assert "card-ids" not in m5.depends


def test_eligibility_hold_and_todo(tmp_path: Path):
    tasks_dir = str(tmp_path / "tasks")
    jobs_dir = str(tmp_path / "jobs")
    scripts_dir = str(tmp_path / "scripts")
    os.makedirs(tasks_dir, exist_ok=True)
    os.makedirs(jobs_dir, exist_ok=True)
    os.makedirs(scripts_dir, exist_ok=True)
    card = "factory-01"

    # Board status Todo or Blocked => not eligible
    assert not is_card_eligible(card, None, tasks_dir, "todo", set())
    assert not is_card_eligible(card, None, tasks_dir, "blocked", set())

    # Existing state file or wrapper => not eligible
    state_file = os.path.join(jobs_dir, f"{card}.started")
    open(state_file, "w").close()
    assert not is_card_eligible(card, None, tasks_dir, "ready", set(), jobs_dir=jobs_dir)
    os.remove(state_file)

    # .hold file => not eligible
    hold_file = os.path.join(tasks_dir, f"{card}.hold")
    open(hold_file, "w").close()
    assert not is_card_eligible(card, None, tasks_dir, "ready", set())
    os.remove(hold_file)

    # Ready without hold => eligible
    assert is_card_eligible(card, None, tasks_dir, "ready", set())


def test_dependency_gating(tmp_path: Path):
    tasks_dir = str(tmp_path / "tasks")
    os.makedirs(tasks_dir, exist_ok=True)
    meta = CardMetadata(
        card="factory-02",
        order=2,
        depends=["factory-01"],
    )

    # Prerequisite not merged
    assert not is_card_eligible("factory-02", meta, tasks_dir, "ready", set())

    # Prerequisite merged
    assert is_card_eligible("factory-02", meta, tasks_dir, "ready", {"factory-01"})
    assert is_dep_merged("factory-01", {"factory-01-baselines"})
    assert is_dep_merged("factory-22", {"factory-22-strands-engine-fix"})
    # No loose prefix false matches
    assert not is_dep_merged("factory-2", {"factory-21-auto-stall-recovery"})
    assert not is_dep_merged("factory-07a", {"factory-07b-runner"})
    assert not is_dep_merged("factory-19-foo", {"factory-19-bar"})
    assert is_dep_merged("factory-19-foo", {"factory-19-foo"})


def test_never_agy_limited_to_header_lines():
    content = """# factory-19-kanban-board
Repo: local-llm-software-factory. Data class: O.
Engine: strands preferred, else hermes; agy allowed (class O).
Build:
1. Card metadata: parse header lines.
3. Engine choice by class: class-P (config/repos.yaml) never agy; default strands.
"""
    meta = parse_card_metadata("factory-19-kanban-board", content)
    assert meta.data_class == "O"
    assert "agy" in meta.engine_allowlist


def test_engine_header_value_stops_at_sentence_end():
    meta = parse_card_metadata("factory-40", "Engine: hermes (local). Base: main. do not use agy\n")
    assert meta.engine_allowlist == ["hermes"]
    meta2 = parse_card_metadata("factory-41", "Engine: strands; never agy allowed here\n")
    assert "agy" not in meta2.engine_allowlist


def test_parse_claude_in_engine_allowlist():
    """claude must be kept so paid-only and claude+strands lists reach choose_engine."""
    m = parse_card_metadata("factory-05", "Engine allowlist: claude.\n")
    assert m.engine_allowlist == ["claude"]
    m = parse_card_metadata("factory-05", "Engine allowlist: claude, strands.\n")
    assert m.engine_allowlist == ["claude", "strands"]
    m = parse_card_metadata("factory-05", "allowlist: claude, agy\n")
    assert m.engine_allowlist == ["claude", "agy"]
    m = parse_card_metadata("factory-05", "Engine: claude\n")
    assert m.engine_allowlist == ["claude"]
    m = parse_card_metadata("factory-05", "Engine: strands preferred, else hermes; claude allowed (class O).\n")
    assert "claude" in m.engine_allowlist



def test_prose_dependency_order_through_factory_inbox_is_not_a_depends_line():
    """The word 'dependency' in body prose must not invent a factory-inbox dep."""
    content = """# factory-135-intake-plan-apply
Repo: local-llm-software-factory. Data class: O. Engine allowlist: strands, hermes, agy, claude.
Engine: hermes (fallback: claude).
Depends: factory-134-intake-plan-claude.
Hold or supersede the parent so it is not built as a monolith, and enqueue the children in dependency order through factory-inbox only (release plus order listed or sequential; never write the queue file by hand).
"""
    meta = parse_card_metadata("factory-135-intake-plan-apply", content)
    assert meta.depends == ["factory-134-intake-plan-claude"]


def test_factory_inbox_token_on_depends_line_is_ignored():
    meta = parse_card_metadata("factory-20", "Depends: factory-inbox, factory-19.\n")
    assert meta.depends == ["factory-19"]


def test_dependency_header_with_colon_still_counts():
    meta = parse_card_metadata("factory-16", "DEPENDENCY: run only after factory-11-repos merged.\n")
    assert "factory-11-repos" in meta.depends


def test_dependency_header_fallback_after_period_still_counts():
    """Line-start fallback: tokens after the first period still count."""
    meta = parse_card_metadata("factory-16", "DEPENDENCY: see notes. factory-3\n")
    assert meta.depends == ["factory-3"]
