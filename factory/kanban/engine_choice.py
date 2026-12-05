"""Engine choice by data classification, the live engine flag, and system status.

Rules:
- The ``engine`` flag in the installed checkout (never FACTORY_DATA_ROOT) is the
  live local builder: ``hermes`` or ``strands``. choose_engine honors it.
- When the flag is hermes, hermes is preferred even if a card's allowlist omits
  hermes, as long as the allowlist includes a local builder (hermes or strands)
  or is empty. Strands runs only if the flag is strands, or the allowlist names
  only strands. A paid-only allowlist (agy and/or claude, no local engine) is
  honored so the $0 budget gate can still refuse those engines.
- Class-P never agy.
- When the flag is strands: default strands (when factory-22 is merged and
  strands is not marked broken); fallback hermes, then Claude for class O only (agy is not chosen automatically).
"""
from __future__ import annotations

import os
from typing import List, Optional, Set

import yaml
from factory.flags import REPO_ROOT, get_local_builder


def is_class_p(
    card: str,
    worktree: Optional[str] = None,
    repos_yaml_path: Optional[str] = None,
) -> bool:
    """Return True if card or worktree matches class_p in config/repos.yaml."""
    repos_path = repos_yaml_path or os.path.join(REPO_ROOT, "config", "repos.yaml")
    if not os.path.exists(repos_path):
        return False
    try:
        with open(repos_path, encoding="utf-8") as f:
            cfg = yaml.safe_load(f)
        if not isinstance(cfg, dict):
            return False
        class_p_entries = cfg.get("class_p", {}).get("repos", [])
        for entry in class_p_entries:
            repo_path = os.path.expanduser(entry.get("path", ""))
            repo_name = os.path.basename(repo_path.rstrip("/"))
            # Basename substring of the card id. A short public-library basename would also
            # match factory cards that merely mention that library, which is why that public
            # memory-only library is not listed under class_p (4 Dec 2026). Keep this match
            # for remaining private repos (the personal KB path in config/repos.yaml).
            # Worktree path matching below is unchanged.
            if repo_name and repo_name in card:
                return True
            if worktree:
                wt = os.path.realpath(os.path.expanduser(worktree))
                rp = os.path.realpath(repo_path)
                if wt.startswith(rp) and (len(wt) == len(rp) or wt[len(rp)] == os.sep):
                    return True
        for p in cfg.get("class_p", {}).get("paths", []):
            base_p = os.path.basename(os.path.expanduser(p).rstrip("/"))
            if base_p and base_p in card:
                return True
            if worktree:
                wt = os.path.realpath(os.path.expanduser(worktree))
                xp = os.path.realpath(os.path.expanduser(p))
                if wt.startswith(xp) and (len(wt) == len(xp) or wt[len(xp)] == os.sep):
                    return True
    except Exception:
        pass
    return False


def is_factory_22_merged(merged_cards: Optional[Set[str]]) -> bool:
    """Return True if factory-22 (strands engine fix) is merged."""
    if not merged_cards:
        return False
    for m in merged_cards:
        if m == "factory-22" or m.startswith("factory-22-") or "factory-22" in m:
            return True
    return False


def is_strands_broken(
    jobs_dir: Optional[str] = None,
    state_dir: Optional[str] = None,
    tasks_dir: Optional[str] = None,
) -> bool:
    """Check if strands engine is marked broken via marker files or engine health."""
    candidates = []
    if jobs_dir:
        candidates.append(os.path.join(jobs_dir, "strands.broken"))
    if state_dir:
        candidates.append(os.path.join(state_dir, "strands.broken"))
        candidates.append(os.path.join(state_dir, "engine_health.json"))
    if tasks_dir:
        candidates.append(os.path.join(tasks_dir, "strands.broken"))
    candidates.append(os.path.join(REPO_ROOT, "state", "strands.broken"))
    candidates.append(os.path.join(REPO_ROOT, "state", "engine_health.json"))

    for path in candidates:
        if not os.path.exists(path):
            continue
        if path.endswith(".broken"):
            return True
        if path.endswith("engine_health.json"):
            try:
                import json
                with open(path, encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    strands_info = data.get("strands") or data.get("engines", {}).get("strands", {})
                    if strands_info.get("state") in ("open", "broken"):
                        return True
            except Exception:
                pass
    return False


def _clean_allowlist(allowlist: Optional[List[str]], class_p: bool) -> List[str]:
    if not allowlist:
        return []
    clean = ["agy" if e == "antigravity" else e.lower() for e in allowlist]
    if class_p:
        clean = [e for e in clean if e not in ("agy", "antigravity")]
    return clean


def choose_engine(
    card: str,
    data_class: str = "O",
    allowlist: Optional[List[str]] = None,
    merged_cards: Optional[Set[str]] = None,
    strands_broken: bool = False,
    repos_yaml_path: Optional[str] = None,
    worktree: Optional[str] = None,
    flags_path: Optional[str] = None,
    local_builder: Optional[str] = None,
) -> str:
    """Select the appropriate engine (hermes, strands, agy, or claude) based on constraints.

    ``flags_path`` / ``local_builder`` select the live local builder. When omitted,
    the ``engine`` flag is read from the installed checkout (not FACTORY_DATA_ROOT).
    """
    class_p = data_class.upper() == "P" or is_class_p(card, worktree, repos_yaml_path)
    builder = (local_builder or get_local_builder(flags_path))
    if builder not in ("hermes", "strands"):
        builder = "hermes"
    clean = _clean_allowlist(allowlist, class_p)
    only_strands = bool(clean) and all(e == "strands" for e in clean)

    if builder == "hermes":
        # hermes even if the allowlist omits it, when a local builder is named or
        # the allowlist is empty. Strands only when the allowlist is strands-only.
        # Paid-only allowlists are honored so a $0 cap can refuse agy/claude.
        # Class P never returns agy (stripped above).
        if only_strands:
            return "strands"
        if not clean or any(e in ("hermes", "strands") for e in clean):
            return "hermes"
        return clean[0]

    # engine: strands — today's Strands-first behaviour (factory-22, broken marker).
    f22_merged = is_factory_22_merged(merged_cards)
    if class_p:
        if f22_merged and not strands_broken:
            preference = ["strands", "hermes"]
        else:
            preference = ["hermes", "strands"]
    else:
        if f22_merged and not strands_broken:
            preference = ["strands", "hermes", "claude"]
        else:
            preference = ["hermes", "strands", "claude"]

    if clean:
        for candidate in preference:
            if candidate in clean:
                return candidate
        return clean[0]

    return preference[0]
