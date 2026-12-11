# factory-156c: ops/hermes/factory-review-merge-gate.sh resolves the card's target repo for its
# gh pr calls and passes the target through to factory-merge-pr.sh via the FACTORY_TARGET_REPO env.
#
# Runs the real gate end to end (status file, tolerated-flake check, a target-bearing task file, a mocked gh,
# a stubbed merge helper that records its args and the FACTORY_TARGET_REPO env it sees) against a temp
# targets config, so no network and no host state is touched. The factory repo's flow must be unchanged:
# a default card (no Repo: line, or the factory slug) makes exactly the gh calls it made before.
import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
GATE_SH = REPO_ROOT / "ops" / "hermes" / "factory-review-merge-gate.sh"
FACTORY_SLUG = "jaingxyz/local-llm-software-factory"
DEMO_SLUG = "jaingxyz/plumerize"
CARD = "test-card"
CLAUDE_NATIVE = "hermes-cron-claude-native"


def _targets_yaml(home: Path, demo_slug: str = DEMO_SLUG) -> str:
    return f"""default: local-llm-software-factory
worktree_root: ~/code/factory-wt
targets:
  local-llm-software-factory:
    path: {home}/code/local-llm-software-factory
    gh: {FACTORY_SLUG}
    base: main
    test_command: echo factory-tests
  plumerize:
    path: {home}/code/plumerize
    gh: {demo_slug}
    base: main
    test_command: echo target-tests
"""


# The mocked gh the gate uses: logs every call, never touches the network.
_FAKE_GH = r"""#!/bin/bash
echo "$*" >> "$HOME/gh-calls.log"
a=" $* "
case "$a" in
  *" api repos/"*) echo private ;;
  *" pr list "*"--state open"*) cat "$HOME/gh-open-pr" 2>/dev/null ;;
  *" pr list "*"--state merged"*"mergeCommit"*) echo 0123456789abcdef0123456789abcdef01234567 ;;
  *" pr list "*"--state merged"*) echo "https://github.com/jaingxyz/local-llm-software-factory/pull/7" ;;
  *" pr view "*"--json title"*) echo "Update the software factory" ;;
  *" pr view "*"--json body"*) echo "A standalone body." ;;
  *" pr view "*"mergeable,baseRefName"*) echo "main MERGEABLE" ;;
  *" pr view "*"baseRefName"*) echo main ;;
  *" pr view "*"headRefName"*) echo card/test-card ;;
  *" pr view "*"--json number"*) echo 7 ;;
  *" pr view "*"headRefOid"*) echo 0123456789abcdef0123456789abcdef01234567 ;;
  *" pr view "*"--json state,mergedAt"*) echo "" ;;
  *" pr merge "*) exit 0 ;;
esac
exit 0
"""


def _home(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    for sub in (".hermes/handoffs/jobs", ".hermes/handoffs/tasks", ".hermes/backups", ".hermes/bin",
                ".local/bin", ".config/gh"):
        (home / sub).mkdir(parents=True, exist_ok=True)
    gh = home / ".local" / "bin" / "gh"
    gh.write_text(_FAKE_GH)
    gh.chmod(0o755)
    rep = home / ".hermes" / "bin" / "factory-report.sh"
    rep.write_text('#!/bin/bash\nexit 0\n')
    rep.chmod(0o755)
    return home


def _status(home: Path, rn: int, line: str):
    (_jobs(home) / f"{CARD}.r{rn}.status").write_text(line + "\n")


def _jobs(home: Path) -> Path:
    return home / ".hermes" / "handoffs" / "jobs"


def _env(home: Path) -> dict:
    env = {k: v for k, v in os.environ.items()
           if k not in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN", "GH_HOST")}
    env["HOME"] = str(home)
    env["GH_CONFIG_DIR"] = str(home / ".config" / "gh")
    env["PATH"] = f"{home / '.local' / 'bin'}:{env.get('PATH', '')}"
    env["FACTORY_PYTHON"] = sys.executable  # factory.targets needs PyYAML
    return env


def _write_task(home: Path, text: str):
    (home / ".hermes" / "handoffs" / "tasks" / f"{CARD}.md").write_text(text)


def _stub_merge(home: Path) -> None:
    """A stubbed factory-merge-pr.sh that records its args and the target env it was given."""
    stub = home / ".hermes" / "bin" / "factory-merge-pr.sh"
    stub.write_text(
        '#!/bin/bash\n'
        'echo "merge-pr args: $*" >> "$HOME/merge-pr-args.log"\n'
        'if [ -n "${FACTORY_TARGET_REPO:-}" ]; then\n'
        '  echo "merge-pr target repo: $FACTORY_TARGET_REPO" >> "$HOME/merge-pr-args.log"\n'
        'fi\n'
        'exit 0\n'
    )
    stub.chmod(0o755)


def _run_gate(home: Path, tmp_path: Path) -> subprocess.CompletedProcess:
    """Install the fake gh, the stubbed merge helper, and the temp targets config, then run the gate."""
    _stub_merge(home)
    cfg = tmp_path / "targets.yaml"
    cfg.write_text(_targets_yaml(home))
    env = _env(home)
    env["FACTORY_TARGETS_CONFIG"] = str(cfg)
    return subprocess.run(["bash", str(GATE_SH), CARD, "1"], env=env, capture_output=True, text=True,
                          timeout=120)


def _gh_log(home: Path) -> str:
    p = home / "gh-calls.log"
    return p.read_text() if p.exists() else ""


def _merge_log(home: Path) -> str:
    p = home / "merge-pr-args.log"
    return p.read_text() if p.exists() else ""


# --- test cases --------------------------------------------------------------------------------

def test_default_card_gh_argv_is_unchanged(tmp_path):
    """A card with no Repo: line: the gate makes exactly the gh calls it made before,
    and the merge helper gets no target env (byte-for-byte the old flow)."""
    home = _home(tmp_path)
    _status(home, 1, f"done engine=claude tests=0 guest=skip review_route={CLAUDE_NATIVE} verdict=APPROVE")
    _write_task(home, "Data class: O.\n")
    res = _run_gate(home, tmp_path)
    assert res.returncode == 0, res.stdout + res.stderr
    calls = [c for c in _gh_log(home).splitlines() if c.startswith("pr ")]
    assert calls, "the gate looks the merged PR up with gh pr list"
    assert all("--repo" not in c for c in calls), calls
    # no Repo: line -> no target env on the merge helper
    assert "target repo:" not in _merge_log(home)


def test_factory_slug_repo_line_gh_argv_is_unchanged(tmp_path):
    """Repo: naming the factory repo itself is the default flow: every gh argv exactly as before."""
    home = _home(tmp_path)
    _status(home, 1, f"done engine=claude tests=0 guest=skip review_route={CLAUDE_NATIVE} verdict=APPROVE")
    _write_task(home, f"Repo: {FACTORY_SLUG}\nData class: O.\n")
    res = _run_gate(home, tmp_path)
    assert res.returncode == 0, res.stdout + res.stderr
    calls = [c for c in _gh_log(home).splitlines() if c.startswith("pr ")]
    assert calls, "the gate looks the merged PR up with gh pr list"
    assert all("--repo" not in c for c in calls), calls
    assert "target repo:" not in _merge_log(home)


def test_demo_target_card_uses_its_slug_on_every_gh_pr_call(tmp_path):
    """A non-default target: the resolved slug goes on every gh pr call, the target slug is
    passed to the merge helper, and the flow logs it."""
    home = _home(tmp_path)
    _status(home, 1, f"done engine=claude tests=0 guest=skip review_route={CLAUDE_NATIVE} verdict=APPROVE")
    _write_task(home, "Repo: plumerize. Data class: O.\n")
    res = _run_gate(home, tmp_path)
    assert res.returncode == 0, res.stdout + res.stderr
    # The gate echoes the resolution it performed.
    assert f"target repo: {DEMO_SLUG} (Repo: plumerize)" in res.stdout
    calls = [c for c in _gh_log(home).splitlines() if c.startswith("pr ")]
    assert calls, "the gate looks the merged PR up with gh pr list"
    assert all(f"--repo {DEMO_SLUG}" in c for c in calls), calls
    # The merge helper saw the target: it received FACTORY_TARGET_REPO.
    log = _merge_log(home)
    assert f"target repo: {DEMO_SLUG}" in log
    assert CARD in log


def test_demo_target_passes_its_slug_through_to_the_merge_helper(tmp_path):
    """The stubbed merge helper records the env it was given: the resolved slug reaches it."""
    home = _home(tmp_path)
    _status(home, 1, f"done engine=claude tests=0 guest=skip review_route={CLAUDE_NATIVE} verdict=APPROVE")
    _write_task(home, "Repo: plumerize. Data class: O.\n")
    res = _run_gate(home, tmp_path)
    assert res.returncode == 0, res.stdout + res.stderr
    log = _merge_log(home)
    assert f"merge-pr args: {CARD}" in log
    assert f"target repo: {DEMO_SLUG}" in log


def test_installed_copy_resolves_against_the_factory_repo(tmp_path):
    """Installed in ~/.hermes/bin, ../.. is $HOME (no checkout): the gate falls back to the factory
    repo under $HOME/code and reads its config/targets.yaml (no FACTORY_TARGETS_CONFIG override)."""
    home = _home(tmp_path)
    _status(home, 1, f"done engine=claude tests=0 guest=skip review_route={CLAUDE_NATIVE} verdict=APPROVE")
    _write_task(home, "Repo: plumerize. Data class: O.\n")
    _stub_merge(home)
    # A minimal factory checkout: just the resolver package and the targets config.
    fr = home / "code" / "local-llm-software-factory"
    (fr / "factory").mkdir(parents=True)
    (fr / "config").mkdir()
    (fr / "factory" / "__init__.py").write_text("")
    (fr / "factory" / "targets.py").write_text((REPO_ROOT / "factory" / "targets.py").read_text())
    (fr / "config" / "targets.yaml").write_text(_targets_yaml(home))
    installed = home / ".hermes" / "bin" / "factory-review-merge-gate.sh"
    installed.write_text(GATE_SH.read_text())
    installed.chmod(0o755)
    env = _env(home)
    env.pop("FACTORY_TARGETS_CONFIG", None)
    env.pop("PYTHONPATH", None)
    res = subprocess.run(["bash", str(installed), CARD, "1"], env=env, capture_output=True, text=True,
                         timeout=120)
    assert res.returncode == 0, res.stdout + res.stderr
    assert f"target repo: {DEMO_SLUG} (Repo: plumerize)" in res.stdout
    assert f"target repo: {DEMO_SLUG}" in _merge_log(home)


def test_unlisted_target_refuses_before_any_gh_pr_call(tmp_path):
    """A Repo: value not in config/targets.yaml: the gate refuses (rc 1) before any gh pr call."""
    home = _home(tmp_path)
    _status(home, 1, f"done engine=claude tests=0 guest=skip review_route={CLAUDE_NATIVE} verdict=APPROVE")
    _write_task(home, "Repo: someone/unlisted-repo\n")
    res = _run_gate(home, tmp_path)
    assert res.returncode == 1, res.stdout + res.stderr
    assert "not resolved" in res.stdout + res.stderr
    calls = [c for c in _gh_log(home).splitlines() if c.startswith("pr ")]
    assert calls == []
    assert not (home / "merge-pr-args.log").exists()


def test_no_delete_branch_no_force_no_push_to_main(tmp_path):
    """The gate's git/gh flow never deletes a branch, never forces, and never pushes to main."""
    home = _home(tmp_path)
    _status(home, 1, f"done engine=claude tests=0 guest=skip review_route={CLAUDE_NATIVE} verdict=APPROVE")
    _write_task(home, "Repo: plumerize. Data class: O.\n")
    res = _run_gate(home, tmp_path)
    assert res.returncode == 0, res.stdout + res.stderr
    s = GATE_SH.read_text()
    assert "--delete-branch" not in s and "push --force" not in s and "--force" not in s
    # The only push in the gate is the card branch refspec (fast-forward, no force).
    assert "refs/heads/card/$CARD" in s


# --- end-to-end card branch sync through the real gate ------------------------------------------

import subprocess as _sp


def _git_env():
    return dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
                GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid",
                GIT_TERMINAL_PROMPT="0")


def _git(cwd, *args):
    return _sp.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True, env=_git_env())


def _setup_gate_repo(tmp_path, home, conflict=False):
    """Bare origin + main clone + a card worktree under $HOME/code/factory-wt/<card>."""
    origin = tmp_path / "origin.git"
    _sp.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True, env=_git_env())
    main = tmp_path / "repo"
    _sp.run(["git", "clone", "-q", str(origin), str(main)], check=True, env=_git_env())
    (main / "shared.txt").write_text("a\nb\nc\n")
    _git(main, "add", "shared.txt")
    _git(main, "commit", "-q", "-m", "base")
    _git(main, "push", "-q", "origin", "main")
    wt = home / "code" / "factory-wt" / CARD
    wt.parent.mkdir(parents=True, exist_ok=True)
    _git(main, "worktree", "add", "-q", "-b", f"card/{CARD}", str(wt), "origin/main")
    # card change
    (wt / "card.txt").write_text("x\n")
    if conflict:
        (wt / "shared.txt").write_text("a\nCARD\nc\n")
    _git(wt, "add", ".")
    _git(wt, "commit", "-q", "-m", "card change")
    _git(wt, "push", "-q", "origin", f"card/{CARD}:refs/heads/card/{CARD}")
    # sibling change on main
    _git(main, "checkout", "-q", "main")
    if conflict:
        (main / "shared.txt").write_text("a\nSIBLING\nc\n")
        _git(main, "add", "shared.txt")
    else:
        (main / "other.txt").write_text("sibling\n")
        _git(main, "add", "other.txt")
    _git(main, "commit", "-q", "-m", "sibling change")
    _git(main, "push", "-q", "origin", "main")
    return origin, main, wt


def _run_gate_with_repo(home, tmp_path):
    _stub_merge(home)
    env = _env(home)
    env.update(_git_env())
    env["HOME"] = str(home)  # _git_env() carries the real HOME; keep the temp one
    env["FACTORY_TARGETS_CONFIG"] = str(tmp_path / "targets.yaml")
    (tmp_path / "targets.yaml").write_text(_targets_yaml(home))
    return _sp.run(["bash", str(GATE_SH), CARD, "1"], env=env, capture_output=True, text=True, timeout=120)


def test_gate_stops_on_conflict_and_writes_failed_and_note(tmp_path):
    """Card branch conflicts with the base: the gate exits 1, does not call the merge helper,
    writes the .failed text naming the base and the note path, and writes the next-round note."""
    home = _home(tmp_path)
    _status(home, 1, f"done engine=claude tests=0 guest=skip review_route={CLAUDE_NATIVE} verdict=APPROVE")
    _write_task(home, "Data class: O.\n")
    _setup_gate_repo(tmp_path, home, conflict=True)
    res = _run_gate_with_repo(home, tmp_path)
    assert res.returncode == 1, res.stdout + res.stderr
    assert not (home / "merge-pr-args.log").exists(), "the merge helper must not be called on conflict"
    failed = home / ".hermes" / "handoffs" / "tasks" / f"{CARD}.failed"
    assert failed.exists(), res.stdout + res.stderr
    text = failed.read_text()
    assert "conflict" in text and "main" in text and f"r2.note" in text, text
    note = home / ".hermes" / "handoffs" / "jobs" / f"{CARD}.r2.note"
    assert note.exists(), res.stdout + res.stderr
    assert "git merge --no-edit origin/main" in note.read_text()
    assert "shared.txt" in note.read_text()


def test_gate_merges_clean_branch_and_calls_merge_helper(tmp_path):
    """Card branch merges cleanly with the base: the gate calls the merge helper and the branch
    now contains origin/main."""
    home = _home(tmp_path)
    _status(home, 1, f"done engine=claude tests=0 guest=skip review_route={CLAUDE_NATIVE} verdict=APPROVE")
    _write_task(home, "Data class: O.\n")
    origin, main, wt = _setup_gate_repo(tmp_path, home, conflict=False)
    res = _run_gate_with_repo(home, tmp_path)
    assert res.returncode == 0, res.stdout + res.stderr
    assert CARD in _merge_log(home), res.stdout + res.stderr
    r = _sp.run(["git", "-C", str(wt), "merge-base", "--is-ancestor", "origin/main", "HEAD"],
                capture_output=True, text=True, env=_git_env())
    assert r.returncode == 0, "the card branch should contain origin/main after the sync"
    r = _sp.run(["git", "-C", str(origin), "merge-base", "--is-ancestor", "main", f"card/{CARD}"],
                capture_output=True, text=True, env=_git_env())
    assert r.returncode == 0, "the remote card branch should contain main after the sync"
