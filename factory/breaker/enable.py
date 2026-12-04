"""Circuit breaker enable-path validation and CLI.

Validates proposed circuit_breaker mode transitions (off -> shadow -> on, any -> off).
Enforces preconditions before any mode flip:
1. kill_switch is off (in flags, cost-caps, and state/KILL file).
2. cost-caps.yaml parses cleanly with required sections.
3. breaker state store is readable and valid JSON.
4. grok_interim_review flag is only allowed when target mode is 'on'.

CRITICAL: This module NEVER writes to config/factory-flags.yaml.
Flipping feature flags remains a manual step requiring the maintainer's explicit approval.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Optional

import yaml

from factory.flags import _norm, FLAGS_PATH, REPO_ROOT
from factory.s0 import killswitch

COST_CAPS_PATH = os.path.join(REPO_ROOT, "config", "cost-caps.yaml")
VALID_MODES = ("off", "shadow", "on")


def check_enable(
    target: str,
    *,
    flags_path: Optional[str] = None,
    caps_path: Optional[str] = None,
    state_dir: Optional[str] = None,
) -> tuple[bool, list[str]]:
    """Validate a proposed circuit_breaker transition to `target` mode.

    Transition rules:
      - off -> shadow: allowed
      - shadow -> on: allowed
      - any -> off: always allowed
      - off -> on: directly refused (must transition through shadow first)
      - on -> shadow: refused (must roll back to off first)
      - target == current: allowed (no-op)

    Preconditions (for enabling 'shadow' or 'on'):
      1. kill_switch off (flags, cost-caps, state/KILL)
      2. cost caps parsed
      3. breaker state store readable
      4. grok_interim_review only allowed when target == on

    Returns:
      (ok: bool, reasons: list[str])
    """
    target_clean = str(target).strip().lower() if target is not None else ""
    if target_clean not in VALID_MODES:
        return False, [
            f"unknown target mode {target!r}; must be one of 'off', 'shadow', 'on'"
        ]

    # any -> off is always allowed unconditionally
    if target_clean == "off":
        return True, []

    reasons: list[str] = []

    # Read current flags
    fp = flags_path or FLAGS_PATH
    flags_data: dict = {}
    flags_read_ok = True
    try:
        with open(fp) as f:
            data = yaml.safe_load(f)
        if isinstance(data, dict):
            flags_data = data
        else:
            reasons.append(f"flags file {fp} is not a valid YAML mapping")
            flags_read_ok = False
    except Exception as e:
        reasons.append(f"cannot read flags file {fp}: {e}")
        flags_read_ok = False

    current_mode = _norm(flags_data.get("circuit_breaker"), "off") if flags_read_ok else "off"
    if current_mode not in VALID_MODES:
        current_mode = "off"

    # Transition validation
    if current_mode == "off" and target_clean == "on":
        reasons.append("direct transition off->on refused: must transition through shadow first")
    elif current_mode == "on" and target_clean == "shadow":
        reasons.append("transition on->shadow refused: only off->shadow, shadow->on, and any->off are allowed")

    # Precondition 1: kill_switch off
    if _norm(flags_data.get("kill_switch"), "off") != "off":
        reasons.append(f"kill_switch is on in {fp}")

    kf = os.environ.get("FACTORY_KILL_FILE") or killswitch.KILL_FILE
    if os.path.exists(kf):
        reasons.append(f"kill switch active: file exists ({kf})")

    # Precondition 2: cost caps parsed (and cost caps kill_switch)
    cp = caps_path or COST_CAPS_PATH
    if not os.path.isfile(cp):
        reasons.append(f"cost caps file not found: {cp}")
    else:
        try:
            with open(cp) as f:
                caps_data = yaml.safe_load(f)
            if not isinstance(caps_data, dict):
                reasons.append(f"cost caps file {cp} is not a valid YAML mapping")
            else:
                if _norm(caps_data.get("kill_switch"), "off") != "off":
                    reasons.append(f"kill_switch is on in cost caps file {cp}")
                if "caps" not in caps_data or not isinstance(caps_data.get("caps"), dict):
                    reasons.append(f"cost caps file {cp} missing expected 'caps' section (must be a mapping)")
        except Exception as e:
            reasons.append(f"failed to parse cost caps file {cp}: {e}")

    try:
        if killswitch.is_killed(flags_path=fp, caps_path=cp):
            if not any("kill" in r.lower() for r in reasons):
                reasons.append("kill switch is active")
    except Exception as e:
        reasons.append(f"failed to evaluate kill switch status: {e}")

    # Precondition 3: breaker state store readable
    try:
        s_dir = state_dir or os.path.join(REPO_ROOT, "state")
        health_path = os.path.join(s_dir, "engine_health.json")
        if os.path.exists(health_path):
            with open(health_path, "r") as f:
                content = f.read()
            if content.strip():
                data = json.loads(content)
                if not isinstance(data, dict):
                    reasons.append(f"breaker state store {health_path} is not a JSON object")
        else:
            if not os.path.exists(s_dir):
                reasons.append(f"breaker state directory {s_dir} does not exist")
    except Exception as e:
        reasons.append(f"breaker state store is not readable: {e}")

    # Precondition 4: grok_interim_review only allowed when target==on
    grok_val = _norm(flags_data.get("grok_interim_review"), "off")
    if grok_val == "on" and target_clean != "on":
        reasons.append(
            f"grok_interim_review is enabled ('on'), but is only allowed when circuit_breaker target mode is 'on' (target is '{target_clean}')"
        )

    ok = (len(reasons) == 0)
    return ok, reasons


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m factory.breaker.enable",
        description="Circuit breaker enable path check (never modifies config/factory-flags.yaml)",
    )
    parser.add_argument(
        "--check",
        required=True,
        help="Proposed circuit breaker target mode to validate (off, shadow, on)",
    )
    parser.add_argument(
        "--flags-path",
        default=None,
        help="Path to factory-flags.yaml (defaults to config/factory-flags.yaml)",
    )
    parser.add_argument(
        "--caps-path",
        default=None,
        help="Path to cost-caps.yaml (defaults to config/cost-caps.yaml)",
    )
    parser.add_argument(
        "--state-dir",
        default=None,
        help="Path to breaker state directory (defaults to state/)",
    )

    args = parser.parse_args(argv)

    ok, reasons = check_enable(
        args.check,
        flags_path=args.flags_path,
        caps_path=args.caps_path,
        state_dir=args.state_dir,
    )

    if ok:
        print(f"VERDICT: OK — transition to circuit_breaker='{args.check}' is allowed.")
        return 0
    else:
        print(f"VERDICT: REFUSED — transition to circuit_breaker='{args.check}' is refused:")
        for r in reasons:
            print(f"  - {r}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
