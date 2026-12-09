"""tests/test_no_junk_files.py — factory-108 junk guard.

Stray files (``-cf``, ``.f107dbg``, ``*~``, ``*.rej``, editor swap files, root-level archives or
binaries) must never be committed. This test fails, naming each one, while such a file is tracked
or untracked-but-not-ignored. The per-round selector (factory/runner/test_batching.py) runs it when
the diff has junk instead of the full suite, and the merge gate's full suite runs it on every merge.
.gitignore keeps the usual names out of ``git add -A`` in the first place.
"""
import shutil
import subprocess
from pathlib import Path

import pytest

from factory.runner.test_batching import junk_reason

REPO = Path(__file__).resolve().parent.parent

needs_git = pytest.mark.skipif(shutil.which("git") is None or not (REPO / ".git").exists(),
                               reason="git checkout required")


def _git(*args, check=True):
    return subprocess.run(["git", "-C", str(REPO), *args], capture_output=True, text=True, check=check)


@needs_git
def test_no_junk_files_in_repo():
    files = _git("ls-files", "--cached", "--others", "--exclude-standard").stdout.splitlines()
    bad = [(f, why) for f in sorted(set(files))
           if (REPO / f).exists() and (why := junk_reason(f, str(REPO)))]
    assert not bad, (
        "Junk files are in the repo tree (factory-108). Remove them (git rm / rm) - they were never meant"
        " to be committed:\n" + "\n".join(f"  - {f}: {why}" for f, why in bad))


@needs_git
@pytest.mark.parametrize("name", ["-cf", "sub/-x", ".f107dbg", ".f9dbg", "notes.md~", "x.py.rej",
                                  ".x.py.swp", ".DS_Store", "docs/.DS_Store", "dump.tar", "out.tgz",
                                  "a.zip", ".repro_x.py", "tests/test_zz_repro_y.py", ".commit-msg.tmp",
                                  "COMMIT_MSG.tmp", ".merge-msg.txt", "jobs/vm-ondemand.lease",
                                  "jobs/vm-ondemand.lease.lock"])
def test_gitignore_ignores_junk_names(name):
    r = _git("check-ignore", "--no-index", "-q", "--", name, check=False)
    assert r.returncode == 0, f".gitignore must ignore {name!r} (factory-108)"


@needs_git
@pytest.mark.parametrize("name", ["docs/a-b.md", "ops/hermes/factory-job.sh", "factory/x.py",
                                  "docs/img/pic.png", "bench/results/x.txt", "deploy/cell/images/x.tar",
                                  "factory/jobs/x.py"])
def test_gitignore_keeps_normal_names(name):
    r = _git("check-ignore", "--no-index", "-q", "--", name, check=False)
    assert r.returncode == 1, f".gitignore must not ignore {name!r}"
