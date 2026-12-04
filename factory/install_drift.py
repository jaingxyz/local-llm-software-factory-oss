"""Compare installed factory scripts to the copies on this checkout (factory install table).

The live factory runs ``~/.hermes/scripts/factory-job.sh`` and ``~/.hermes/bin/*``,
not the files in ``ops/hermes/``. When those host copies lag behind main, merged
behavior (standalone PR descriptions, smoke gate, health watch) never goes live.
This module only reports drift; it never overwrites a host file. Host-only edits
(newer mtime than the repo file on disk, and different content) are
classified as ``host-diverged`` so they are not treated as safe to install over.

CLI::

    python -m factory.install_drift --repo R [--hermes-home D] [--install-sh P]

Exit 0 = every mapped file matches, or the FILES table could not be read (nothing
to compare). Exit 1 = at least one missing, stale, or host-diverged file.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

FILES_BLOCK_RE = re.compile(r"declare -a FILES=\((.*?)\)", re.S)
FILES_ENTRY_RE = re.compile(
    r"\"([^\":]+):(\$(?:HERMES_DIR|SCRIPTS_DIR|BIN_DIR)/[^\"]+)\""
)


def parse_files_table(install_sh_text: str) -> List[Tuple[str, str]]:
    """(src relative to ops/hermes, dest template with $HERMES_DIR/$SCRIPTS_DIR/$BIN_DIR)."""
    m = FILES_BLOCK_RE.search(install_sh_text)
    if not m:
        return []
    return FILES_ENTRY_RE.findall(m.group(1))


def _sha256(path: Path) -> Optional[str]:
    try:
        h = hashlib.sha256()
        with path.open("rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def _repo_commit_ts(repo: str, rel: str) -> Optional[float]:
    """Last commit time of a tracked file, or None when git cannot say."""
    try:
        p = subprocess.run(
            ["git", "-C", repo, "log", "-1", "--format=%ct", "--", rel],
            capture_output=True, text=True, check=False, timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    out = (p.stdout or "").strip()
    if p.returncode != 0 or not out.isdigit():
        return None
    return float(out)


def resolve_src(repo: str, src: str) -> Path:
    return (Path(repo) / "ops" / "hermes" / src).resolve()


def resolve_dest(hermes_home: str, dest_tmpl: str) -> Path:
    hermes = Path(hermes_home)
    mapping = {
        "$HERMES_DIR": str(hermes),
        "$SCRIPTS_DIR": str(hermes / "scripts"),
        "$BIN_DIR": str(hermes / "bin"),
    }
    out = dest_tmpl
    for key, val in mapping.items():
        out = out.replace(key, val)
    return Path(out)


def classify(src: Path, dest: Path, repo_ts: Optional[float] = None) -> str:
    """Compare dest to the repo file on disk.

    Host-diverged uses the repo *file* mtime, not the last commit time. A
    just-merged commit can be days older than the host copy even when the host
    is a stale install (the commit landed on a branch before the operator
    last installed from main). ``repo_ts`` is accepted for compatibility and
    ignored.
    """
    if not src.is_file():
        return "missing-repo"
    if not dest.is_file():
        return "missing"
    if _sha256(src) == _sha256(dest):
        return "ok"
    try:
        dest_mtime = dest.stat().st_mtime
        src_mtime = src.stat().st_mtime
    except OSError:
        return "stale"
    if dest_mtime > src_mtime + 1:
        return "host-diverged"
    return "stale"


def _git_show(repo: str, ref: str, rel: str) -> Optional[bytes]:
    try:
        p = subprocess.run(
            ["git", "-C", repo, "show", f"{ref}:{rel}"],
            capture_output=True, check=False, timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if p.returncode != 0:
        return None
    return p.stdout


def check(repo: str, *, hermes_home: Optional[str] = None,
          install_sh: Optional[str] = None, ref: Optional[str] = None) -> Dict:
    """Compare each FILES-table destination to the repo source.

    When ``ref`` is set (for example ``main`` or ``origin/main``), file contents
    are read from that ref so a checkout that is not on ``main`` is still
    compared to main. The host-diverged mtime baseline is the worktree file
    when it exists, otherwise the moment of the check.
    """
    hermes_home = hermes_home or os.path.join(os.path.expanduser("~"), ".hermes")
    install_path = Path(install_sh) if install_sh else Path(repo) / "ops" / "install.sh"
    try:
        text = install_path.read_text(encoding="utf-8")
    except OSError:
        return {"status": "skipped", "reason": f"cannot read {install_path}", "files": []}
    entries = parse_files_table(text)
    if not entries:
        return {"status": "skipped", "reason": "no FILES table in install.sh", "files": []}
    files: List[Dict] = []
    tmp_dir = None
    if ref:
        import tempfile
        tmp_dir = Path(tempfile.mkdtemp(prefix="install-drift-ref-"))
    try:
        for src_rel, dest_tmpl in entries:
            src = resolve_src(repo, src_rel)
            try:
                rel = str(src.relative_to(Path(repo).resolve()))
            except ValueError:
                rel = str(src)
            dest = resolve_dest(hermes_home, dest_tmpl)
            compare = src
            if ref and tmp_dir is not None:
                blob = _git_show(repo, ref, rel)
                if blob is None:
                    files.append({"src": rel, "dest": str(dest), "status": "missing-repo"})
                    continue
                compare = tmp_dir / Path(rel).name
                compare.write_bytes(blob)
                try:
                    baseline = src.stat().st_mtime if src.is_file() else __import__("time").time()
                except OSError:
                    baseline = __import__("time").time()
                os.utime(compare, (baseline, baseline))
            status = classify(compare, dest)
            rec = {"src": rel, "dest": str(dest), "status": status}
            files.append(rec)
    finally:
        if tmp_dir is not None:
            import shutil
            shutil.rmtree(tmp_dir, ignore_errors=True)
    drifted = [f for f in files if f["status"] != "ok"]
    if not drifted:
        return {"status": "ok", "reason": f"all {len(files)} installed factory scripts match the repo",
                "files": files}
    parts = [f"{f['src']} ({f['status']})" for f in drifted]
    return {"status": "drift", "reason": "installed factory scripts differ from the repo: " + ", ".join(parts),
            "files": files}


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Compare installed factory scripts to the repo")
    ap.add_argument("--repo", required=True)
    ap.add_argument("--hermes-home")
    ap.add_argument("--install-sh")
    ap.add_argument("--ref", help="compare to this git ref (e.g. main) instead of the worktree")
    args = ap.parse_args(argv)
    res = check(args.repo, hermes_home=args.hermes_home, install_sh=args.install_sh, ref=args.ref)
    print(f"install-drift check: {res['status']}: {res['reason']}")
    for f in res["files"]:
        if f["status"] != "ok":
            print(f"  {f['status']}: {f['src']} -> {f['dest']}")
    return 0 if res["status"] in ("ok", "skipped") else 1


if __name__ == "__main__":
    sys.exit(main())
