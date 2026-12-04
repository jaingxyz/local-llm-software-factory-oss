"""Escalation round count and target (plan v3 Step 0; flags escalate_after_one_round, escalation_engine; factory-50).

After N failed local (hermes/strands) rounds the next round is built by the escalation
coder, agy (the Antigravity CLI, headless safe mode); Claude stays the reviewer and is the
final fallback coder: it takes the round only when agy is unavailable (not signed in, probe
failed, not in the card's engine allowlist, class-P refusal) or errors out.
off (default) => N = 2 failed local rounds before escalating.
on            => N = 1. Either way the kill switch refuses escalation (stay local).
Flag ``escalation_engine``: ``agy`` (default) | ``claude`` (rollback: Claude builds the
escalation round as before, with agy no longer tried).
Wired into the round runner by factory/runner/escalation_route.py (docs/engine-escalation.md).
Turning the escalation flag on is the maintainer's decision (logged in STATUS.md).
"""
from factory.flags import get_flag

DEFAULT_ROUNDS = 2
PROPOSED_ROUNDS = 1
ESCALATION_TARGET = "agy"
FINAL_FALLBACK = "claude"


def escalation_target(flags_path=None) -> str:
    """Engine that builds an escalation (or automatic empty-round) round: agy by default."""
    return get_flag("escalation_engine", ESCALATION_TARGET, flags_path, ("agy", "claude"))


def local_rounds_before_escalation(flags_path=None) -> int:
    on = get_flag("escalate_after_one_round", "off", flags_path, ("off", "on")) == "on"
    return PROPOSED_ROUNDS if on else DEFAULT_ROUNDS


def should_escalate(failed_local_rounds: int, senior_breaker_open: bool = False, flags_path=None) -> bool:
    if senior_breaker_open:
        return False
    return failed_local_rounds >= local_rounds_before_escalation(flags_path)
