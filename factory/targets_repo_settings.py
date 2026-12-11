"""Ensure GitHub "Automatically delete head branches" is on for factory target repos.

CLI: ``python -m factory.targets_repo_settings ensure [--slug X | --default] [--apply]``.

For each slug (default: every slug in config/targets.yaml plus every distinct repo named in a
``Repo:`` line of ``tasks/*.md`` when ``--tasks-dir`` is given):
1. Read once: ``gh api repos/<slug> --jq '{delete_branch_on_merge, admin: .permissions.admin, owner: .owner.login}'``.
2. If ``delete_branch_on_merge`` is already true: do nothing (idempotent).
3. Ownership guard: act only if ``permissions.admin`` is true AND ``owner.login`` is
   ``jaingxyz`` (case-insensitive). Otherwise skip and log the reason.
4. Turn on: ``gh api -X PATCH repos/<slug> -f delete_branch_on_merge=true`` (only that field).
   Afterwards read back to confirm it is true.
5. Log every decision (changed, already on, skipped + reason, error) to the jobs log
   (``jobs/target-repo-settings.jsonl``) with timestamp, slug, before/after value.

Best-effort: gh missing, not authenticated, network error, or unparsable JSON means skip,
log once, exit 0 for callers in the job/merge path. Dry-run by default: without ``--apply``
no PATCH is sent.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import yaml

CONFIG_PATH = Path(__file__).resolve().parent.parent / "config" / "targets.yaml"
OWNER_ALLOWLIST = "jaingxyz"
DEFAULT_LOG = os.path.join("jobs", "target-repo-settings.jsonl")
SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}$")

Run = Callable[[List[str], Optional[str]], "tuple[int, str, str]"]


def default_run(cmd: List[str], cwd: Optional[str] = None, timeout: int = 60) -> "tuple[int, str, str]":
    env = dict(os.environ, GH_PROMPT_DISABLED="1", GIT_TERMINAL_PROMPT="0")
    try:
        p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, check=False, timeout=timeout, env=env)
        return p.returncode, p.stdout or "", p.stderr or ""
    except subprocess.TimeoutExpired:
        return 124, "", f"{cmd[0]}: timed out"
    except OSError as e:
        return 127, "", f"{cmd[0]}: {e}"


def _real_gh(args: List[str], cwd: Optional[str]) -> "tuple[int, str, str]":
    return default_run(["gh", *args], cwd)


def _log(log_path: str, entry: Dict[str, Any]) -> None:
    try:
        os.makedirs(os.path.dirname(log_path), exist_ok=True)
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry) + "\n")
    except OSError:
        pass


def ensure_slug(slug: str, *, apply: bool = False, run: Run = _real_gh,
                log_path: str = DEFAULT_LOG, owner_allowlist: str = OWNER_ALLOWLIST) -> Dict[str, Any]:
    """Ensure delete_branch_on_merge=true for one slug. Returns a decision record."""
    rec: Dict[str, Any] = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "slug": slug,
                          "before": None, "after": None, "decision": "skipped", "reason": ""}
    if not isinstance(slug, str) or not SLUG_RE.match(slug) or ".." in slug:
        rec["reason"] = "invalid slug (expected owner/name)"
        _log(log_path, rec)
        return rec
    rc, out, err = run(["api", f"repos/{slug}", "--jq",
                        "{delete_branch_on_merge, admin: .permissions.admin, owner: .owner.login}"], None)
    if rc != 0:
        rec["reason"] = f"gh read failed rc={rc}: {(err or out).strip()[:200]}"
        _log(log_path, rec)
        return rec
    try:
        info = json.loads(out)
    except ValueError:
        rec["reason"] = "gh read returned unparsable JSON"
        _log(log_path, rec)
        return rec
    if not isinstance(info, dict):
        rec["reason"] = "gh read returned non-object JSON"
        _log(log_path, rec)
        return rec
    rec["before"] = info.get("delete_branch_on_merge")
    admin = info.get("admin")
    owner = info.get("owner")
    if rec["before"] is True:
        rec["decision"] = "already_on"
        rec["reason"] = "delete_branch_on_merge already true"
        _log(log_path, rec)
        return rec
    if admin is not True:
        rec["reason"] = "not an admin of the repo (permissions.admin is not true)"
        _log(log_path, rec)
        return rec
    if not isinstance(owner, str) or owner.lower() != owner_allowlist.lower():
        rec["reason"] = f"owner {owner!r} is not allowed (expected {owner_allowlist!r})"
        _log(log_path, rec)
        return rec
    if not apply:
        rec["decision"] = "would_change"
        rec["reason"] = "dry-run (no --apply); would PATCH delete_branch_on_merge=true"
        _log(log_path, rec)
        return rec
    rc, out, err = run(["api", "-X", "PATCH", f"repos/{slug}", "-f", "delete_branch_on_merge=true"], None)
    if rc != 0:
        rec["reason"] = f"PATCH failed rc={rc}: {(err or out).strip()[:200]}"
        _log(log_path, rec)
        return rec
    rc, out, err = run(["api", f"repos/{slug}", "--jq", ".delete_branch_on_merge"], None)
    after = None
    if rc == 0:
        try:
            after = json.loads(out.strip() or "null")
        except ValueError:
            after = None
    rec["after"] = after
    if after is True:
        rec["decision"] = "changed"
        rec["reason"] = "delete_branch_on_merge turned on"
    else:
        rec["decision"] = "error"
        rec["reason"] = "post-PATCH read-back did not confirm delete_branch_on_merge=true"
    _log(log_path, rec)
    return rec


def slugs_from_targets_yaml(config_path: Path = CONFIG_PATH) -> List[str]:
    try:
        with open(config_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh) or {}
    except (OSError, yaml.YAMLError):
        return []
    targets = data.get("targets") if isinstance(data, dict) else None
    out = []
    for entry in (targets if isinstance(targets, dict) else {}).values():
        gh = entry.get("gh") if isinstance(entry, dict) else None
        if isinstance(gh, str) and gh.strip():
            out.append(gh.strip())
    return out


def slugs_from_tasks(tasks_dir: str, config_path: Path = CONFIG_PATH,
                     log_path: Optional[str] = None) -> List[str]:
    """Distinct gh slugs named in Repo: lines of tasks/*.md; unresolvable values skipped+logged."""
    from factory.targets import resolve, UnknownTargetError
    slugs: List[str] = []
    seen = set()
    try:
        names = os.listdir(tasks_dir)
    except OSError:
        return []
    for name in sorted(names):
        if not name.endswith(".md"):
            continue
        try:
            with open(os.path.join(tasks_dir, name), encoding="utf-8", errors="replace") as fh:
                text = fh.read()
        except OSError:
            continue
        m = re.search(r"^Repo:\s+([A-Za-z0-9_./-]+)", text, re.M)
        if not m:
            continue
        value = m.group(1).rstrip(".")
        try:
            target = resolve(value, card=name[:-3], config_path=config_path)
        except UnknownTargetError as e:
            if log_path:
                _log(log_path, {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "slug": None,
                                "before": None, "after": None, "decision": "skipped",
                                "reason": f"unresolvable Repo: value {value!r} in {name}: {e}"})
            continue
        except Exception as e:  # unreadable config etc.: skip and log
            if log_path:
                _log(log_path, {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "slug": None,
                                "before": None, "after": None, "decision": "skipped",
                                "reason": f"unresolvable Repo: value {value!r} in {name}: {e}"})
            continue
        if target.gh not in seen:
            seen.add(target.gh)
            slugs.append(target.gh)
    return slugs


def collect_slugs(config_path: Path = CONFIG_PATH, tasks_dir: Optional[str] = None,
                  log_path: Optional[str] = None) -> List[str]:
    seen = set()
    out: List[str] = []
    for slug in slugs_from_targets_yaml(config_path):
        if slug not in seen:
            seen.add(slug)
            out.append(slug)
    if tasks_dir:
        for slug in slugs_from_tasks(tasks_dir, config_path, log_path=log_path):
            if slug not in seen:
                seen.add(slug)
                out.append(slug)
    return out


def default_slug(config_path: Path = CONFIG_PATH) -> Optional[str]:
    """The default target's gh slug, or None if the default is unreadable."""
    try:
        with open(config_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh) or {}
        default = data.get("default")
        entry = (data.get("targets") or {}).get(default)
        if isinstance(entry, dict) and isinstance(entry.get("gh"), str) and entry["gh"].strip():
            return entry["gh"].strip()
    except (OSError, ValueError, AttributeError, yaml.YAMLError):
        pass
    return None


def ensure_all(slugs: List[str], *, apply: bool = False, run: Run = _real_gh,
               log_path: str = DEFAULT_LOG) -> List[Dict[str, Any]]:
    return [ensure_slug(s, apply=apply, run=run, log_path=log_path) for s in slugs]


def ensure_target_repo_settings(jobs_dir: str, tasks_dir: Optional[str] = None,
                                config_path: Path = CONFIG_PATH, run: Run = _real_gh) -> List[Dict[str, Any]]:
    """Weekly-pass entry point: collect slugs from targets.yaml + Repo: lines, apply the setting.

    Always applies (this is not pruning; it deletes nothing). Never raises.
    """
    try:
        log_path = os.path.join(jobs_dir, "target-repo-settings.jsonl")
        slugs = collect_slugs(config_path, tasks_dir, log_path=log_path)
        return ensure_all(slugs, apply=True, run=run, log_path=log_path)
    except Exception:
        return []


def main(argv: Optional[List[str]] = None, run: Run = _real_gh) -> int:
    parser = argparse.ArgumentParser(prog="python -m factory.targets_repo_settings")
    sub = parser.add_subparsers(dest="cmd", required=True)
    en = sub.add_parser("ensure", help="ensure delete_branch_on_merge=true")
    which = en.add_mutually_exclusive_group()
    which.add_argument("--slug", action="append", help="slug to check (repeatable); default: all targets")
    which.add_argument("--default", action="store_true", help="check only the default target's gh slug")
    en.add_argument("--apply", action="store_true", help="actually PATCH (default dry-run)")
    en.add_argument("--config", type=Path, default=CONFIG_PATH)
    en.add_argument("--tasks-dir", default=None, help="also collect slugs from Repo: lines in tasks/*.md")
    en.add_argument("--jobs-dir", default="jobs", help="jobs dir for the log (default: jobs)")
    args = parser.parse_args(argv)
    log_path = os.path.join(args.jobs_dir, "target-repo-settings.jsonl")
    try:
        if args.slug:
            slugs = list(dict.fromkeys(args.slug))
        elif args.default:
            slug = default_slug(args.config)
            slugs = [slug] if slug else []
        else:
            slugs = collect_slugs(args.config, args.tasks_dir, log_path=log_path)
        recs = ensure_all(slugs, apply=args.apply, run=run, log_path=log_path)
        for r in recs:
            print(f"{r['slug']}: {r['decision']} ({r['reason']})")
    except Exception as e:
        print(f"targets-repo-settings: skipped ({e})", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
