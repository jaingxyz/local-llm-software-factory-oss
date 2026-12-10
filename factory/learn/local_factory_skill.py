"""Default local-factory skill: install, versioned promote, metrics gate, rollback.

A fresh factory gets ``ops/hermes/skills/local-factory`` installed next to the
factory-builder profile (``python -m factory.runner.hermes_builder install``).
The skill follows the Agent Skills layout (``SKILL.md`` plus ``references/`` and
``scripts/``) and is versioned (``versions/vN/`` is a complete snapshot of
``SKILL.md`` and those bundled dirs, plus a ``CURRENT`` manifest pointer;
a ``current`` symlink is not used, because macOS volumes are often case-insensitive). After
cards finish, the learning loop may draft a candidate ``vN+1`` that edits only
the Learned section; the Core rules section is protected and a core change is
rejected.

Auto-promotion requires all of:

1. lint / structural tests (protected core unchanged, required sections present,
   no class-P markers),
2. a Claude review on the existing $0 path (``hermes-cron-claude-native`` /
   ``hermes-cron-claude-tokenfile-fallback``),
3. a metrics gate: over the next ``K`` cards (default 3) run with the candidate,
   first-round approval rate and rounds per card are no worse than the current
   version. Per-round coder/reviewer model and version fields are used when
   present (factory-128) and skipped safely when absent.

Rollback: ``python -m factory.learn.local_factory_skill rollback [vN]``, plus
automatic rollback if metrics regress after promotion. Every promotion and
rollback is logged. The last ``KEEP_VERSIONS`` promoted versions are kept, and
the previous version is never deleted.

Flag ``local_factory_skill_promote`` (``off``|``on``) in
``config/factory-flags.yaml`` defaults to ``on``. ``off`` is the feature
rollback: draft, canary, promote and auto-rollback become no-ops. Install of
the packaged v1 skill still runs from the factory-builder profile hook.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from factory.flags import REPO_ROOT, get_flag
from factory.learn.skills_promote import CLAUDE_ROUTES, scan_class_p

FLAG_NAME = "local_factory_skill_promote"
MODES = ("off", "on")
SKILL_NAME = "local-factory"
CORE_HEADING = "## Core rules (protected)"
LEARNED_HEADING = "## Learned"
BUNDLE_DIR_NAMES = ("references", "scripts", "assets")
ALLOWED_FRONTMATTER = (
    "name", "description", "license", "allowed-tools", "metadata", "compatibility",
)
CANARY_K = 3
KEEP_VERSIONS = 5
OPTIONAL_FLAG_KEYS = (
    "auto_planning",
    "card_planning",
    "card_auto_plan",
    "card_auto_split",
    "factory_card_planning",
)
REPO_SKILL_ROOT = Path(REPO_ROOT) / "ops" / "hermes" / "skills" / SKILL_NAME
_STATUS_NAME = re.compile(r"^(?P<card>.+)\.r(?P<round>\d+)\.status$")
_VERDICT_RE = re.compile(r"(?<!\w)verdict=(\S+(?: REQUESTED)?)")
_KV_RE = re.compile(r"(\w+)=(\S+)")
_VERSION_RE = re.compile(r"^v(\d+)$")

ReviewFn = Callable[[str], str]


# ── flag + paths ──────────────────────────────────────────────────────

def promote_mode(flags_path: Optional[str] = None) -> str:
    """Return ``on`` or ``off``. Missing key or file => ``on`` (the shipped default)."""
    return get_flag(FLAG_NAME, default="on", path=flags_path, allowed=MODES)


def _hermes_home(home: Optional[str] = None) -> Path:
    override = os.environ.get("HERMES_HOME") if home is None else None
    root = Path(override) if override else (Path(home) if home else Path(os.path.expanduser("~")))
    # If HERMES_HOME / home points at the factory-builder profile, walk up to ~/.hermes.
    if root.name == "factory-builder" and root.parent.name == "profiles":
        root = root.parent.parent
    if root.name == ".hermes":
        return root
    return root / ".hermes"


def skill_home(home: Optional[str] = None, root: Optional[Path] = None) -> Path:
    env = os.environ.get("LOCAL_FACTORY_SKILL_HOME")
    if env and root is None and home is None:
        return Path(env)
    if root is not None:
        return Path(root)
    return _hermes_home(home) / "skills" / SKILL_NAME


def profile_skill_home(home: Optional[str] = None) -> Path:
    return _hermes_home(home) / "profiles" / "factory-builder" / "skills" / SKILL_NAME


def state_dir(state: Optional[Path] = None) -> Path:
    if state is not None:
        return Path(state)
    env = os.environ.get("FACTORY_LEARN_STATE_DIR")
    if env:
        return Path(env) / "local-factory-skill"
    data = os.environ.get("FACTORY_DATA_ROOT") or REPO_ROOT
    return Path(data) / "state" / "learn" / "local-factory-skill"


def log_path(state: Optional[Path] = None) -> Path:
    return state_dir(state) / "log.jsonl"


def canary_path(state: Optional[Path] = None) -> Path:
    return state_dir(state) / "canary.json"


# ── skill text helpers ────────────────────────────────────────────────

def read_current_name(root: Path) -> str:
    # Manifest only (not a "current" symlink): macOS volumes are often
    # case-insensitive, so CURRENT and current would collide.
    p = root / "CURRENT"
    if p.is_file():
        return p.read_text(encoding="utf-8").strip()
    return ""


def version_num(name: str) -> int:
    m = _VERSION_RE.match(name or "")
    if not m:
        raise ValueError(f"invalid skill version: {name!r}")
    return int(m.group(1))


def version_name(n: int) -> str:
    return f"v{n}"


def existing_versions(root: Path) -> List[str]:
    vdir = root / "versions"
    if not vdir.is_dir():
        return []
    names = [p.name for p in vdir.iterdir() if p.is_dir() and _VERSION_RE.match(p.name)]
    return sorted(names, key=version_num)


def next_version_name(root: Path) -> str:
    """Highest versions/vN on disk plus one, so a rollback cannot be overwritten."""
    names = existing_versions(root)
    if names:
        return version_name(version_num(names[-1]) + 1)
    current = read_current_name(root)
    return version_name((version_num(current) if current else 0) + 1)


def skill_roots(home: Optional[str] = None, root: Optional[Path] = None) -> List[Path]:
    """The default skill dir and the factory-builder profile copy, when they differ."""
    primary = Path(root) if root is not None else skill_home(home)
    roots = [primary]
    try:
        prof = profile_skill_home(home)
        if prof.resolve() != primary.resolve():
            roots.append(prof)
    except OSError:
        pass
    return roots


def split_sections(text: str) -> Tuple[str, str, str]:
    """Return (prefix_through_core_heading, core_body, learned_and_after).

    *core_body* is the text after ``CORE_HEADING`` and before ``LEARNED_HEADING``.
    """
    if CORE_HEADING not in text or LEARNED_HEADING not in text:
        raise ValueError("skill is missing the protected Core rules or Learned section")
    pre, rest = text.split(CORE_HEADING, 1)
    core, learned = rest.split(LEARNED_HEADING, 1)
    return pre + CORE_HEADING, core, LEARNED_HEADING + learned


def core_hash(text: str) -> str:
    _, core, _ = split_sections(text)
    return hashlib.sha256(core.encode("utf-8")).hexdigest()


def replace_learned(text: str, learned_body: str) -> str:
    pre, core, _ = split_sections(text)
    body = learned_body if learned_body.endswith("\n") else learned_body + "\n"
    if not body.startswith(LEARNED_HEADING):
        body = LEARNED_HEADING + "\n\n" + body.lstrip("\n")
    return pre + core + body


def skill_text(root: Path, version: Optional[str] = None) -> str:
    ver = version or read_current_name(root)
    p = root / "versions" / ver / "SKILL.md"
    if p.is_file():
        return p.read_text(encoding="utf-8")
    top = root / "SKILL.md"
    if top.is_file():
        return top.read_text(encoding="utf-8")
    raise FileNotFoundError(f"no SKILL.md at {p}")


# ── logging ───────────────────────────────────────────────────────────

def _log(event: str, state: Optional[Path] = None, **fields: Any) -> None:
    row = {"event": event, "ts": time.time(), **fields}
    path = log_path(state)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row) + "\n")
    except OSError:
        pass


def read_log(state: Optional[Path] = None) -> List[Dict[str, Any]]:
    path = log_path(state)
    rows: List[Dict[str, Any]] = []
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    except OSError:
        pass
    return rows


def _load_canary(state: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    path = canary_path(state)
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _save_canary(data: Optional[Dict[str, Any]], state: Optional[Path] = None) -> None:
    path = canary_path(state)
    if data is None:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


# ── install ───────────────────────────────────────────────────────────

def _flag_str(value: Any) -> str:
    if value is True:
        return "on"
    if value is False:
        return "off"
    return str(value)


def optional_settings(flags: Optional[Dict[str, Any]] = None,
                      flags_path: Optional[str] = None) -> Dict[str, Optional[str]]:
    """Read optional unmerged-feature flags. Missing keys are present as None
    (skipped safely). Never invents keys and never writes the flags file."""
    data: Dict[str, Any] = dict(flags or {})
    if flags_path:
        try:
            import yaml
            loaded = yaml.safe_load(Path(flags_path).read_text(encoding="utf-8")) or {}
            if isinstance(loaded, dict):
                data = {**loaded, **data}
        except (OSError, ValueError):
            pass
    out = {k: (None if k not in data else _flag_str(data[k])) for k in OPTIONAL_FLAG_KEYS}
    mid = os.environ.get("FACTORY_MODEL_ID")
    mctx = os.environ.get("FACTORY_MODEL_CONTEXT")
    out["FACTORY_MODEL_ID"] = mid if mid else None
    out["FACTORY_MODEL_CONTEXT"] = mctx if mctx else None
    return out


def _backup_file(src: Path, backup_dir: Path, stamp: str, out=None) -> Optional[Path]:
    if not src.exists():
        return None
    backup_dir.mkdir(parents=True, exist_ok=True)
    dest = backup_dir / f"{src.name}.bak-before-local-factory-{stamp}"
    # keep path uniqueness when backing up several SKILL.md copies
    if dest.exists() or src.parent.name.startswith("v"):
        dest = backup_dir / f"{src.parent.name}-{src.name}.bak-before-local-factory-{stamp}"
    shutil.copy2(src, dest)
    if out:
        print(f"backup {src} -> {dest}", file=out)
    return dest


def _write_tree(dest: Path, src: Path, backup_dir: Path, stamp: str,
                dry_run: bool, out=None) -> int:
    """Copy the repo skill tree into *dest*. Identical files are left alone.
    Returns the number of files written (0 means up to date)."""
    written = 0
    for path in sorted(src.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(src)
        target = dest / rel
        text = path.read_text(encoding="utf-8")
        if target.is_file() and target.read_text(encoding="utf-8") == text:
            continue
        # During a canary, CURRENT stays on the baseline while SKILL.md holds the
        # candidate. Do not revert that trial to the packaged current skill.
        if rel == Path("SKILL.md") and _trial_version(dest):
            if out:
                print(f"local-factory skill: leaving canary SKILL.md in place at {dest}", file=out)
            continue
        if out:
            print(f"{'dry-run: ' if dry_run else ''}write {target}", file=out)
        if dry_run:
            written += 1
            continue
        if target.exists():
            _backup_file(target, backup_dir, stamp, out=out)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(target.suffix + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, target)
        try:
            shutil.copystat(path, target)
        except OSError:
            pass
        written += 1
    # pointer files
    current = (src / "CURRENT").read_text(encoding="utf-8").strip() if (src / "CURRENT").is_file() else "v1"
    if not dry_run:
        _point_current(dest, current, backup_dir, stamp, out=out)
        if not _trial_version(dest):
            _refresh_loaded_skill(dest, current)
    return written


def _point_current(dest: Path, version: str, backup_dir: Path, stamp: str, out=None) -> None:
    cur = dest / "CURRENT"
    new = version + "\n"
    if cur.is_file() and cur.read_text(encoding="utf-8") != new:
        _backup_file(cur, backup_dir, stamp, out=out)
    cur.write_text(new, encoding="utf-8")


def _trial_version(dest: Path) -> Optional[str]:
    """If SKILL.md matches a versions/vN other than CURRENT, a canary is loaded."""
    current = read_current_name(dest)
    loaded = dest / "SKILL.md"
    vdir = dest / "versions"
    if not loaded.is_file() or not vdir.is_dir():
        return None
    text = loaded.read_text(encoding="utf-8")
    for p in vdir.glob("v*/SKILL.md"):
        try:
            if p.read_text(encoding="utf-8") == text and p.parent.name != current:
                return p.parent.name
        except OSError:
            continue
    return None


def _refresh_loaded_skill(dest: Path, version: str,
                          backup_dir: Optional[Path] = None,
                          stamp: Optional[str] = None) -> None:
    vroot = dest / "versions" / version
    src = vroot / "SKILL.md"
    loaded = dest / "SKILL.md"
    if src.is_file():
        loaded.write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
    for name in BUNDLE_DIR_NAMES:
        src_dir = vroot / name
        if src_dir.is_dir():
            _sync_bundle_dir(src_dir, dest / name, backup_dir=backup_dir, stamp=stamp)


def install(home: Optional[str] = None, dry_run: bool = False, now: Optional[str] = None,
            out=None, src: Optional[Path] = None, flags_path: Optional[str] = None) -> int:
    """Install (or refresh) the local-factory skill into ``~/.hermes/skills``
    and the factory-builder profile skills dir. Never touches
    ``~/.hermes/config.yaml``. Idempotent. Optional unmerged-feature flags are
    read and reported, never invented."""
    out = out or sys.stdout
    source = Path(src) if src else REPO_SKILL_ROOT
    if not (source / "versions").is_dir() and not (source / "SKILL.md").is_file():
        print(f"local-factory skill: skipped (no packaged skill at {source})", file=out)
        return 0
    stamp = now or time.strftime("%Y%m%d-%H%M%S")
    hh = _hermes_home(home)
    backup_dir = hh / "backups"
    user_cfg = hh / "config.yaml"
    existed_cfg = user_cfg.exists()
    cfg_mtime = user_cfg.stat().st_mtime if existed_cfg else None
    optional = optional_settings(flags_path=flags_path)
    for key, value in optional.items():
        if value is None:
            print(f"optional setting {key}: absent, skipped", file=out)
        else:
            print(f"optional setting {key}: present ({value}), left as-is", file=out)
    wrote = 0
    for dest in (skill_home(home), profile_skill_home(home)):
        # An already-promoted tree (CURRENT ahead of packaged v1) is left alone
        # except for filling in a missing packaged version.
        if dest.is_dir() and (dest / "CURRENT").is_file():
            # A canary keeps CURRENT on the baseline while SKILL.md holds the
            # trial. Do not let a newer packaged baseline overwrite that trial
            # (or its versions/vN snapshot).
            trial = _trial_version(dest)
            if trial:
                print(f"local-factory skill: canary {trial} in progress at {dest}, not overwritten", file=out)
                continue
            try:
                live = version_num(read_current_name(dest))
                packaged = version_num(read_current_name(source)) if (source / "CURRENT").is_file() else 1
                if live > packaged:
                    print(f"local-factory skill: {dest} already at {read_current_name(dest)}, not downgraded", file=out)
                    continue
                # If the dest already has this packaged version number with
                # different content (a live auto-promote used the same vN),
                # do not overwrite the Learned snapshot.
                pname = read_current_name(source) if (source / "CURRENT").is_file() else "v1"
                dest_snap = dest / "versions" / pname / "SKILL.md"
                src_snap = source / "versions" / pname / "SKILL.md"
                if dest_snap.is_file() and src_snap.is_file() and dest_snap.read_text(encoding="utf-8") != src_snap.read_text(encoding="utf-8"):
                    print(
                        f"local-factory skill: {dest} already has {pname} with different content, "
                        "not overwritten (rollback or rebase Learned onto the new baseline)",
                        file=out,
                    )
                    continue
            except ValueError:
                pass
        wrote += _write_tree(dest, source, backup_dir, stamp, dry_run, out=out)
    if wrote == 0:
        print(f"local-factory skill up to date: {skill_home(home)}", file=out)
    if user_cfg.exists() and not existed_cfg:
        print(f"refusing: install created {user_cfg}", file=out)
        return 2
    if existed_cfg and user_cfg.stat().st_mtime != cfg_mtime:
        print(f"refusing: install modified {user_cfg}", file=out)
        return 2
    return 0


# ── lint / draft / review ─────────────────────────────────────────────

def _frontmatter_errors(text: str) -> List[str]:
    """Reject Agent Skills frontmatter that skill-creator would not accept."""
    errors: List[str] = []
    if not text.startswith("---"):
        return ["No YAML frontmatter found"]
    match = re.match(r"^---\n(.*?)\n---", text, re.DOTALL)
    if not match:
        return ["Invalid frontmatter format"]
    try:
        import yaml
        frontmatter = yaml.safe_load(match.group(1))
    except Exception as e:  # yaml missing or invalid
        return [f"Invalid YAML in frontmatter: {e}"]
    if not isinstance(frontmatter, dict):
        return ["Frontmatter must be a YAML dictionary"]
    unexpected = set(frontmatter.keys()) - set(ALLOWED_FRONTMATTER)
    if unexpected:
        errors.append(
            "Unexpected key(s) in SKILL.md frontmatter: "
            + ", ".join(sorted(unexpected))
        )
    if frontmatter.get("name") != SKILL_NAME:
        errors.append("frontmatter name must be local-factory")
    desc = frontmatter.get("description", "")
    if not isinstance(desc, str) or not desc.strip():
        errors.append("frontmatter description must be a non-empty string")
    elif "<" in desc or ">" in desc:
        errors.append("frontmatter description cannot contain angle brackets")
    return errors


def lint_candidate(current_text: str, candidate_text: str) -> List[str]:
    errors: List[str] = []
    try:
        split_sections(candidate_text)
    except ValueError as e:
        return [str(e)]
    if core_hash(current_text) != core_hash(candidate_text):
        errors.append("protected Core rules section changed")
    pre_cur, _, _ = split_sections(current_text)
    pre_cand, _, _ = split_sections(candidate_text)
    if pre_cur != pre_cand:
        errors.append("only the Learned section may change")
    if "name: local-factory" not in candidate_text:
        errors.append("frontmatter is missing name: local-factory")
    fm_err = _frontmatter_errors(candidate_text)
    errors.extend(fm_err)
    hits = scan_class_p(candidate_text)
    if hits:
        errors.append("class-P markers in candidate")
    _, _, learned = split_sections(candidate_text)
    if not learned.strip():
        errors.append("Learned section is empty")
    return errors


def draft_candidate(current_text: str, learned_body: str) -> str:
    """Build vN+1 text. Raises ValueError if the learned body would alter core."""
    text = replace_learned(current_text, learned_body)
    errors = lint_candidate(current_text, text)
    # empty learned is allowed only as a no-op draft signal; callers should skip
    errors = [e for e in errors if e != "Learned section is empty"]
    if errors:
        raise ValueError("; ".join(errors))
    return text


def default_review(candidate_text: str) -> str:
    """Used in tests and as a fail-closed fallback. Never auto-approves."""
    return "CHANGES REQUESTED"


def production_review(candidate_text: str) -> str:
    """Claude review on the same $0 path factory-job.sh uses.

    Tries ``hermes-cron-claude-native``, then
    ``hermes-cron-claude-tokenfile-fallback``. When
    ``FACTORY_CLAUDE_AUTH=tokenfile`` and the token file is present, that
    order is reversed. Returns the VERDICT line
    (APPROVE / CHANGES REQUESTED). Never auto-approves on failure.
    Skipped under pytest (tests inject ``review_fn``).
    """
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return default_review(candidate_text)
    claude = shutil.which("claude") or os.path.expanduser("~/.local/bin/claude")
    if not claude or not os.path.isfile(claude):
        return "CHANGES REQUESTED"
    prompt = (
        "READ-ONLY review of a local-factory skill candidate. The Core rules "
        "(protected) section must be unchanged; only the Learned section may "
        "change. Do not edit files. Produce findings with severity "
        "BLOCKING/MAJOR/MINOR, and a final line exactly VERDICT: APPROVE or "
        "VERDICT: CHANGES REQUESTED (only BLOCKING/MAJOR => CHANGES REQUESTED).\n\n"
        "--- SKILL.md ---\n" + candidate_text
    )
    env = os.environ.copy()
    env["PATH"] = os.path.expanduser("~/.local/bin") + ":" + env.get("PATH", "")

    def _run(extra_env: Optional[dict] = None) -> Tuple[int, str]:
        e = dict(env)
        if extra_env:
            e.update(extra_env)
        try:
            cp = subprocess.run(
                [claude, "-p", prompt, "--setting-sources", "user",
                 "--strict-mcp-config", "--output-format", "text"],
                env=e, capture_output=True, text=True, timeout=600,
            )
            return cp.returncode, (cp.stdout or "") + "\n" + (cp.stderr or "")
        except (OSError, subprocess.SubprocessError) as exc:
            return 1, type(exc).__name__

    token_path = os.path.expanduser("~/.hermes/secrets/claude-token")
    try:
        token = "".join(Path(token_path).read_text(encoding="utf-8").split())
    except OSError:
        token = ""
    prefer_token = os.environ.get("FACTORY_CLAUDE_AUTH", "").strip() == "tokenfile" and bool(token)
    if prefer_token:
        rc, text = _run({"CLAUDE_CODE_OAUTH_TOKEN": token})
        if rc != 0 or "VERDICT:" not in text.upper():
            rc, text = _run()
    else:
        rc, text = _run()
        if rc != 0 or "VERDICT:" not in text.upper():
            if token:
                rc, text = _run({"CLAUDE_CODE_OAUTH_TOKEN": token})
    m = re.search(r"VERDICT[*_ ]*:?[*_ ]*(APPROVE|CHANGES REQUESTED)", text or "", re.I)
    return (m.group(1).upper() if m else "CHANGES REQUESTED")


def claude_review_ok(verdict: str) -> bool:
    return (verdict or "").strip().upper().endswith("APPROVE") and "CHANGES REQUESTED" not in (verdict or "").upper()


# ── metrics ───────────────────────────────────────────────────────────

def parse_status_line(line: str) -> Dict[str, str]:
    fields = {k: v for k, v in _KV_RE.findall(line or "")}
    m = _VERDICT_RE.search(line or "")
    if m:
        fields["verdict"] = m.group(1)
    return fields


def load_round_records(jobs_dir: Path) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    if not jobs_dir.is_dir():
        return rows
    for path in sorted(jobs_dir.glob("*.r*.status")):
        m = _STATUS_NAME.match(path.name)
        if not m:
            continue
        try:
            line = path.read_text(encoding="utf-8", errors="replace").splitlines()[0].strip()
        except OSError:
            continue
        if not line or line.startswith("running"):
            continue
        fields = parse_status_line(line)
        rows.append({
            "card": m.group("card"),
            "round": int(m.group("round")),
            "verdict": fields.get("verdict", ""),
            "engine": fields.get("engine", ""),
            "tests": fields.get("tests", ""),
            "review_route": fields.get("review_route", ""),
            "coder_model": fields.get("coder_model") or fields.get("coder_model_id") or "",
            "coder_model_version": fields.get("coder_model_version", ""),
            "reviewer_model": fields.get("reviewer_model") or "",
            "reviewer_model_version": fields.get("reviewer_model_version", ""),
            "mtime": path.stat().st_mtime,
            "path": str(path),
        })
    rows.sort(key=lambda r: (r["mtime"], r["card"], r["round"]))
    return rows


def card_is_terminal(records: List[Dict[str, Any]], card: str,
                     jobs_dir: Optional[Path] = None) -> bool:
    """True when this card has a finished outcome, not merely a first-round status.

    Terminal: verdict APPROVE, an aborted status, or a sibling ``.failed`` /
    ``.merged`` / ``.done`` marker. A mid-card CHANGES REQUESTED is not terminal.
    """
    if jobs_dir is not None:
        parent = Path(jobs_dir)
        tasks = parent.parent / "tasks" if parent.name == "jobs" else None
        for suffix in (".merged",):
            if (parent / f"{card}{suffix}").exists():
                return True
        if tasks is not None:
            for suffix in (".failed", ".done"):
                if (tasks / f"{card}{suffix}").exists():
                    return True
    rs = [r for r in records if r.get("card") == card]
    if not rs:
        return False
    last = max(rs, key=lambda x: x["round"])
    verdict = (last.get("verdict") or "").upper()
    if verdict == "APPROVE":
        return True
    # The status filename is recorded; the first line may also start with aborted
    try:
        line = Path(last["path"]).read_text(encoding="utf-8", errors="replace").splitlines()[0]
    except (OSError, KeyError):
        line = ""
    if line.startswith("aborted"):
        if "oom-resumable" in line or "kanban-double-start" in line:
            return False
        return True
    return False


def _same_model_cohort(records: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """If any record names a coder_model, compare only records that share a
    model id. Records with no model field are kept when *all* lack it."""
    named = [r for r in records if r.get("coder_model")]
    if not named:
        return records
    # majority model among named records
    counts: Dict[str, int] = {}
    for r in named:
        counts[r["coder_model"]] = counts.get(r["coder_model"], 0) + 1
    model = sorted(counts, key=lambda k: (-counts[k], k))[0]
    return [r for r in records if r.get("coder_model") in ("", model)]


def metrics_for_cards(records: List[Dict[str, Any]], cards: List[str]) -> Dict[str, Any]:
    by_card: Dict[str, List[Dict[str, Any]]] = {}
    wanted = set(cards)
    for r in _same_model_cohort(records):
        if r["card"] in wanted:
            by_card.setdefault(r["card"], []).append(r)
    first_ok = 0
    rounds = []
    used = []
    for card, rs in by_card.items():
        rs = sorted(rs, key=lambda x: x["round"])
        r1 = next((x for x in rs if x["round"] == 1), None)
        if r1 and r1.get("verdict") == "APPROVE":
            first_ok += 1
        if rs:
            rounds.append(max(x["round"] for x in rs))
            used.append(card)
    n = len(used)
    return {
        "n": n,
        "cards": used,
        "first_round_approve_rate": (first_ok / n) if n else 0.0,
        "rounds_per_card": (sum(rounds) / n) if n else 0.0,
    }


def metrics_no_worse(candidate: Dict[str, Any], baseline: Dict[str, Any],
                     k: int = CANARY_K) -> Tuple[bool, str]:
    if candidate.get("n", 0) < k or baseline.get("n", 0) < k:
        return False, "insufficient samples"
    if candidate["first_round_approve_rate"] < baseline["first_round_approve_rate"]:
        return False, (
            f"first-round approval {candidate['first_round_approve_rate']:.2f} "
            f"< baseline {baseline['first_round_approve_rate']:.2f}"
        )
    if candidate["rounds_per_card"] > baseline["rounds_per_card"]:
        return False, (
            f"rounds per card {candidate['rounds_per_card']:.2f} "
            f"> baseline {baseline['rounds_per_card']:.2f}"
        )
    return True, "no worse than current"


# ── version writes ────────────────────────────────────────────────────

def _sync_bundle_dir(src_dir: Path, dest_dir: Path, backup_dir: Optional[Path] = None,
                     stamp: Optional[str] = None, out=None) -> None:
    """Make *dest_dir* match *src_dir*. Identical files are left alone; extras
    in the destination are backed up and removed."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    wanted = set()
    for path in sorted(src_dir.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(src_dir)
        wanted.add(rel)
        target = dest_dir / rel
        data = path.read_bytes()
        if target.is_file() and target.read_bytes() == data:
            continue
        if target.exists() and backup_dir is not None:
            _backup_file(target, backup_dir, stamp or time.strftime("%Y%m%d-%H%M%S"), out=out)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(target.suffix + ".tmp")
        tmp.write_bytes(data)
        os.replace(tmp, target)
        try:
            shutil.copystat(path, target)
        except OSError:
            pass
    if dest_dir.is_dir():
        for path in sorted(dest_dir.rglob("*"), reverse=True):
            if not path.is_file():
                continue
            rel = path.relative_to(dest_dir)
            if rel not in wanted:
                if backup_dir is not None:
                    _backup_file(path, backup_dir, stamp or time.strftime("%Y%m%d-%H%M%S"), out=out)
                path.unlink()


def _snapshot_bundles(root: Path, version: str, from_version: Optional[str] = None) -> None:
    """Copy bundled resource dirs into versions/version from the previous
    version snapshot, or from the skill root if that snapshot has none."""
    sources: List[Path] = []
    if from_version:
        sources.append(root / "versions" / from_version)
    sources.append(root)
    dest_ver = root / "versions" / version
    dest_ver.mkdir(parents=True, exist_ok=True)
    for name in BUNDLE_DIR_NAMES:
        dest = dest_ver / name
        if dest.exists():
            continue
        src = next((base / name for base in sources if (base / name).is_dir()), None)
        if src is not None:
            shutil.copytree(src, dest)


def _write_version(root: Path, version: str, text: str, backup_dir: Optional[Path] = None,
                   stamp: Optional[str] = None) -> Path:
    dest = root / "versions" / version / "SKILL.md"
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        bdir = backup_dir if backup_dir is not None else dest.parent / "backups"
        _backup_file(dest, bdir, stamp or time.strftime("%Y%m%d-%H%M%S"))
    dest.write_text(text if text.endswith("\n") else text + "\n", encoding="utf-8")
    current = read_current_name(root)
    _snapshot_bundles(root, version, from_version=current or None)
    return dest


def _append_changelog(root: Path, version: str, note: str) -> None:
    path = root / "CHANGELOG.md"
    prev = path.read_text(encoding="utf-8") if path.is_file() else f"# {SKILL_NAME} skill changelog\n"
    stamp = time.strftime("%Y-%m-%d")
    block = f"\n## {version} — {stamp}\n\n{note.rstrip()}\n"
    if f"## {version} —" in prev:
        return
    path.write_text(prev.rstrip() + "\n" + block, encoding="utf-8")


def _prune_versions(root: Path, current: str, previous: Optional[str] = None,
                    keep: int = KEEP_VERSIONS) -> List[str]:
    """Remove oldest promoted versions beyond *keep*. Never deletes *current*
    or *previous* (the version we just left, or rolled back from)."""
    versions = []
    vdir = root / "versions"
    if not vdir.is_dir():
        return []
    for p in vdir.iterdir():
        if p.is_dir() and _VERSION_RE.match(p.name):
            versions.append(p.name)
    versions.sort(key=version_num)
    protected = {current, previous} if previous else {current}
    # previous must survive even if keep == 1
    if previous:
        protected.add(previous)
    removed = []
    extras = [v for v in versions if v not in protected]
    # keep (keep - len(protected)) most recent extras, or keep-1 most recent plus protected
    must_keep_extras = max(0, keep - len([p for p in protected if p in versions]))
    drop = extras[:-must_keep_extras] if must_keep_extras else extras
    for name in drop:
        shutil.rmtree(vdir / name)
        removed.append(name)
    return removed


# ── promote / reject / rollback ───────────────────────────────────────


def rejected_path(state: Optional[Path] = None) -> Path:
    return state_dir(state) / "rejected.json"


def _learned_hash(text: str) -> str:
    try:
        _, _, learned = split_sections(text)
    except ValueError:
        learned = text
    return hashlib.sha256(_norm_learned(learned).encode("utf-8")).hexdigest()


def _load_rejected(state: Optional[Path] = None) -> List[str]:
    path = rejected_path(state)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return list(data if isinstance(data, list) else data.get("hashes") or [])
    except (OSError, ValueError):
        return []


def _remember_rejected(text: str, state: Optional[Path] = None) -> None:
    hashes = _load_rejected(state)
    h = _learned_hash(text)
    if h not in hashes:
        hashes.append(h)
    path = rejected_path(state)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(hashes) + "\n", encoding="utf-8")


def _is_rejected(text: str, state: Optional[Path] = None) -> bool:
    return _learned_hash(text) in _load_rejected(state)


def previous_version(root: Path, current: Optional[str] = None) -> Optional[str]:
    """Highest existing versions/vN strictly below *current*."""
    cur = version_num(current or read_current_name(root) or "v1")
    below = [n for n in existing_versions(root) if version_num(n) < cur]
    return below[-1] if below else None


def start_canary(root: Path, candidate_text: str, learned_note: str,
                 review_fn: Optional[ReviewFn] = None,
                 jobs_dir: Optional[Path] = None,
                 state: Optional[Path] = None,
                 k: int = CANARY_K,
                 flags_path: Optional[str] = None,
                 home: Optional[str] = None) -> Dict[str, Any]:
    """Lint + review the candidate. On success, write versions/vN+1, point
    the loaded SKILL.md at it for the trial, and start the K-card canary.
    CURRENT still names the baseline until promote."""
    if promote_mode(flags_path) == "off":
        return {"status": "disabled"}
    existing = _load_canary(state)
    if existing and existing.get("phase") in ("canary", "watch"):
        return {"status": "busy", "reason": "canary already open"}
    current = read_current_name(root)
    current_text = skill_text(root, current)
    errors = lint_candidate(current_text, candidate_text)
    if errors:
        _remember_rejected(candidate_text, state)
        _log("reject", state, reason="lint", errors=errors, current=current)
        return {"status": "rejected", "reason": "lint", "errors": errors}
    verdict = (review_fn or default_review)(candidate_text)
    if not claude_review_ok(verdict):
        _remember_rejected(candidate_text, state)
        _log("reject", state, reason="review", verdict=verdict, current=current)
        return {"status": "rejected", "reason": "review", "verdict": verdict}
    nxt = next_version_name(root)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    backups = _hermes_home(home) / "backups"
    for dest in skill_roots(home, root):
        dest.mkdir(parents=True, exist_ok=True)
        _write_version(dest, nxt, candidate_text, backup_dir=backups, stamp=stamp)
        _refresh_loaded_skill(dest, nxt)  # trial: load the candidate, CURRENT stays
    records = load_round_records(jobs_dir) if jobs_dir else []
    # last K finished cards (unique, latest first) as the baseline cohort
    seen = []
    for r in reversed(records):
        if r["card"] in seen:
            continue
        if not card_is_terminal(records, r["card"], jobs_dir=jobs_dir):
            continue
        seen.append(r["card"])
        if len(seen) >= k:
            break
    baseline_cards = list(reversed(seen))
    baseline = metrics_for_cards(records, baseline_cards) if baseline_cards else {"n": 0}
    data = {
        "phase": "canary",
        "current": current,
        "candidate": nxt,
        "k": k,
        "baseline_cards": baseline_cards,
        "baseline": baseline,
        "canary_cards": [],
        "note": learned_note,
        "started_ts": time.time(),
    }
    _save_canary(data, state)
    _log("canary_start", state, current=current, candidate=nxt, k=k,
         baseline_n=baseline.get("n", 0))
    return {"status": "canary", "candidate": nxt, "current": current, "k": k}


def record_finished_card(card: str, jobs_dir: Path,
                         state: Optional[Path] = None,
                         root: Optional[Path] = None,
                         flags_path: Optional[str] = None,
                         home: Optional[str] = None,
                         k: int = CANARY_K) -> Dict[str, Any]:
    """Append a finished card to the canary or post-promote watch window
    and evaluate when K cards have landed."""
    if promote_mode(flags_path) == "off":
        return {"status": "disabled"}
    data = _load_canary(state)
    if not data:
        return {"status": "idle"}
    records = load_round_records(jobs_dir)
    if not card_is_terminal(records, card, jobs_dir=jobs_dir):
        return {"status": data.get("phase") or "canary", "cards": list(
            data.get("canary_cards") or data.get("watch_cards") or []
        ), "waiting": True, "reason": "card not finished"}
    started = float(data.get("started_ts") or 0)
    if started:
        r1 = next((r for r in records if r["card"] == card and r["round"] == 1), None)
        if r1 and float(r1.get("mtime") or 0) < started:
            return {"status": data.get("phase") or "canary", "cards": list(
                data.get("canary_cards") or data.get("watch_cards") or []
            ), "waiting": True, "reason": "card started before canary"}
    cards: List[str] = list(data.get("canary_cards") or data.get("watch_cards") or [])
    if card not in cards:
        cards.append(card)
    phase = data.get("phase")
    key = "watch_cards" if phase == "watch" else "canary_cards"
    data[key] = cards
    _save_canary(data, state)
    if len(cards) < int(data.get("k") or k):
        return {"status": phase or "canary", "cards": cards, "waiting": True}
    return evaluate(jobs_dir, state=state, root=root, flags_path=flags_path,
                    home=home, k=int(data.get("k") or k))


def evaluate(jobs_dir: Path, state: Optional[Path] = None, root: Optional[Path] = None,
             flags_path: Optional[str] = None, home: Optional[str] = None,
             k: int = CANARY_K) -> Dict[str, Any]:
    if promote_mode(flags_path) == "off":
        return {"status": "disabled"}
    data = _load_canary(state)
    if not data:
        return {"status": "idle"}
    root = root or skill_home(home)
    records = load_round_records(jobs_dir)
    k = int(data.get("k") or k)
    phase = data.get("phase")
    trial_cards = list(data.get("canary_cards") or data.get("watch_cards") or [])
    trial = metrics_for_cards(records, trial_cards)
    baseline_cards = list(data.get("baseline_cards") or [])
    baseline = data.get("baseline") or metrics_for_cards(records, baseline_cards)
    ok, reason = metrics_no_worse(trial, baseline, k=k)
    if phase == "canary":
        if not ok:
            # restore loaded skill to current on both copies; keep the candidate files
            try:
                cand_text = skill_text(root, data.get("candidate"))
                _remember_rejected(cand_text, state)
            except (OSError, ValueError, FileNotFoundError):
                pass
            for dest in skill_roots(home, root):
                if dest.exists() or dest == root:
                    _refresh_loaded_skill(dest, data["current"])
            _log("reject", state, reason="metrics", detail=reason,
                 candidate=data.get("candidate"), metrics=trial, baseline=baseline)
            _save_canary(None, state)
            return {"status": "rejected", "reason": "metrics", "detail": reason,
                    "metrics": trial, "baseline": baseline}
        return promote(root, data["candidate"], note=data.get("note") or "canary metrics passed",
                       state=state, home=home, jobs_dir=jobs_dir, k=k,
                       baseline_cards=baseline_cards, baseline=baseline, flags_path=flags_path)
    if phase == "watch":
        if not ok:
            return rollback(root, data.get("previous") or data.get("current"),
                            state=state, home=home, reason=f"post-promote regression: {reason}",
                            automatic=True, flags_path=flags_path)
        _log("watch_pass", state, current=data.get("current"), metrics=trial, baseline=baseline)
        _save_canary(None, state)
        return {"status": "stable", "current": data.get("current"), "metrics": trial}
    return {"status": "idle"}


def promote(root: Path, version: str, note: str = "",
            state: Optional[Path] = None, home: Optional[str] = None,
            jobs_dir: Optional[Path] = None, k: int = CANARY_K,
            baseline_cards: Optional[List[str]] = None,
            baseline: Optional[Dict[str, Any]] = None,
            flags_path: Optional[str] = None) -> Dict[str, Any]:
    if promote_mode(flags_path) == "off":
        return {"status": "disabled"}
    current = read_current_name(root)
    hh = _hermes_home(home)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    removed: List[str] = []
    for dest in skill_roots(home, root):
        if not dest.exists() and dest != root:
            continue
        _point_current(dest, version, hh / "backups", stamp)
        _refresh_loaded_skill(dest, version)
        _append_changelog(dest, version, note or f"Promoted from {current}.")
        removed = _prune_versions(dest, current=version, previous=current)
    # post-promote watch compares the next K finished cards on the promoted
    # version against the pre-canary baseline (the previous current version).
    data = {
        "phase": "watch",
        "current": version,
        "previous": current,
        "k": k,
        "baseline_cards": list(baseline_cards or []),
        "baseline": baseline or {},
        "watch_cards": [],
        "started_ts": time.time(),
    }
    _save_canary(data, state)
    _log("promote", state, from_version=current, to=version, pruned=removed, note=note)
    return {"status": "promoted", "from": current, "to": version, "pruned": removed}


def rollback(root: Path, version: Optional[str] = None,
             state: Optional[Path] = None, home: Optional[str] = None,
             reason: str = "", automatic: bool = False,
             flags_path: Optional[str] = None) -> Dict[str, Any]:
    """Point CURRENT at *version* (default: the previous promoted version).
    Always available, even when the feature flag is off (an operator rollback)."""
    current = read_current_name(root)
    target = version
    if not target:
        target = previous_version(root, current)
        if not target:
            return {"status": "error", "reason": "no previous version to rollback to"}
    dest = root / "versions" / target / "SKILL.md"
    if not dest.is_file():
        return {"status": "error", "reason": f"version {target} not found"}
    try:
        _remember_rejected(skill_text(root, current), state)
    except (OSError, ValueError, FileNotFoundError):
        pass
    hh = _hermes_home(home)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    for dest in skill_roots(home, root):
        if not dest.exists() and dest != root:
            continue
        if (dest / "SKILL.md").exists():
            _backup_file(dest / "SKILL.md", hh / "backups", stamp)
        _point_current(dest, target, hh / "backups", stamp)
        _refresh_loaded_skill(dest, target)
        _append_changelog(dest, target, reason or f"Rolled back from {current} to {target}.")
        # never delete the version we left
        _prune_versions(dest, current=target, previous=current)
    _save_canary(None, state)
    _log("rollback", state, from_version=current, to=target,
         automatic=automatic, reason=reason)
    return {"status": "rolled_back", "from": current, "to": target,
            "automatic": automatic}


# ── learning-loop hook ────────────────────────────────────────────────

def draft_learned_from_lessons(lessons_path: Optional[Path], current_text: str) -> Optional[str]:
    """Build a Learned section from approved lessons. None if nothing new."""
    if not lessons_path or not Path(lessons_path).is_file():
        return None
    try:
        data = json.loads(Path(lessons_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    items = data.get("lessons") if isinstance(data, dict) else data
    if not isinstance(items, list):
        return None
    lines = []
    for item in items:
        if not isinstance(item, dict):
            continue
        if str(item.get("status") or "").lower() != "approved":
            continue
        text = (item.get("text") or "").strip()
        if not text:
            continue
        theme = (item.get("theme") or "").strip()
        lines.append("- " + ((theme + ": ") if theme else "") + text)
    if not lines:
        return None
    nl = chr(10)
    body = LEARNED_HEADING + nl + nl + "Learned additions drafted from approved factory lessons. Core rules above stay protected." + nl + nl + nl.join(lines) + nl
    try:
        _, _, current_learned = split_sections(current_text)
    except ValueError:
        current_learned = ""
    if _norm_learned(current_learned) == _norm_learned(body):
        return None
    return body


def _norm_learned(text: str) -> str:
    return " ".join((text or "").split())


def _lessons_path(state: Optional[Path] = None) -> Optional[Path]:
    env = os.environ.get("FACTORY_LEARN_STATE_DIR")
    if env:
        p = Path(env) / "lessons.json"
        if p.is_file():
            return p
    if state is not None:
        p = Path(state).parent / "lessons.json"
        if p.is_file():
            return p
    data = os.environ.get("FACTORY_DATA_ROOT") or REPO_ROOT
    p = Path(data) / "state" / "learn" / "lessons.json"
    return p if p.is_file() else None


def after_card_finished(card: str,
                        jobs_dir: Optional[Path] = None,
                        state: Optional[Path] = None,
                        home: Optional[str] = None,
                        flags_path: Optional[str] = None,
                        root: Optional[Path] = None,
                        learned_body: Optional[str] = None,
                        review_fn: Optional[ReviewFn] = None) -> Optional[Dict[str, Any]]:
    """Safe hook for ``record_outcome``. No-ops when the skill is not installed
    or the flag is off. Never raises.

    Under pytest this is a no-op unless the caller passes ``home`` or ``root``,
    so other tests cannot write live canary state.

    Auto-drafting (from approved lessons) runs only after a card is finished.
    The $0 Claude review is not run inside the postflight hook: it is queued
    and processed by ``python -m factory.learn.local_factory_skill process-pending``
    in a detached process (tests that pass ``review_fn`` or ``learned_body``
    still run synchronously).
    """
    try:
        if os.environ.get("PYTEST_CURRENT_TEST") and root is None and home is None \
                and not os.environ.get("LOCAL_FACTORY_SKILL_HOME"):
            return None
        if promote_mode(flags_path) == "off":
            return {"status": "disabled"}
        skill = root or skill_home(home)
        if not (skill / "CURRENT").is_file() and not (skill / "SKILL.md").is_file():
            return None
        jobs = Path(jobs_dir) if jobs_dir else (
            _hermes_home(home) / "handoffs" / "jobs"
        )
        data = _load_canary(state)
        if data and data.get("phase") in ("canary", "watch"):
            return record_finished_card(card, jobs, state=state, root=skill,
                                        flags_path=flags_path, home=home)
        records = load_round_records(jobs)
        explicit = learned_body is not None or review_fn is not None
        if not explicit and not card_is_terminal(records, card, jobs_dir=jobs):
            return {"status": "idle", "reason": "card not finished"}
        if learned_body is None:
            learned_body = draft_learned_from_lessons(_lessons_path(state), skill_text(skill))
        if not learned_body:
            return {"status": "idle"}
        if _is_rejected(learned_body if learned_body.startswith(LEARNED_HEADING)
                        else replace_learned(skill_text(skill), learned_body), state):
            return {"status": "idle", "reason": "rejected candidate"}
        if not explicit:
            return queue_pending_draft(
                card, learned_body, jobs=jobs, state=state, root=skill,
                flags_path=flags_path, home=home,
            )
        candidate = draft_candidate(skill_text(skill), learned_body)
        if _is_rejected(candidate, state):
            return {"status": "idle", "reason": "rejected candidate"}
        return start_canary(skill, candidate, learned_body,
                            review_fn=review_fn or production_review,
                            jobs_dir=jobs, state=state,
                            flags_path=flags_path, home=home)
    except Exception as e:  # noqa: BLE001 — hook must never break the learning loop
        _log("hook_error", state, card=card, error=type(e).__name__)
        return {"status": "error", "error": type(e).__name__}


def queue_pending_draft(card: str, learned_body: str, jobs: Path,
                        state: Optional[Path], root: Path,
                        flags_path: Optional[str], home: Optional[str]) -> Dict[str, Any]:
    """Write a pending draft and start a detached process-pending run."""
    pending = state_dir(state) / "pending.json"
    pending.parent.mkdir(parents=True, exist_ok=True)
    if pending.exists() or (_load_canary(state) or {}).get("phase") in ("canary", "watch"):
        return {"status": "busy", "reason": "draft already in flight"}
    payload = {
        "card": card,
        "learned_body": learned_body,
        "jobs_dir": str(jobs),
        "root": str(root),
        "home": home,
        "flags_path": flags_path,
        "state": str(state_dir(state)),
    }
    pending.write_text(json.dumps(payload) + "\n", encoding="utf-8")
    logf = state_dir(state) / "process-pending.log"
    try:
        with open(logf, "a", encoding="utf-8") as log_fh:
            subprocess.Popen(
                [sys.executable, "-m", "factory.learn.local_factory_skill",
                 "process-pending", "--state", str(state_dir(state))],
                cwd=str(REPO_ROOT),
                stdout=log_fh,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
    except OSError as e:
        _log("hook_error", state, card=card, error=type(e).__name__)
        return {"status": "error", "error": type(e).__name__, "queued": False}
    _log("pending_queued", state, card=card)
    return {"status": "queued", "pending": str(pending)}


def process_pending(state: Optional[Path] = None,
                    review_fn: Optional[ReviewFn] = None) -> Dict[str, Any]:
    """Run a queued draft + $0 Claude review (detached from postflight)."""
    pending = state_dir(state) / "pending.json"
    if not pending.is_file():
        return {"status": "idle"}
    try:
        data = json.loads(pending.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        return {"status": "error", "error": type(e).__name__}
    try:
        pending.unlink()
    except OSError:
        pass
    root = Path(data["root"])
    learned_body = data.get("learned_body") or ""
    if not learned_body:
        return {"status": "idle"}
    candidate = draft_candidate(skill_text(root), learned_body)
    if _is_rejected(candidate, state or Path(data.get("state") or "")):
        return {"status": "idle", "reason": "rejected candidate"}
    return start_canary(
        root, candidate, learned_body,
        review_fn=review_fn or production_review,
        jobs_dir=Path(data["jobs_dir"]) if data.get("jobs_dir") else None,
        state=(state or Path(data["state"])) if (state or data.get("state")) else None,
        flags_path=data.get("flags_path"),
        home=data.get("home"),
    )


# ── CLI ───────────────────────────────────────────────────────────────

def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        prog="python -m factory.learn.local_factory_skill",
        description="Install, promote, evaluate or roll back the local-factory skill.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_install = sub.add_parser("install", help="install or refresh the packaged skill")
    p_install.add_argument("--dry-run", action="store_true")
    p_install.add_argument("--home")
    sub.add_parser("status", help="print CURRENT, canary/watch state and recent log")
    p_rb = sub.add_parser("rollback", help="roll back to vN (default: previous)")
    p_rb.add_argument("version", nargs="?", help="vN to restore")
    p_rb.add_argument("--home")
    p_ev = sub.add_parser("evaluate", help="run the metrics gate if a canary or watch is open")
    p_ev.add_argument("--jobs-dir")
    p_ev.add_argument("--home")
    p_pend = sub.add_parser("process-pending", help="run a queued draft + $0 Claude review")
    p_pend.add_argument("--state")
    args = ap.parse_args(argv)
    if args.cmd == "install":
        return install(home=getattr(args, "home", None), dry_run=args.dry_run)
    home = getattr(args, "home", None)
    root = skill_home(home)
    if args.cmd == "status":
        cur = read_current_name(root) if root.exists() else ""
        print(json.dumps({
            "installed": bool(cur),
            "current": cur,
            "canary": _load_canary(),
            "log": read_log()[-10:],
            "flag": promote_mode(),
        }, indent=2))
        return 0
    if args.cmd == "rollback":
        result = rollback(root, args.version, home=home)
        print(json.dumps(result, indent=2))
        return 0 if result.get("status") == "rolled_back" else 1
    if args.cmd == "evaluate":
        jobs = Path(args.jobs_dir) if args.jobs_dir else _hermes_home(home) / "handoffs" / "jobs"
        result = evaluate(jobs, root=root, home=home)
        print(json.dumps(result, indent=2))
        return 0
    if args.cmd == "process-pending":
        st = Path(args.state) if args.state else None
        result = process_pending(state=st)
        print(json.dumps(result, indent=2, default=str))
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
