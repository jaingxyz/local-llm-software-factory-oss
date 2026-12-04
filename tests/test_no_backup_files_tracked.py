"""tests/test_no_backup_files_tracked.py — factory-78

Backup files (*.bak*, *.orig, *.moved-*) belong in ~/.hermes/backups/, never in the repo tree.
This runs in the factory's own test step, so a tracked backup file fails every round.

Also checks that the three copies of the backup pattern (this file, ops/git-hooks/pre-commit,
ops/hermes/factory-job.sh) stay identical, and exercises the hook, the runner's auto_commit
and install.sh's install_git_hooks in throwaway repos.
"""

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
HOOK = REPO / "ops/git-hooks/pre-commit"
RUNNER = REPO / "ops/hermes/factory-job.sh"
INSTALL = REPO / "ops/install.sh"

# Python and POSIX ERE (grep -E) read this text the same way.
BACKUP_PATTERNS = r"(\.bak([^a-zA-Z0-9][^/]*)?$|\.orig$|\.moved-[^/]*$)"

MUST_MATCH = [
    "config/factory-flags.yaml.bak-20261103-pre-selftune",
    "config/factory-flags.yaml.bak-20261103-pre-selftune-42a",
    "foo.bak",
    "controller/src/bar.rs.bak",
    "x.bak.1",
    "x.moved-1",
    "x.moved-20261103",
    "a.orig",
    "dir/file.orig",
]
MUST_NOT_MATCH = [
    "x.original.md",
    "foo.bakery.py",
    "normal.txt",
    "orig/readme.md",
    "bak/file.txt",
]

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")


def _git(*args, cwd=REPO, check=True):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=check)


def _shell_pattern(path: Path, var: str) -> str:
    m = re.search(rf"\b{var}='([^']*)'", path.read_text())
    assert m, f"{path.relative_to(REPO)} must define {var}='...'"
    return m.group(1)


def _git_env(home: Path) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(HOME=str(home), GIT_CONFIG_NOSYSTEM="1", GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
    return env


def _init_repo(path: Path, env: dict) -> Path:
    path.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=path, env=env, check=True)
    (path / "README.md").write_text("x\n")
    subprocess.run(["git", "add", "README.md"], cwd=path, env=env, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=path, env=env, check=True)
    return path


# --- the rule itself -------------------------------------------------------------------------------

@needs_git
def test_no_backup_files_tracked():
    tracked = _git("ls-files").stdout.splitlines()
    bad = [f for f in tracked if re.search(BACKUP_PATTERNS, f)]
    assert not bad, (
        "Backup files are tracked in git (factory-78). They belong in ~/.hermes/backups/, not the repo tree:\n"
        + "\n".join(f"  - {f}" for f in bad)
    )


@needs_git
@pytest.mark.parametrize("name", MUST_MATCH)
def test_gitignore_ignores_backup_names(name):
    """git check-ignore proves the names are really ignored (not just that the text is in .gitignore)."""
    r = _git("check-ignore", "--no-index", "-q", name, check=False)
    assert r.returncode == 0, f".gitignore must ignore {name!r} (factory-78)"


@needs_git
@pytest.mark.parametrize("name", ["normal.txt", "docs/x.original.md", "orig/readme.md", "foo.bakery.py",
                                  "src/x.backup.py", "bak/file.txt"])
def test_gitignore_does_not_ignore_normal_names(name):
    r = _git("check-ignore", "--no-index", "-q", name, check=False)
    assert r.returncode == 1, f".gitignore must not ignore {name!r}"


# --- one pattern, three places ---------------------------------------------------------------------

def test_hook_and_runner_use_the_same_pattern():
    assert _shell_pattern(HOOK, "BACKUP_PATTERNS") == BACKUP_PATTERNS
    assert _shell_pattern(RUNNER, "BAK_RE") == BACKUP_PATTERNS


@pytest.mark.parametrize("name", MUST_MATCH)
def test_pattern_matches_backup_names(name):
    assert re.search(BACKUP_PATTERNS, name)


@pytest.mark.parametrize("name", MUST_NOT_MATCH)
def test_pattern_rejects_normal_names(name):
    assert not re.search(BACKUP_PATTERNS, name)


@pytest.mark.skipif(shutil.which("grep") is None, reason="grep not installed")
def test_grep_e_reads_pattern_the_same_way():
    data = "\n".join(MUST_MATCH + MUST_NOT_MATCH) + "\n"
    r = subprocess.run(["grep", "-E", BACKUP_PATTERNS], input=data, capture_output=True, text=True)
    assert r.stdout.splitlines() == MUST_MATCH


# --- pre-commit hook -------------------------------------------------------------------------------

def test_hook_is_executable():
    assert os.access(HOOK, os.X_OK)


@needs_git
def test_hook_allows_normal_commit_and_blocks_backup(tmp_path):
    env = _git_env(tmp_path)
    repo = _init_repo(tmp_path / "r", env)
    hooks = repo / ".git/hooks"
    hooks.mkdir(exist_ok=True)
    shutil.copy(HOOK, hooks / "pre-commit")
    (hooks / "pre-commit").chmod(0o755)

    (repo / "a.txt").write_text("a\n")
    subprocess.run(["git", "add", "a.txt"], cwd=repo, env=env, check=True)
    ok = subprocess.run(["git", "commit", "-qm", "normal"], cwd=repo, env=env, capture_output=True, text=True)
    assert ok.returncode == 0, ok.stdout + ok.stderr

    (repo / "cfg.yaml.bak-1").write_text("old\n")
    subprocess.run(["git", "add", "-f", "cfg.yaml.bak-1"], cwd=repo, env=env, check=True)
    bad = subprocess.run(["git", "commit", "-qm", "bak"], cwd=repo, env=env, capture_output=True, text=True)
    assert bad.returncode != 0
    assert "cfg.yaml.bak-1" in bad.stdout + bad.stderr


# --- runner auto_commit ----------------------------------------------------------------------------

def _auto_commit_snippet() -> str:
    line = next(ln for ln in RUNNER.read_text().splitlines() if ln.startswith("BAK_RE="))
    assert "auto_commit(){" in line, "BAK_RE and auto_commit() must stay on one line in factory-job.sh"
    return line


def test_runner_auto_commit_never_force_adds():
    text = RUNNER.read_text()
    code = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))
    assert not re.search(r"git add[^\n;|&]*\s(-f|--force)\b", code)
    calls = [ln.strip() for ln in text.splitlines() if ln.strip() == "auto_commit"]
    assert len(calls) == 1, "build mode must call auto_commit exactly once"
    assert "git add -A && git commit" not in text.replace(_auto_commit_snippet(), "")


@needs_git
@pytest.mark.parametrize("tracked_bak", [False, True])
def test_runner_auto_commit(tmp_path, tracked_bak):
    env = _git_env(tmp_path)
    repo = _init_repo(tmp_path / "wt", env)
    (repo / ".gitignore").write_text("*.bak*\n*.orig\n*.moved-*\n")
    if tracked_bak:
        (repo / "old.yaml.bak-1").write_text("old\n")
        subprocess.run(["git", "add", "-f", "old.yaml.bak-1"], cwd=repo, env=env, check=True)
    subprocess.run(["git", "add", ".gitignore"], cwd=repo, env=env, check=True)
    subprocess.run(["git", "commit", "-qm", "setup"], cwd=repo, env=env, check=True)
    head0 = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, env=env, capture_output=True, text=True).stdout

    (repo / "work.py").write_text("x = 1\n")
    (repo / "new.txt.bak").write_text("junk\n")
    (repo / "y.orig").write_text("junk\n")
    script = (
        f'card=c round=2 engine=claude S="{tmp_path}/s" log=L\n'
        f'rep(){{ echo "REP $*" >> "{tmp_path}/rep.log"; }}\n'
        f"{_auto_commit_snippet()}\n"
        "auto_commit\necho AFTER\n"
    )
    r = subprocess.run(["bash", "-c", script], cwd=repo, env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    head1 = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, env=env, capture_output=True, text=True).stdout
    rep_log = (tmp_path / "rep.log").read_text() if (tmp_path / "rep.log").exists() else ""
    if tracked_bak:
        assert "AFTER" not in r.stdout
        assert head1 == head0
        assert "REP needs-action" in rep_log and "old.yaml.bak-1" in rep_log
        assert (tmp_path / "s.status").read_text().startswith("failed backup files tracked")
    else:
        assert "AFTER" in r.stdout
        assert head1 != head0
        committed = subprocess.run(["git", "show", "--name-only", "--format=", "HEAD"], cwd=repo, env=env,
                                   capture_output=True, text=True).stdout.split()
        assert committed == ["work.py"]
        assert rep_log == ""


# --- install.sh install_git_hooks ------------------------------------------------------------------

def _install_fn() -> str:
    m = re.search(r"^install_git_hooks\(\) \{\n.*?^\}\n", INSTALL.read_text(), re.S | re.M)
    assert m, "ops/install.sh must define install_git_hooks()"
    return m.group(0)


def test_install_git_hooks_is_opt_in():
    """Review r3 BLOCKING: the hooks dir is shared by every worktree, and the test suite runs the real
    install.sh, so the hook must only be installed with --with-git-hooks."""
    text = INSTALL.read_text()
    calls = [ln for ln in text.splitlines() if re.match(r"\s*install_git_hooks\s*$", ln)]
    assert len(calls) == 1, calls
    assert re.search(r'if \[ "\$WITH_GIT_HOOKS" -eq 1 \]; then\n\s+install_git_hooks\nelse\n'
                     r'\s+echo "pre-commit hook: skipped \(opt-in: --with-git-hooks\)"\nfi', text), \
        "install_git_hooks must only run under --with-git-hooks"
    assert re.search(r"^WITH_GIT_HOOKS=0$", text, re.M)
    assert "--with-git-hooks) WITH_GIT_HOOKS=1 ;;" in text


@needs_git
def test_install_git_hooks_worktree_and_backup(tmp_path):
    env = _git_env(tmp_path)
    main = _init_repo(tmp_path / "main", env)
    wt = tmp_path / "wt"
    subprocess.run(["git", "worktree", "add", "-q", "-b", "card", str(wt)], cwd=main, env=env, check=True)
    (wt / "ops/git-hooks").mkdir(parents=True)
    shutil.copy(HOOK, wt / "ops/git-hooks/pre-commit")
    hooks = Path(subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-path", "hooks"], cwd=wt,
                                env=env, capture_output=True, text=True, check=True).stdout.strip())
    hooks.mkdir(parents=True, exist_ok=True)
    (hooks / "pre-commit").write_text("#!/bin/sh\necho custom\n")
    bdir = tmp_path / "backups"
    script = f'set -euo pipefail\nREPO_ROOT="{wt}" BACKUP_DIR="{bdir}"\n{_install_fn()}install_git_hooks\ninstall_git_hooks\n'
    r = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    assert (hooks / "pre-commit").read_bytes() == HOOK.read_bytes()
    assert os.access(hooks / "pre-commit", os.X_OK)
    assert (bdir / "git-pre-commit.bak").read_text() == "#!/bin/sh\necho custom\n"
    assert "already up to date" in r.stdout


def test_install_git_hooks_skips_non_repo(tmp_path):
    (tmp_path / "ops/git-hooks").mkdir(parents=True)
    shutil.copy(HOOK, tmp_path / "ops/git-hooks/pre-commit")
    script = f'set -euo pipefail\nREPO_ROOT="{tmp_path}" BACKUP_DIR="{tmp_path}/b"\n{_install_fn()}install_git_hooks\n'
    r = subprocess.run(["bash", "-c", script], env=_git_env(tmp_path) | {"GIT_CEILING_DIRECTORIES": str(tmp_path.parent)},
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert "not a git repo" in r.stdout
