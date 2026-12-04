import textwrap
from factory.s0 import cardsize, escalation


def _flags(tmp_path, body):
    p = tmp_path / "flags.yaml"; p.write_text(body); return str(p)


def test_small_card_not_split():
    est = cardsize.estimate("Fix typo in README.md heading.")
    assert not est.split and est.files == 1 and est.minutes < 27


def test_large_card_split_with_reasons():
    card = textwrap.dedent("""
    Build login screen, API endpoint, DB migration and tests.
    - edit app/ui/Login.tsx
    - edit app/api/auth.ts
    - add db/migrations/001.sql
    - add tests/test_auth.py
    - update README.md
    - wire CI workflow
    - handle oauth token refresh
    """)
    est = cardsize.estimate(card)
    assert est.split
    assert any("files" in r for r in est.reasons)
    assert est.bullets == 7


def test_cli_exit_codes(tmp_path, capsys):
    small = tmp_path / "c.md"; small.write_text("Rename a variable in x.py")
    assert cardsize.main([str(small)]) == 0
    big = tmp_path / "b.md"; big.write_text("\n".join(f"- touch m{i}/f{i}.py api db ui" for i in range(9)))
    assert cardsize.main([str(big)]) == 3


def test_escalation_default_two_rounds(tmp_path):
    p = _flags(tmp_path, "escalate_after_one_round: off\n")
    assert escalation.local_rounds_before_escalation(p) == 2
    assert not escalation.should_escalate(1, flags_path=p)
    assert escalation.should_escalate(2, flags_path=p)


def test_escalation_flag_on_one_round(tmp_path):
    p = _flags(tmp_path, "escalate_after_one_round: on\n")
    assert escalation.should_escalate(1, flags_path=p)
    assert not escalation.should_escalate(1, senior_breaker_open=True, flags_path=p)


def test_escalation_missing_or_garbage_flag_is_default(tmp_path):
    assert escalation.local_rounds_before_escalation(str(tmp_path / "nope.yaml")) == 2
    assert escalation.local_rounds_before_escalation(_flags(tmp_path, "escalate_after_one_round: maybe\n")) == 2


def test_repo_flags_file_values():
    from factory.flags import get_flag
    for f in ("escalate_after_one_round", "kill_switch"):
        assert get_flag(f) == "off", f
    assert get_flag("model_registry") == "on"  # approved by the maintainer 2026-11-01
    for f in ("langfuse_scores", "stall_detection", "learning_log"):
        assert get_flag(f) == "on", f
