"""Daily OSS export sync.

Rebuilds a cleaned export of the private factory, scans it, runs the
fresh-install e2e when the factory and :8000 are free, and — only after
those gates pass — adds one new commit on a local clone of the future
public repo. Pushing that clone is refused unless a sign-off file exists.
The job never creates that file, never creates the public GitHub repo,
and never force-pushes or rewrites the local clone's history.

Usage:
    python -m factory.oss_sync [--repo PATH] [--base REF]
        [--local-oss PATH] [--export-root PATH] [--archive-root PATH]
        [--state PATH] [--report PATH] [--sign-off PATH]
        [--seed PATH] [--skip-e2e] [--no-push] [--keep N] [--idle-window]

When the e2e has been deferred several nights in a row (OSS_SYNC_HOLD_AFTER_DEFERRALS,
default 2), the sync starts a detached idle window (see factory.oss_idle_window): it
holds queued factory cards through the inbox, waits for the running work to end, runs
the normal sync, then releases exactly the cards it held. OSS_SYNC_NO_WINDOW=1 turns
that off.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

from factory import export_pipeline, fresh_install, oss_idle_window

PT = ZoneInfo("America/Los_Angeles")
EXPORT_NAME = export_pipeline.EXPORT_NAME
EXPORT_AUTHOR = export_pipeline.EXPORT_AUTHOR
EXPORT_AUTHOR_EMAIL = export_pipeline.EXPORT_AUTHOR_EMAIL
PUBLIC_REMOTE = f"https://github.com/{EXPORT_NAME}.git"

DEFAULT_LOCAL_OSS = "code/local-llm-software-factory-oss"
DEFAULT_EXPORT_ROOT = "oss-export/daily"
DEFAULT_ARCHIVE_ROOT = "oss-export/archive"
DEFAULT_STATE = ".hermes/state/oss-sync.json"
DEFAULT_REPORT = ".hermes/state/oss-sync-report.md"
# Sign-off is a file the maintainer creates. This job must never create it.
DEFAULT_SIGN_OFF = ".hermes/state/oss-publish-approved"
DEFAULT_SEED = "tmp/oss-export-final-20261203-211244/repo"
DEFAULT_JOBS_DIR = ".hermes/handoffs/jobs"

MODEL_BASE_DEFAULT = "http://127.0.0.1:8000"
MODEL_CPU_BUSY_PCT = 20.0
KEEP_DAILY = 5
# Leave Sunday 02:00 PT free for qwen-lora-weekly.
LORA_DEFER_WEEKDAY = 6  # Sunday
LORA_DEFER_START = (1, 30)
LORA_DEFER_END = (3, 0)


def _home(env: Optional[dict] = None) -> Path:
    e = env if env is not None else os.environ
    return Path(e.get("HOME") or Path.home())


def default_local_oss(env: Optional[dict] = None) -> Path:
    return _home(env) / DEFAULT_LOCAL_OSS


def default_export_root(env: Optional[dict] = None) -> Path:
    return _home(env) / DEFAULT_EXPORT_ROOT


def default_archive_root(env: Optional[dict] = None) -> Path:
    return _home(env) / DEFAULT_ARCHIVE_ROOT


def default_state_path(env: Optional[dict] = None) -> Path:
    return _home(env) / DEFAULT_STATE


def default_report_path(env: Optional[dict] = None) -> Path:
    return _home(env) / DEFAULT_REPORT


def default_sign_off_path(env: Optional[dict] = None) -> Path:
    return _home(env) / DEFAULT_SIGN_OFF


def default_seed_path(env: Optional[dict] = None) -> Path:
    return _home(env) / DEFAULT_SEED


def default_jobs_dir(env: Optional[dict] = None) -> Path:
    return _home(env) / DEFAULT_JOBS_DIR


def now_pt(now: Optional[datetime] = None) -> datetime:
    if now is None:
        return datetime.now(PT)
    if now.tzinfo is None:
        return now.replace(tzinfo=PT)
    return now.astimezone(PT)


def isoformat_pt(now: Optional[datetime] = None) -> str:
    return now_pt(now).isoformat()


def sign_off_present(path: Path) -> bool:
    """True only when the maintainer-created sign-off file exists and is non-empty."""
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def load_state(path: Path) -> dict:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_state(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(path)


def _run(cmd: list[str], cwd: Optional[Path] = None, env: Optional[dict] = None,
         check: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd, cwd=cwd, env=env, text=True, capture_output=True, check=check,
    )


def fetch_private_main(repo: Path, remote: str = "origin", branch: str = "main") -> int:
    """Fetch private main only. Never checks out or writes the worktree."""
    r = _run(["git", "fetch", "-q", remote, branch], cwd=repo)
    if r.returncode != 0:
        err = (r.stderr or r.stdout or "").strip()
        print(f"git fetch {remote} {branch} failed: {err}", file=sys.stderr)
    return r.returncode


def private_tip(repo: Path, ref: str = "origin/main") -> tuple[str, str]:
    sha = _run(["git", "rev-parse", ref], cwd=repo, check=True).stdout.strip()
    tree = _run(["git", "rev-parse", f"{ref}^{{tree}}"], cwd=repo, check=True).stdout.strip()
    return sha, tree


def _identifiers(repo: Optional[Path] = None, identifiers: Optional[dict] = None) -> dict:
    if identifiers is not None:
        return identifiers if isinstance(identifiers, dict) else {}
    try:
        ids = export_pipeline.load_identifiers(repo)
    except Exception:
        ids = {}
    return ids if isinstance(ids, dict) else {}


def public_username(repo: Optional[Path] = None, identifiers: Optional[dict] = None) -> str:
    """Public git username: identifiers file, else the export pipeline's author."""
    user = _identifiers(repo, identifiers).get("username") or ""
    return user if isinstance(user, str) and user else export_pipeline.EXPORT_AUTHOR


def apply_export_transforms(
    text: str,
    repo: Optional[Path] = None,
    identifiers: Optional[dict] = None,
) -> str:
    """Apply the same identifier rewrite rules the OSS export uses on file text."""
    out = text
    ids = _identifiers(repo, identifiers)
    for _name, pat, repl in export_pipeline._transforms_for("", identifiers=ids):
        out = pat.sub(repl, out)
    return out


def leak_hits_in_text(
    text: str,
    repo: Optional[Path] = None,
    identifiers: Optional[dict] = None,
) -> list[dict]:
    """Forbid-list hits in a string (for commit messages). No documented-exception allowlist:
    a public commit message is not a test fixture."""
    ids = _identifiers(repo, identifiers)
    hits: list[dict] = []
    for kind, pat in export_pipeline._build_leak_patterns(identifiers=ids):
        for m in pat.finditer(text):
            hits.append({"kind": kind, "match": m.group(0)})
    return hits


def sanitize_text(
    text: str,
    repo: Optional[Path] = None,
    env: Optional[dict] = None,
    identifiers: Optional[dict] = None,
) -> str:
    """Rewrite public text with the export pipeline's identifier rules, then residual emails/paths."""
    out = apply_export_transforms(text, repo=repo, identifiers=identifiers)
    home = str(_home(env))
    if home:
        out = out.replace(home, "$HOME")
    out = re.sub(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b", "<redacted-email>", out)
    out = re.sub(r"[ \t]{2,}", " ", out)
    return out.strip()


# Last known good export on the Mac (tree 8e045ecc), used only when no
# previous private SHA is recorded yet so the first daily run still has a
# plain changelog instead of a generic "initial clone" line.
BOOTSTRAP_SINCE = "2026-12-03 21:12:00 -0800"


def changelog(repo: Path, old_sha: Optional[str], new_sha: str,
              env: Optional[dict] = None, identifiers: Optional[dict] = None) -> str:
    if old_sha:
        r = _run(["git", "log", "--pretty=format:%s", f"{old_sha}..{new_sha}"], cwd=repo)
    else:
        r = _run(
            ["git", "log", "--pretty=format:%s", "--since=" + BOOTSTRAP_SINCE, new_sha],
            cwd=repo,
        )
    if r.returncode != 0:
        return "The exported tree changed (could not read the private log)."
    lines = []
    for subject in (r.stdout or "").splitlines():
        cleaned = sanitize_text(subject, repo=repo, env=env, identifiers=identifiers)
        if cleaned:
            lines.append(f"- {cleaned}")
    if not lines:
        if not old_sha:
            return "Initial local clone of the cleaned export."
        return "The exported tree changed; no commit subjects to summarize."
    return "\n".join(lines[:40])


def factory_busy_detail(
    jobs_dir: Optional[Path] = None,
    now: Optional[datetime] = None,
    env: Optional[dict] = None,
) -> Optional[str]:
    """Why the factory or model server is busy, or None when e2e may run."""
    jobs = jobs_dir if jobs_dir is not None else default_jobs_dir(env)
    try:
        from factory.tuning.job import factory_busy_reason
        reason = factory_busy_reason(
            jobs_dir=jobs if jobs.is_dir() else None,
            now=now_pt(now),
            exclude_self=True,
        )
    except Exception as exc:
        reason = None
        # Fall back to a live factory-job.sh check; fail closed on probe errors.
        try:
            r = _run(["pgrep", "-f", "factory-job.sh"])
            if r.returncode == 0 and (r.stdout or "").strip():
                reason = "factory-job.sh is running"
            elif r.returncode not in (0, 1):
                reason = f"factory-job probe failed (rc={r.returncode})"
        except OSError as probe_exc:
            reason = f"factory-job probe failed ({probe_exc})"
        if reason is None:
            reason = f"factory busy probe failed ({exc})"
    if reason:
        return reason
    return None


def model_server_status(
    base: str = MODEL_BASE_DEFAULT,
    timeout: float = 2.0,
) -> tuple[str, str]:
    """Return (down|idle|busy, detail). Never starts or stops :8000."""
    url = base.rstrip("/") + "/v1/models"
    try:
        # nosemgrep: python.lang.security.audit.dynamic-urllib-use-detected.dynamic-urllib-use-detected -- URL comes from local config or env, not request input
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            if getattr(resp, "status", 200) >= 400:
                return "down", f"GET {url} returned {resp.status}"
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return "down", f"model server not reachable at {base} ({exc})"

    # CPU of the process listening on :8000, if we can see it.
    try:
        r = _run(["lsof", "-iTCP:8000", "-sTCP:LISTEN", "-n", "-P"])
        pids = set()
        for line in (r.stdout or "").splitlines()[1:]:
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                pids.add(parts[1])
        max_cpu = 0.0
        for pid in pids:
            ps = _run(["ps", "-o", "pcpu=", "-p", pid])
            if ps.returncode == 0:
                try:
                    max_cpu = max(max_cpu, float((ps.stdout or "0").strip() or "0"))
                except ValueError:
                    pass
        if max_cpu >= MODEL_CPU_BUSY_PCT:
            return "busy", f":8000 process CPU {max_cpu:.1f}% (threshold {MODEL_CPU_BUSY_PCT:.0f}%)"
        return "idle", f":8000 listening, CPU {max_cpu:.1f}%"
    except OSError as exc:
        # Server answered /v1/models; treat as idle if we cannot read CPU.
        return "idle", f":8000 reachable (CPU probe failed: {exc})"


def in_lora_defer_window(now: Optional[datetime] = None) -> bool:
    """True during the Sunday morning window reserved for qwen-lora-weekly (02:00 PT)."""
    t = now_pt(now)
    if t.weekday() != LORA_DEFER_WEEKDAY:
        return False
    minutes = t.hour * 60 + t.minute
    start = LORA_DEFER_START[0] * 60 + LORA_DEFER_START[1]
    end = LORA_DEFER_END[0] * 60 + LORA_DEFER_END[1]
    return start <= minutes < end


def lora_job_running() -> bool:
    try:
        r = _run(["pgrep", "-f", "lora-cron-wrapper.sh|lora-cron.sh|factory.tuning.job"])
        return r.returncode == 0 and bool((r.stdout or "").strip())
    except OSError:
        return False


def should_defer_e2e(
    now: Optional[datetime] = None,
    jobs_dir: Optional[Path] = None,
    model_base: str = MODEL_BASE_DEFAULT,
    env: Optional[dict] = None,
) -> tuple[bool, str]:
    """Return (defer?, reason). Empty reason means e2e may run."""
    busy = factory_busy_detail(jobs_dir=jobs_dir, now=now, env=env)
    if busy:
        return True, f"factory busy: {busy}"
    if in_lora_defer_window(now):
        return True, "deferred to leave Sunday 02:00 PT free for the weekly LoRA job"
    if lora_job_running():
        return True, "the weekly LoRA job is running"
    status, detail = model_server_status(base=model_base)
    if status == "down":
        return True, f"fresh-install e2e needs the already-running model server: {detail}"
    if status == "busy":
        return True, f"model server / GPU busy: {detail}"
    return False, detail


def dated_export_dir(root: Path, now: Optional[datetime] = None) -> Path:
    stamp = now_pt(now).strftime("%Y%m%d-%H%M%S")
    return root / f"oss-export-{stamp}"


def run_export(repo: Path, base: str, out: Path, report: Optional[Path] = None) -> int:
    """Run the existing dry-run export (no push). Scanners run inside the pipeline."""
    argv = ["export", "--repo", str(repo), "--base", base, "--out", str(out)]
    if report is not None:
        argv += ["--report", str(report)]
    return export_pipeline.main(argv)


def export_ok(out: Path) -> tuple[bool, dict]:
    """Read leak-report.md + repo metadata; fail closed if scanners or forbid-list hits."""
    info: dict[str, Any] = {
        "export_commit": None,
        "exported_tree": None,
        "gitleaks": None,
        "trufflehog": None,
        "forbid_list_hits": None,
        "leak_report": str(out / "leak-report.md") if (out / "leak-report.md").is_file() else None,
    }
    repo_dir = out / "repo"
    if not (repo_dir / ".git").is_dir():
        return False, info
    try:
        info["export_commit"] = _run(["git", "rev-parse", "HEAD"], cwd=repo_dir, check=True).stdout.strip()
        info["exported_tree"] = fresh_install.tree_hash(repo_dir)
    except (subprocess.CalledProcessError, OSError):
        return False, info
    report_path = out / "leak-report.md"
    if not report_path.is_file():
        return False, info
    text = report_path.read_text(encoding="utf-8")
    # Forbid-list: real hits are listed as "- path:line [kind]"; "(none)" / exceptions are ok.
    hits_section = []
    in_hits = False
    for line in text.splitlines():
        if line.startswith("## Forbid-list leak hits"):
            in_hits = True
            continue
        if in_hits and line.startswith("## "):
            break
        if in_hits:
            hits_section.append(line)
    # Documented exceptions are listed after a heading in this same section
    # and must not be counted as real hits (a clean export still lists them).
    real_hit_lines = []
    for ln in hits_section:
        if "Documented exceptions" in ln:
            break
        if ln.startswith("(none"):
            continue
        if ln.startswith("- "):
            real_hit_lines.append(ln)
    info["forbid_list_hits"] = len(real_hit_lines)
    gitleaks = None
    trufflehog = None
    for line in text.splitlines():
        if line.startswith("- gitleaks:"):
            gitleaks = line
            info["gitleaks"] = line[len("- gitleaks:"):].strip()
        elif line.startswith("- trufflehog:"):
            trufflehog = line
            info["trufflehog"] = line[len("- trufflehog:"):].strip()
    if gitleaks is None or trufflehog is None:
        return False, info
    scanner_fail = (
        "NOT installed" in (gitleaks + trufflehog)
        or re.search(r"\(rc=(?!0(?:\b|,))[^)]+\)", gitleaks) is not None
        or re.search(r"\(rc=(?!0(?:\b|,))[^)]+\)", trufflehog) is not None
        or "findings after test-fixture allowlist" in trufflehog
        and not trufflehog.strip().startswith("- trufflehog: 0 findings")
        and re.search(r": 0 findings", trufflehog) is None
    )
    # "N findings after test-fixture allowlist" with N!=0 is a fail.
    m = re.search(r"trufflehog: (\d+) findings", trufflehog or "")
    if m and int(m.group(1)) > 0:
        scanner_fail = True
    m = re.search(r"gitleaks:.*?(\d+) findings", gitleaks or "", re.I)
    if m and int(m.group(1)) > 0:
        scanner_fail = True
    if "(rc=" in (gitleaks or "") and not re.search(r"\(rc=0\b", gitleaks or ""):
        scanner_fail = True
    if "(rc=" in (trufflehog or "") and not re.search(r"\(rc=0\b", trufflehog or ""):
        scanner_fail = True
    if info["forbid_list_hits"] or scanner_fail:
        return False, info
    return True, info


def run_fresh_install(repo: Path, base: str, work: Optional[Path] = None) -> int:
    """Live e2e against the already-running model server. Never starts or stops :8000."""
    argv = ["run", "--repo", str(repo), "--base", base]
    if work is not None:
        argv += ["--work", str(work)]
    return fresh_install.main(argv)


def seed_local_oss(dest: Path, seed: Path) -> str:
    """Create the local public-repo clone from the last good export. No remotes."""
    if dest.exists():
        raise FileExistsError(f"local OSS clone already exists: {dest}")
    if not (seed / ".git").exists() and not seed.is_dir():
        raise FileNotFoundError(f"seed export repo not found: {seed}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    r = _run(["git", "clone", "--", str(seed), str(dest)])
    if r.returncode != 0:
        raise RuntimeError(f"git clone of seed failed: {(r.stderr or r.stdout or '').strip()}")
    # A clone would otherwise point origin at the seed path. Drop remotes so a
    # later typo cannot push, and so we only add GitHub when sign-off exists.
    _run(["git", "remote", "remove", "origin"], cwd=dest)
    # In case clone used a different remote name, drop every remote.
    remotes = _run(["git", "remote"], cwd=dest)
    for name in (remotes.stdout or "").split():
        _run(["git", "remote", "remove", name], cwd=dest)
    sha = _run(["git", "rev-parse", "HEAD"], cwd=dest, check=True).stdout.strip()
    return sha


def seed_if_missing(dest: Path, seed: Path) -> Optional[str]:
    """Clone the last good export into dest when the local clone does not exist yet."""
    if dest.exists():
        return None
    if not seed.exists():
        raise FileNotFoundError(f"seed export repo not found: {seed}")
    return seed_local_oss(dest, seed)


def _git_env_for_commit(env: Optional[dict] = None) -> dict:
    e = dict(env if env is not None else os.environ)
    e["GIT_AUTHOR_NAME"] = EXPORT_AUTHOR
    e["GIT_AUTHOR_EMAIL"] = EXPORT_AUTHOR_EMAIL
    e["GIT_COMMITTER_NAME"] = EXPORT_AUTHOR
    e["GIT_COMMITTER_EMAIL"] = EXPORT_AUTHOR_EMAIL
    return e


def commit_new_tree(
    local_oss: Path,
    tree: Path,
    message: str,
    env: Optional[dict] = None,
) -> Optional[str]:
    """Replace the working tree (not .git) and add exactly one new commit if needed.

    Never amends, rebases, force-updates, or creates an orphan commit.
    """
    if not (local_oss / ".git").exists():
        raise FileNotFoundError(f"local OSS clone is not a git repo: {local_oss}")
    branch = _run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=local_oss, check=True).stdout.strip()
    if branch != "main":
        raise RuntimeError(f"local OSS clone must be on main (checked out {branch!r})")
    # Refuse to start from a dirty clone we did not expect — do not clobber work.
    dirty = _run(["git", "status", "--porcelain"], cwd=local_oss, check=True).stdout
    if dirty.strip():
        raise RuntimeError(f"local OSS clone has uncommitted changes; refusing to overwrite: {local_oss}")
    if not tree.is_dir():
        raise FileNotFoundError(f"exported tree not found: {tree}")

    for item in local_oss.iterdir():
        if item.name == ".git":
            continue
        if item.is_dir() and not item.is_symlink():
            shutil.rmtree(item)
        else:
            item.unlink()
    for item in tree.iterdir():
        if item.name == ".git":
            continue
        dest = local_oss / item.name
        if item.is_dir() and not item.is_symlink():
            shutil.copytree(item, dest, symlinks=True)
        else:
            shutil.copy2(item, dest, follow_symlinks=False)

    add = _run(["git", "add", "-A"], cwd=local_oss)
    if add.returncode != 0:
        raise RuntimeError(f"git add failed: {(add.stderr or add.stdout or '').strip()}")
    pending = _run(["git", "status", "--porcelain"], cwd=local_oss, check=True).stdout
    if not pending.strip():
        return None
    commit = _run(
        ["git", "commit", "-m", message],
        cwd=local_oss,
        env=_git_env_for_commit(env),
    )
    if commit.returncode != 0:
        raise RuntimeError(f"git commit failed: {(commit.stderr or commit.stdout or '').strip()}")
    return _run(["git", "rev-parse", "HEAD"], cwd=local_oss, check=True).stdout.strip()


def _is_force_push(argv: list[str]) -> bool:
    joined = " ".join(argv)
    if re.search(r"(^|\s)--force(-with-lease)?(\s|$|=)", joined):
        return True
    # git push -f / -ff  (but not -u or --follow-tags)
    for i, tok in enumerate(argv):
        if tok.startswith("--"):
            continue
        if tok.startswith("-") and "f" in tok[1:] and tok not in {"-u", "-v", "-q", "-n"}:
            # treat any short flag cluster containing f as force if 'push' is in argv
            if "push" in argv:
                return True
    return False


def push_if_approved(
    local_oss: Path,
    sign_off: Path,
    remote_url: str = PUBLIC_REMOTE,
    no_push: bool = False,
) -> dict:
    """Push main to origin only when the sign-off file exists. Never force-pushes."""
    result = {
        "status": "awaiting sign-off",
        "detail": "no sign-off file; nothing was pushed and no public repo was created",
        "sha": None,
    }
    if no_push:
        result["status"] = "push skipped (--no-push)"
        result["detail"] = "local commit (if any) kept; push was not attempted"
        return result
    if not sign_off_present(sign_off):
        return result

    sha = _run(["git", "rev-parse", "HEAD"], cwd=local_oss, check=True).stdout.strip()
    result["sha"] = sha
    remotes = _run(["git", "remote"], cwd=local_oss).stdout.split()
    if "origin" not in remotes:
        add = _run(["git", "remote", "add", "origin", remote_url], cwd=local_oss)
        if add.returncode != 0:
            result["status"] = "push failed"
            result["detail"] = f"could not add origin: {(add.stderr or add.stdout or '').strip()}"
            return result
    # Never rewrite origin/main. Fast-forward only; no --force, no lease force.
    argv = ["git", "push", "--follow-tags", "origin", "main"]
    if _is_force_push(argv):  # belt and suspenders; this argv is fixed
        result["status"] = "push refused"
        result["detail"] = "internal error: force push flags would have been used"
        return result
    pushed = _run(argv, cwd=local_oss)
    if pushed.returncode != 0:
        err = (pushed.stderr or pushed.stdout or "").strip()
        result["status"] = "push failed"
        result["detail"] = (
            "sign-off is present but the push failed (the public repo may not "
            f"exist yet; this job will not create it): {err}"
        )
        return result
    result["status"] = "pushed"
    result["detail"] = f"fast-forward push of {sha[:12]} to origin/main"
    return result


def prune_old_exports(
    daily_root: Path,
    archive_root: Path,
    keep: int = KEEP_DAILY,
    protect: Optional[list[Path]] = None,
) -> list[str]:
    """Move older dated export dirs to the archive. Never deletes them."""
    moved: list[str] = []
    if not daily_root.is_dir():
        return moved
    protected = {p.resolve() for p in (protect or [])}
    dirs = [
        p for p in daily_root.iterdir()
        if p.is_dir() and p.name.startswith("oss-export-") and p.resolve() not in protected
    ]
    dirs.sort(key=lambda p: p.name, reverse=True)
    for stale in dirs[keep:]:
        archive_root.mkdir(parents=True, exist_ok=True)
        dest = archive_root / stale.name
        if dest.exists():
            dest = archive_root / f"{stale.name}-moved-{now_pt().strftime('%Y%m%d-%H%M%S')}"
        shutil.move(str(stale), str(dest))
        moved.append(f"{stale} -> {dest}")
    return moved


def commit_message(changelog_text: str, exported_tree: str, private_sha: str) -> str:
    body = changelog_text.strip() or "The cleaned export was refreshed."
    return (
        "Update the public factory export\n\n"
        f"{body}\n\n"
        f"Exported tree: {exported_tree}\n"
        f"Private main: {private_sha}\n"
    )


def write_report(path: Path, data: dict) -> None:
    lines = [
        "# OSS daily sync report",
        "",
        f"Time ({data.get('tz', 'America/Los_Angeles')}): {data.get('updated')}",
        f"Private main: {data.get('private_sha')}",
        f"Exported tree: {data.get('exported_tree')}",
        f"Dated export: {data.get('export_dir')}",
        "",
        "## Scanners",
        f"- forbid-list hits: {data.get('forbid_list_hits')}",
        f"- gitleaks: {data.get('gitleaks')}",
        f"- trufflehog: {data.get('trufflehog')}",
        "",
        "## Fresh-install e2e",
        f"- result: {data.get('fresh_install')}",
        f"- detail: {data.get('fresh_install_detail')}",
        f"- consecutive deferrals: {data.get('deferred_streak', 0)}",
        "",
        "## Local public clone",
        f"- path: {data.get('local_oss')}",
        f"- commit: {data.get('local_commit') or '(none this run)'}",
        "",
        "## Push",
        f"- {data.get('push')}: {data.get('push_detail')}",
        "",
        "## Changelog since the last export",
        data.get("changelog") or "(none)",
        "",
    ]
    win = data.get("idle_window")
    if win:
        lines += [
            "## Idle window",
            f"- outcome: {win.get('outcome')}",
            f"- held cards: {', '.join(win.get('held') or []) or '(none)'}",
            f"- hold file: {win.get('hold_file')} ({win.get('hold_result')})",
            f"- release files: {', '.join(win.get('release_files') or []) or '(none)'} ({', '.join(win.get('release_results') or [])})",
            "",
        ]
    if data.get("archived"):
        lines += ["## Archived old exports (moved, not deleted)"]
        for row in data["archived"]:
            lines.append(f"- {row}")
        lines.append("")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines), encoding="utf-8")


def cmd_sync(args: argparse.Namespace) -> int:
    env = os.environ
    repo = Path(args.repo).resolve()
    base = args.base
    state_path = Path(args.state)
    report_path = Path(args.report)
    sign_off = Path(args.sign_off)
    local_oss = Path(args.local_oss)
    export_root = Path(args.export_root)
    archive_root = Path(args.archive_root)
    seed = Path(args.seed)
    jobs_dir = Path(args.jobs_dir)
    now = now_pt()
    if not getattr(args, "idle_window", False):
        try:
            oss_idle_window.recover_stale_window()
        except Exception as exc:  # never let recovery break the sync itself
            print(f"OSS sync: idle-window recovery failed: {exc}", file=sys.stderr)
    previous = load_state(state_path)

    state: dict[str, Any] = {
        "updated": isoformat_pt(now),
        "tz": "America/Los_Angeles",
        "private_sha": None,
        "private_tree": None,
        "export_dir": None,
        "export_commit": None,
        "exported_tree": None,
        "forbid_list_hits": None,
        "gitleaks": None,
        "trufflehog": None,
        "fresh_install": "unknown",
        "fresh_install_detail": "",
        "local_oss": str(local_oss),
        "local_commit": None,
        "push": "awaiting sign-off",
        "push_detail": "not attempted yet",
        "changelog": "",
        "archived": [],
        "skipped": None,
        "deferred_streak": int(previous.get("deferred_streak") or 0),
    }

    def persist() -> None:
        save_state(state_path, state)
        write_report(report_path, state)
        # Short stdout for the Hermes --no-agent delivery.
        print(
            f"OSS sync {state['updated']}: private={state['private_sha'] and state['private_sha'][:12]} "
            f"tree={state['exported_tree'] and state['exported_tree'][:12]} "
            f"e2e={state['fresh_install']} local={state['local_commit'] and state['local_commit'][:12]} "
            f"push={state['push']}"
        )

    if fetch_private_main(repo, branch=base if "/" not in base else base.split("/", 1)[-1]) != 0:
        state["skipped"] = "git fetch failed"
        persist()
        return 1

    ref = base if "/" in base or base.startswith("origin/") else f"origin/{base}"
    # Fall back to the local ref if origin/ is missing (tests).
    tip_ref = ref
    if _run(["git", "rev-parse", "--verify", "-q", tip_ref], cwd=repo).returncode != 0:
        tip_ref = base
    try:
        sha, tree = private_tip(repo, tip_ref)
    except subprocess.CalledProcessError as exc:
        state["skipped"] = f"could not resolve {tip_ref}: {exc}"
        persist()
        return 1
    state["private_sha"] = sha
    state["private_tree"] = tree
    last_committed = previous.get("last_committed_private_sha")
    # Preserve the last SHA that actually landed in the local clone. Deferred,
    # skipped, or failed runs must not advance it, or the next successful
    # commit's changelog would skip everything exported while e2e was deferred.
    state["last_committed_private_sha"] = last_committed
    if last_committed == sha:
        state["changelog"] = "No private main changes since the last export."
    else:
        state["changelog"] = changelog(repo, last_committed, sha, env=env)

    unchanged = previous.get("private_sha") == sha and previous.get("exported_tree")
    export_dir: Optional[Path] = None
    info: dict[str, Any] = {}

    if unchanged and previous.get("export_dir") and Path(previous["export_dir"]).is_dir():
        export_dir = Path(previous["export_dir"])
        ok, info = export_ok(export_dir)
        state["export_dir"] = str(export_dir)
        state.update({k: info.get(k) for k in ("export_commit", "exported_tree", "gitleaks", "trufflehog", "forbid_list_hits")})
        if not ok:
            state["skipped"] = "previous export no longer passes scanners; refusing to reuse it"
            persist()
            return 1
        print(f"private main unchanged at {sha[:12]}; reusing {export_dir}")
    else:
        export_root.mkdir(parents=True, exist_ok=True)
        export_dir = dated_export_dir(export_root, now)
        rc = run_export(repo, tip_ref, export_dir)
        ok, info = export_ok(export_dir)
        state["export_dir"] = str(export_dir)
        state.update({k: info.get(k) for k in ("export_commit", "exported_tree", "gitleaks", "trufflehog", "forbid_list_hits")})
        if not ok:
            state["fresh_install"] = "not-run"
            state["fresh_install_detail"] = "export/scan failed; e2e was not started"
            state["push"] = "not attempted"
            state["push_detail"] = "scanners failed; refusing to commit or push"
            persist()
            print("OSS sync failed closed: scanners or leak check did not pass", file=sys.stderr)
            return 1
        if rc != 0:
            # The pipeline returns 0 when the fresh-install gate is only unknown.
            # Any other non-zero after a scan that looked clean is still a fail.
            state["fresh_install"] = "not-run"
            state["fresh_install_detail"] = f"export pipeline exited {rc}; e2e was not started"
            state["push"] = "not attempted"
            state["push_detail"] = "export pipeline failed; refusing to commit or push"
            persist()
            print(f"OSS sync failed closed: export pipeline exited {rc}", file=sys.stderr)
            return 1

    exported_tree = state.get("exported_tree")
    gate = "unknown"
    if exported_tree:
        gate = fresh_install.gate_status(
            fresh_install.record_path(), str(exported_tree), datetime.now(timezone.utc),
        )

    defer, defer_reason = False, ""
    if gate == "pass":
        state["fresh_install"] = "pass"
        state["fresh_install_detail"] = "passing live e2e already recorded for this exact tree in the last 7 days"
        state["deferred_streak"] = 0
    elif args.skip_e2e:
        defer, defer_reason = True, "--skip-e2e"
        state["fresh_install"] = "deferred"
        state["fresh_install_detail"] = "--skip-e2e"
        state["push"] = "awaiting sign-off" if not sign_off_present(sign_off) else "held"
        state["push_detail"] = "e2e was skipped; no new local commit of an untested tree and no push"
        try:
            seed_sha = seed_if_missing(local_oss, seed)
            if seed_sha:
                state["local_commit"] = seed_sha
                state["fresh_install_detail"] += (
                    f"; seeded local clone at {local_oss} from the last good export "
                    f"({seed_sha[:12]}), no new commit"
                )
        except (OSError, RuntimeError, FileNotFoundError) as exc:
            state["fresh_install_detail"] += f"; could not seed local clone: {exc}"
        # Still archive old dated exports; never delete.
        state["archived"] = prune_old_exports(
            export_root,
            archive_root,
            keep=args.keep,
            protect=[export_dir] if export_dir is not None else [],
        )
        persist()
        print("OSS sync deferred e2e: --skip-e2e")
        return 0
    else:
        defer, defer_reason = should_defer_e2e(
            now=now, jobs_dir=jobs_dir, model_base=args.model_base, env=env,
        )
        if defer:
            state["fresh_install"] = "deferred"
            state["fresh_install_detail"] = defer_reason
            state["push"] = "awaiting sign-off" if not sign_off_present(sign_off) else "held"
            state["push_detail"] = "e2e was deferred; no new local commit and no push"
            if not getattr(args, "idle_window", False):
                # Only factory-busy deferrals count: holding cards cannot clear the others.
                if defer_reason.startswith("factory busy:"):
                    state["deferred_streak"] += 1
            # Still seed the local clone from the last good export if missing,
            # so the clone exists before the first passing run.
            try:
                seed_sha = seed_if_missing(local_oss, seed)
                if seed_sha:
                    state["local_commit"] = seed_sha
                    state["fresh_install_detail"] += (
                        f"; seeded local clone at {local_oss} from the last good export "
                        f"({seed_sha[:12]}), no new commit"
                    )
            except (OSError, RuntimeError, FileNotFoundError) as exc:
                state["fresh_install_detail"] += f"; could not seed local clone: {exc}"
            persist()
            print(f"OSS sync deferred e2e: {defer_reason}")
            if (not getattr(args, "idle_window", False)
                    and defer_reason.startswith("factory busy:")
                    and oss_idle_window.should_open_window(state["deferred_streak"], env)):
                spawn_idle_window(args)
            return 0
        e2e_work = export_dir / "fresh-install-work" if export_dir is not None else None
        # Recheck busy immediately before starting the live job.
        defer, defer_reason = should_defer_e2e(
            now=now, jobs_dir=jobs_dir, model_base=args.model_base, env=env,
        )
        if defer:
            state["fresh_install"] = "deferred"
            state["fresh_install_detail"] = defer_reason
            state["push"] = "awaiting sign-off" if not sign_off_present(sign_off) else "held"
            state["push_detail"] = "e2e was deferred; no new local commit and no push"
            persist()
            print(f"OSS sync deferred e2e: {defer_reason}")
            return 0
        e2e_rc = run_fresh_install(repo, tip_ref, work=e2e_work)
        gate = fresh_install.gate_status(
            fresh_install.record_path(), str(exported_tree), datetime.now(timezone.utc),
        ) if exported_tree else "unknown"
        if e2e_rc != 0 or gate != "pass":
            state["fresh_install"] = "fail" if gate == "fail" or e2e_rc != 0 else gate
            state["fresh_install_detail"] = f"fresh-install exited {e2e_rc}; gate={gate}"
            state["push"] = "not attempted"
            state["push_detail"] = "fresh-install did not pass; refusing to commit or push"
            persist()
            print("OSS sync failed closed: fresh-install e2e did not pass", file=sys.stderr)
            return 1
        state["fresh_install"] = "pass"
        state["fresh_install_detail"] = "live fresh-install e2e passed for this exact tree"
        state["deferred_streak"] = 0

    # Local clone + one new commit only after scans and e2e have passed.
    try:
        if not local_oss.exists():
            if seed.exists():
                seed_local_oss(local_oss, seed)
            elif export_dir is not None and (export_dir / "repo" / ".git").exists():
                seed_local_oss(local_oss, export_dir / "repo")
            else:
                raise FileNotFoundError("no seed and no current export repo to clone")
        tree_src = (export_dir / "tree") if export_dir is not None else None
        if tree_src is None or not tree_src.is_dir():
            tree_src = export_dir / "repo" if export_dir is not None else None
        if tree_src is None or not tree_src.is_dir():
            raise FileNotFoundError("exported tree directory is missing")
        message = commit_message(
            state.get("changelog") or "",
            str(state.get("exported_tree") or ""),
            str(state.get("private_sha") or ""),
        )
        residual = leak_hits_in_text(message, repo=repo)
        if residual:
            kinds = ", ".join(sorted({h["kind"] for h in residual}))
            raise RuntimeError(
                f"commit message still has forbid-list hits after export transforms ({kinds}); "
                "refusing to commit or push"
            )
        new_sha = commit_new_tree(local_oss, tree_src, message, env=env)
        if new_sha is None:
            state["local_commit"] = _run(
                ["git", "rev-parse", "HEAD"], cwd=local_oss, check=True,
            ).stdout.strip()
            state["local_commit_note"] = "already up to date; no new commit"
        else:
            state["local_commit"] = new_sha
        # Only a passing, committed (or already-current) tree advances the
        # changelog baseline.
        state["last_committed_private_sha"] = sha
    except (OSError, RuntimeError, FileNotFoundError) as exc:
        state["push"] = "not attempted"
        state["push_detail"] = f"local clone/commit failed: {exc}"
        persist()
        print(f"OSS sync failed: {exc}", file=sys.stderr)
        return 1

    pushed = push_if_approved(
        local_oss, sign_off, remote_url=args.remote_url, no_push=args.no_push,
    )
    state["push"] = pushed["status"]
    state["push_detail"] = pushed["detail"]

    state["archived"] = prune_old_exports(
        export_root,
        archive_root,
        keep=args.keep,
        protect=[export_dir] if export_dir is not None else [],
    )
    persist()
    return 0


def spawn_idle_window(args: argparse.Namespace) -> None:
    """Start the detached idle-window helper with this run's own arguments."""
    argv = list(getattr(args, "_argv", None) or [])
    cmd = [sys.executable, "-m", "factory.oss_sync", *argv, "--idle-window"]
    log = oss_idle_window.log_path()
    try:
        log.parent.mkdir(parents=True, exist_ok=True)
        out = open(log, "a", encoding="utf-8")  # noqa: SIM115 - handed to the child
        subprocess.Popen(  # noqa: S603 - fixed argv, no shell
            cmd, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
            start_new_session=True, cwd=os.getcwd(), env=dict(os.environ),
        )
        print(f"OSS sync: e2e deferred repeatedly; started the idle window (log {log})")
    except OSError as exc:
        print(f"OSS sync: could not start the idle window: {exc}", file=sys.stderr)


def cmd_idle_window(args: argparse.Namespace) -> int:
    """Hold queued cards, wait for an idle factory, run the sync, release."""
    import signal

    # A plain SIGTERM would skip the release in run_window's finally block.
    def _term(signum, frame):  # noqa: ARG001
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, _term)
    with oss_idle_window.window_lock() as free:
        if not free:
            print("OSS sync idle window already running; nothing to do")
            return 0
        jobs_dir = Path(args.jobs_dir)
        oss_idle_window.recover_stale_window_locked()  # may leave state held; run_window then refuses

        def busy() -> Optional[str]:
            # Only factory work is worth waiting for. Other deferral reasons (LoRA, :8000)
            # do not clear when cards stop starting; cmd_sync re-checks them itself.
            return factory_busy_detail(jobs_dir=jobs_dir)

        def run() -> int:
            args.idle_window = True
            return cmd_sync(args)

        info = oss_idle_window.run_window(run, busy, jobs_dir=jobs_dir)
        state_path = Path(args.state)
        state = load_state(state_path)
        if state:
            if info.get("outcome") == "ran" and state.get("fresh_install") != "pass":
                info["outcome"] = f"ran, e2e {state.get('fresh_install')}"
            state["idle_window"] = info
            save_state(state_path, state)
            write_report(Path(args.report), state)
        return 0 if info.get("rc") in (None, 0) else int(info["rc"])


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m factory.oss_sync")
    p.add_argument("--repo", default=str(export_pipeline.REPO_ROOT))
    p.add_argument("--base", default="main")
    p.add_argument("--local-oss", default=str(default_local_oss()))
    p.add_argument("--export-root", default=str(default_export_root()))
    p.add_argument("--archive-root", default=str(default_archive_root()))
    p.add_argument("--state", default=str(default_state_path()))
    p.add_argument("--report", default=str(default_report_path()))
    p.add_argument("--sign-off", default=str(default_sign_off_path()))
    p.add_argument("--seed", default=str(default_seed_path()))
    p.add_argument("--jobs-dir", default=str(default_jobs_dir()))
    p.add_argument("--model-base", default=os.environ.get("FACTORY_MODEL_BASE") or MODEL_BASE_DEFAULT)
    p.add_argument("--remote-url", default=PUBLIC_REMOTE)
    p.add_argument("--keep", type=int, default=KEEP_DAILY)
    p.add_argument("--skip-e2e", action="store_true", help="export and scan only; do not run the live e2e or commit a new untested tree")
    p.add_argument("--no-push", action="store_true", help="never push, even if the sign-off file exists")
    p.add_argument("--idle-window", action="store_true", help="internal: hold queued cards, wait for idle, run the sync, release")
    p.set_defaults(func=cmd_sync)
    return p


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    args._argv = [a for a in (argv if argv is not None else sys.argv[1:]) if a != "--idle-window"]
    if args.idle_window:
        return cmd_idle_window(args)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
