"""Tests for factory/decider/decider.py (S5 decider skeleton).

Verifies:
  - Each rule (class-P, kill_switch, antigravity off, open breaker, flags.engine default, history)
  - Parametrized class-P test ensuring agy is NEVER yielded under any combination
  - should_use_decider behavior (False unless decider == on)
  - Determinism across repeated calls
  - Confidence calculation from history and breaker states
"""
from __future__ import annotations

import itertools
import pytest

from factory.decider.decider import Decision, decide, should_use_decider
from factory.engine.base import Card


# ==============================================================================
# Rule 1: class-P => hermes always (hard rule, cannot be overridden)
# ==============================================================================


def test_rule_class_p_defaults_to_hermes():
    decision = decide(
        {"data_class": "P"},
        breaker_states={},
        flags={"engine": "strands", "antigravity": "off"},
    )
    assert decision.engine == "hermes"
    assert "class-P" in decision.reason
    assert decision.alternatives == ()


def test_rule_class_p_overrides_flags_engine_strands():
    decision = decide(
        {"data_class": "class-P"},
        breaker_states={},
        flags={"engine": "strands"},
    )
    assert decision.engine == "hermes"
    assert decision.alternatives == ()


def test_rule_class_p_overrides_antigravity_even_when_flag_on():
    decision = decide(
        {"data_class": "P"},
        breaker_states={"antigravity": "closed"},
        flags={"engine": "antigravity", "antigravity": "on"},
    )
    assert decision.engine == "hermes"
    assert decision.engine != "antigravity"
    assert "antigravity" not in decision.alternatives
    assert "agy" not in decision.alternatives


def test_rule_class_p_with_card_object():
    card = Card(
        id="test-card-p",
        title="Personal Data Card",
        spec="spec",
        repo_path="/path/to/repo",
        base_branch="main",
        data_class="P",
    )
    decision = decide(
        card,
        breaker_states={},
        flags={"engine": "strands"},
    )
    assert decision.engine == "hermes"
    assert decision.alternatives == ()


def test_rule_class_p_with_class_p_boolean_dict():
    decision = decide(
        {"class_p": True},
        breaker_states={},
        flags={"engine": "strands"},
    )
    assert decision.engine == "hermes"


def test_rule_class_p_even_if_hermes_breaker_is_open():
    """Hard rule: class-P cannot be overridden even if hermes breaker is open."""
    decision = decide(
        {"data_class": "class-P"},
        breaker_states={"hermes": "open", "antigravity": "closed"},
        flags={"engine": "antigravity", "antigravity": "on"},
    )
    assert decision.engine == "hermes"
    assert decision.confidence == 0.0
    assert "antigravity" not in decision.alternatives
    assert "agy" not in decision.alternatives


# ==============================================================================
# Parametrized: class-P NEVER yields agy for ANY input combination
# ==============================================================================

CLASS_P_METAS = [
    {"data_class": "P"},
    {"data_class": "class-P"},
    {"data_class": "class_p"},
    {"data_class": "p"},
    {"class_p": True},
    "class-P",
    Card(id="C1", title="T", spec="S", repo_path="R", base_branch="M", data_class="P"),
    Card(id="C2", title="T", spec="S", repo_path="R", base_branch="M", data_class="class-P"),
]

ENGINES = ["agy", "antigravity", "strands", "hermes", "custom"]
AGY_FLAGS = ["off", "trial", "on"]
KILL_SWITCH_FLAGS = ["off", "on"]
BREAKER_STATES_LIST = [
    {},
    {"hermes": "closed", "antigravity": "closed"},
    {"hermes": "open", "antigravity": "closed"},
    {"hermes": "open", "agy": "closed"},
    {"hermes": "open", "antigravity": "open"},
    {"strands": "open"},
]
HISTORIES = [
    None,
    [],
    [{"engine": "antigravity", "tests_rc": 0, "claude_verdict": "APPROVE"}],
    [{"engine": "hermes", "tests_rc": 0, "claude_verdict": "APPROVE"}],
    [{"engine": "hermes", "tests_rc": 1, "claude_verdict": "CHANGES_REQUESTED"}],
]


@pytest.mark.parametrize("card_meta", CLASS_P_METAS)
@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("agy_flag", AGY_FLAGS)
@pytest.mark.parametrize("kill_switch", KILL_SWITCH_FLAGS)
def test_class_p_never_yields_agy_comprehensive(card_meta, engine, agy_flag, kill_switch):
    """Exhaustive check that class-P NEVER yields agy/antigravity under any input combination."""
    flags = {
        "engine": engine,
        "antigravity": agy_flag,
        "kill_switch": kill_switch,
        "decider": "on",
    }
    breaker_states = {"hermes": "open", "antigravity": "closed", "agy": "closed"}
    history = [{"engine": "antigravity", "tests_rc": 0, "claude_verdict": "APPROVE"}]

    decision = decide(card_meta, breaker_states=breaker_states, flags=flags, history=history)

    assert decision.engine == "hermes", f"Expected hermes, got {decision.engine}"
    assert decision.engine not in ("agy", "antigravity")
    assert "agy" not in decision.alternatives
    assert "antigravity" not in decision.alternatives


@pytest.mark.parametrize("breaker_states", BREAKER_STATES_LIST)
@pytest.mark.parametrize("history", HISTORIES)
def test_class_p_never_yields_agy_breakers_and_history(breaker_states, history):
    flags = {"engine": "antigravity", "antigravity": "on", "kill_switch": "off"}
    decision = decide({"data_class": "P"}, breaker_states=breaker_states, flags=flags, history=history)

    assert decision.engine == "hermes"
    assert decision.engine not in ("agy", "antigravity")
    assert "agy" not in decision.alternatives
    assert "antigravity" not in decision.alternatives


# ==============================================================================
# Rule 2: kill_switch on => hermes
# ==============================================================================


def test_rule_kill_switch_on_routes_to_hermes():
    decision = decide(
        {"data_class": "O"},
        breaker_states={},
        flags={"engine": "strands", "kill_switch": "on"},
    )
    assert decision.engine == "hermes"
    assert "kill_switch" in decision.reason
    assert "agy" not in decision.alternatives
    assert "antigravity" not in decision.alternatives


def test_rule_kill_switch_boolean_true():
    decision = decide(
        {"data_class": "O"},
        breaker_states={},
        flags={"engine": "antigravity", "antigravity": "on", "kill_switch": True},
    )
    assert decision.engine == "hermes"
    assert "kill_switch" in decision.reason


# ==============================================================================
# Rule 3: antigravity off => never agy
# ==============================================================================


@pytest.mark.parametrize("engine_name", ["agy", "antigravity"])
def test_rule_antigravity_off_never_selects_agy(engine_name):
    decision = decide(
        {"data_class": "O"},
        breaker_states={},
        flags={"engine": engine_name, "antigravity": "off"},
    )
    assert decision.engine != "agy"
    assert decision.engine != "antigravity"
    assert decision.engine == "hermes"
    assert "agy" not in decision.alternatives
    assert "antigravity" not in decision.alternatives
    assert "antigravity flag is off" in decision.reason


def test_rule_antigravity_missing_flag_never_selects_agy():
    decision = decide(
        {"data_class": "O"},
        breaker_states={},
        flags={"engine": "antigravity"},
    )
    assert decision.engine != "agy"
    assert decision.engine != "antigravity"
    assert "agy" not in decision.alternatives
    assert "antigravity" not in decision.alternatives


def test_rule_antigravity_on_allows_agy():
    decision = decide(
        {"data_class": "O"},
        breaker_states={},
        flags={"engine": "antigravity", "antigravity": "on"},
    )
    assert decision.engine == "antigravity"


def test_rule_antigravity_trial_allows_agy():
    decision = decide(
        {"data_class": "O"},
        breaker_states={},
        flags={"engine": "antigravity", "antigravity": "trial"},
    )
    assert decision.engine == "antigravity"


# ==============================================================================
# Rule 4: open breaker excludes that engine
# ==============================================================================


def test_rule_open_breaker_excludes_preferred_engine():
    decision = decide(
        {"data_class": "O"},
        breaker_states={"strands": "open"},
        flags={"engine": "strands", "antigravity": "off"},
    )
    assert decision.engine == "hermes"
    assert "strands" not in decision.alternatives
    assert "open breaker for strands" in decision.reason


def test_rule_open_breaker_excludes_antigravity_when_flag_on():
    decision = decide(
        {"data_class": "O"},
        breaker_states={"antigravity": "open"},
        flags={"engine": "antigravity", "antigravity": "on"},
    )
    assert decision.engine == "hermes"
    assert "antigravity" not in decision.alternatives
    assert "open breaker for antigravity" in decision.reason


def test_rule_open_breaker_excludes_hermes_falling_back_to_strands():
    decision = decide(
        {"data_class": "O"},
        breaker_states={"hermes": "open"},
        flags={"engine": "hermes", "antigravity": "off"},
    )
    assert decision.engine == "strands"
    assert "hermes" not in decision.alternatives
    assert "open breaker for hermes" in decision.reason


def test_rule_all_breakers_open_falls_back_to_hermes():
    decision = decide(
        {"data_class": "O"},
        breaker_states={"hermes": "open", "strands": "open", "antigravity": "open"},
        flags={"engine": "strands", "antigravity": "on"},
    )
    assert decision.engine == "hermes"
    assert decision.confidence == 0.0
    assert decision.alternatives == ()


# ==============================================================================
# Rule 5: else default from flags.engine
# ==============================================================================


def test_rule_default_from_flags_engine_strands():
    decision = decide(
        {"data_class": "O"},
        breaker_states={},
        flags={"engine": "strands", "antigravity": "off"},
    )
    assert decision.engine == "strands"
    assert "default from flags.engine: strands" in decision.reason
    assert "hermes" in decision.alternatives
    assert "antigravity" not in decision.alternatives


def test_rule_default_from_flags_engine_hermes():
    decision = decide(
        {"data_class": "O"},
        breaker_states={},
        flags={"engine": "hermes", "antigravity": "off"},
    )
    assert decision.engine == "hermes"
    assert "default from flags.engine: hermes" in decision.reason
    assert "strands" in decision.alternatives


def test_rule_default_from_flags_engine_when_flags_missing_engine():
    decision = decide(
        {"data_class": "O"},
        breaker_states={},
        flags={},
    )
    assert decision.engine == "strands"


# ==============================================================================
# Rule 6: history accepted but only used for confidence
# ==============================================================================


def test_history_does_not_change_engine_choice():
    flags = {"engine": "strands", "antigravity": "off"}
    card = {"data_class": "O"}

    no_hist = decide(card, breaker_states={}, flags=flags, history=None)
    with_hist = decide(
        card,
        breaker_states={},
        flags=flags,
        history=[
            {"engine": "hermes", "tests_rc": 0, "claude_verdict": "APPROVE"},
            {"engine": "strands", "tests_rc": 1, "claude_verdict": "CHANGES_REQUESTED"},
        ],
    )

    # Engine and alternatives remain identical
    assert no_hist.engine == with_hist.engine == "strands"
    assert no_hist.alternatives == with_hist.alternatives == ("hermes",)
    # Only confidence is affected
    assert no_hist.confidence == 1.0
    assert with_hist.confidence == 0.0


def test_history_success_rate_calculation():
    card = {"data_class": "O"}
    flags = {"engine": "strands"}
    history = [
        {"engine": "strands", "tests_rc": 0, "claude_verdict": "APPROVE"},
        {"engine": "strands", "tests_rc": 0, "claude_verdict": "APPROVE"},
        {"engine": "strands", "tests_rc": 0, "claude_verdict": "APPROVE"},
        {"engine": "strands", "tests_rc": 1, "claude_verdict": "CHANGES_REQUESTED"},
    ]
    decision = decide(card, breaker_states={}, flags=flags, history=history)
    assert decision.confidence == 0.75


def test_history_empty_falls_back_to_breaker_confidence():
    card = {"data_class": "O"}
    flags = {"engine": "strands"}
    decision = decide(card, breaker_states={"strands": "half_open"}, flags=flags, history=[])
    assert decision.confidence == 0.5


def test_confidence_open_breaker_is_zero():
    card = {"data_class": "P"}
    decision = decide(
        card,
        breaker_states={"hermes": "open"},
        flags={"engine": "strands"},
        history=[{"engine": "hermes", "tests_rc": 0, "claude_verdict": "APPROVE"}],
    )
    assert decision.engine == "hermes"
    assert decision.confidence == 0.0


# ==============================================================================
# should_use_decider(flags) -> bool
# ==============================================================================


@pytest.mark.parametrize(
    "flags,expected",
    [
        (None, False),
        ({}, False),
        ({"decider": "off"}, False),
        ({"decider": "shadow"}, False),
        ({"decider": "trial"}, False),
        ({"decider": False}, False),
        ({"decider": ""}, False),
        ({"decider": "on"}, True),
        ({"decider": "ON"}, True),
        ({"decider": " on "}, True),
        ({"decider": True}, True),
    ],
)
def test_should_use_decider(flags, expected):
    assert should_use_decider(flags) is expected


# ==============================================================================
# Determinism
# ==============================================================================


def test_determinism_repeated_calls():
    card = {"data_class": "O"}
    breaker_states = {"strands": "half_open"}
    flags = {"engine": "antigravity", "antigravity": "on"}
    history = [
        {"engine": "antigravity", "tests_rc": 0, "claude_verdict": "APPROVE"},
        {"engine": "antigravity", "tests_rc": 1, "claude_verdict": "CHANGES_REQUESTED"},
    ]

    baseline = decide(card, breaker_states=breaker_states, flags=flags, history=history)

    for _ in range(50):
        res = decide(card, breaker_states=breaker_states, flags=flags, history=history)
        assert res.engine == baseline.engine
        assert res.reason == baseline.reason
        assert res.confidence == baseline.confidence
        assert res.alternatives == baseline.alternatives
        assert res == baseline


def test_decision_tuple_unpacking():
    card = {"data_class": "O"}
    flags = {"engine": "strands", "antigravity": "off"}
    engine, reason, conf, alts = decide(card, breaker_states={}, flags=flags)
    assert engine == "strands"
    assert isinstance(reason, str)
    assert conf == 1.0
    assert alts == ("hermes",)


# ==============================================================================
# #132: unknown data_class spellings fail-closed
# ==============================================================================


def test_unknown_data_class_spelling_is_class_p():
    """Unknown data_class spellings (e.g. 'confidential', 'secret') are class-P."""
    for dc in ("confidential", "secret", "restricted", "internal"):
        decision = decide(
            {"data_class": dc},
            breaker_states={},
            flags={"engine": "strands"},
        )
        assert decision.engine == "hermes", f"Expected hermes for data_class={dc!r}"


def test_empty_data_class_is_class_p_in_decider():
    """Empty data_class is treated as class-P (fail-closed)."""
    decision = decide(
        {"data_class": ""},
        breaker_states={},
        flags={"engine": "strands"},
    )
    assert decision.engine == "hermes"


def test_dict_with_no_data_class_is_class_p():
    """Dict with no data_class key is class-P (fail-closed)."""
    decision = decide(
        {"title": "test"},
        breaker_states={},
        flags={"engine": "strands"},
    )
    assert decision.engine == "hermes"


def test_object_with_is_p_attribute():
    """Object with is_p=True attribute is class-P."""
    class FakeCard:
        is_p = True
    decision = decide(
        FakeCard(),
        breaker_states={},
        flags={"engine": "strands"},
    )
    assert decision.engine == "hermes"


def test_object_with_data_class_attribute():
    """Object with data_class attribute is checked."""
    class FakeCard:
        data_class = "P"
    decision = decide(
        FakeCard(),
        breaker_states={},
        flags={"engine": "strands"},
    )
    assert decision.engine == "hermes"


def test_decision_alternatives_is_tuple():
    """#133: Decision.alternatives is a tuple, not a list."""
    decision = decide(
        {"data_class": "O"},
        breaker_states={},
        flags={"engine": "strands", "antigravity": "off"},
    )
    assert isinstance(decision.alternatives, tuple)
    # Verify it's a tuple, not a list
    assert type(decision.alternatives).__name__ == "tuple"


def test_decision_class_p_alternatives_is_empty_tuple():
    """#133: class-P decisions have empty tuple alternatives."""
    decision = decide(
        {"data_class": "P"},
        breaker_states={},
        flags={"engine": "strands"},
    )
    assert isinstance(decision.alternatives, tuple)
    assert decision.alternatives == ()
