"""Kill switch (plan v3 §8; Step 0 guardrails).

kill_switch: on in EITHER config/factory-flags.yaml or config/cost-caps.yaml, OR the
presence of state/KILL (touch it to kill without editing YAML) => killed.
When killed: every paid path / cloud worker / non-local engine is refused and routing is
forced to local Qwen. Callers ask `allow(route)` before dispatching anything.
"""
from __future__ import annotations
import os
import yaml
from factory.flags import _norm, REPO_ROOT, FLAGS_PATH

COST_CAPS = os.path.join(REPO_ROOT, "config", "cost-caps.yaml")
KILL_FILE = os.environ.get("FACTORY_KILL_FILE") or os.path.join(REPO_ROOT, "state", "KILL")
LOCAL_ROUTES = {"local", "hermes", "strands", "claude_review_local_cli", "qwen_local"}
REVIEW_ROUTES = {"claude_review_local_cli", "claude"}
# claude review via local CLI is an included subscription, not paid cloud (cost-caps.yaml note);
# grok fallback, antigravity, cloud_cell, managed adapters are blocked under kill.


def is_killed(flags_path=None, caps_path=None, kill_file=None) -> bool:
    kf = kill_file or os.environ.get("FACTORY_KILL_FILE") or KILL_FILE
    if os.path.exists(kf):
        return True
    for p in (flags_path or FLAGS_PATH, caps_path or COST_CAPS):
        try:
            with open(p) as f:
                data = yaml.safe_load(f)
            if not isinstance(data, dict):
                return True   # unparsable or corrupted YAML fails safe => killed
            val = _norm(data.get("kill_switch"), "off")
            if val != "off":
                return True   # anything other than an explicit off (e.g. on/typo) fails safe
        except Exception:
            return True       # unreadable, missing, or parse error fails safe => killed
    return False


def allow(route: str, **kw) -> bool:
    """Check if a route is allowed.

    Under kill: only LOCAL_ROUTES are permitted.  REVIEW_ROUTES (e.g. 'claude')
    are NOT allowed here — callers must check REVIEW_ROUTES separately for
    review-specific paths.  This prevents 'claude' from leaking into coding
    routes under kill (fix for #33).
    """
    if not is_killed(**kw):
        return True
    # Under kill: coding routes must stay local.
    return route in LOCAL_ROUTES


def allow_review(route: str, **kw) -> bool:
    """Check if a review route is allowed under kill.

    REVIEW_ROUTES (e.g. 'claude', 'claude_review_local_cli') are permitted
    for review paths even when kill is active.  This is separate from
    allow() so coding paths cannot accidentally get claude.
    """
    if not is_killed(**kw):
        return True
    return route in REVIEW_ROUTES


def effective_route(route: str, fallback: str = "local", **kw) -> str:
    return route if allow(route, **kw) else fallback
