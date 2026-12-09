# factory-156d: ops/hermes/new-round.sh resolves the card's target repo (the task file's Repo: line,
# against config/targets.yaml via factory.targets). A non-default target looks up the existing card PR
# against the target slug and the target's base branch and passes slug, base and worktree to the round.
# Default cards make no gh call and get the same wrapper as before. gh and hermes are mocked; no network.
import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
NEW_ROUND_SH = REPO_ROOT / "ops" / "hermes" / "new-round.sh"
FACTORY_SLUG = "jaingxyz/local-llm-software-factory"
DEMO_SLUG = "jaingxyz/plumerize"
CARD = "demo-card"

_FAKE_GH = r"""#!/bin/bash
echo "$*" >> "$HOME/gh-calls.log"
case " $* " in
  *" pr list "*) cat "$HOME/gh-open-pr" 2>/dev/null ;;
esac
exit 0
"""

_FAKE_HERMES = r"""#!/bin/bash
echo "$*" >> "$HOME/hermes-calls.log"
exit 0
"""


def _setup(tmp_path: Path, repo_line: str, demo_base: str = "develop"):
    home = tmp_path / "home"
    tasks = home / ".hermes" / "handoffs" / "tasks"
    tasks.mkdir(parents=True)
    (tasks / f"{CARD}.md").write_text(f"# {CARD}\n{repo_line}Data class: O.\n\n## Scope\nx\n")
    cfg = tmp_path / "targets.yaml"
    cfg.write_text(f"""default: local-llm-software-factory
worktree_root: {tmp_path}/wt
targets:
  local-llm-software-factory:
    path: {home}/code/local-llm-software-factory
    gh: {FACTORY_SLUG}
    base: main
    test_command: echo factory-tests
  plumerize:
    path: {home}/code/plumerize
    gh: {DEMO_SLUG}
    base: {demo_base}
    test_command: echo target-tests
""")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name, body in (("gh", _FAKE_GH), ("hermes", _FAKE_HERMES)):
        p = bindir / name
        p.write_text(body)
        p.chmod(0o755)
    env = dict(os.environ)
    env.update(HOME=str(home), PATH=f"{bindir}:{env.get('PATH', '')}", FACTORY_TARGETS_CONFIG=str(cfg),
               FACTORY_PYTHON=sys.executable)
    return home, env


def _run(env):
    return subprocess.run(["bash", str(NEW_ROUND_SH), CARD, "hermes", "1", "--reviewer", "claude"],
                          env=env, capture_output=True, text=True)


def _gh_calls(home: Path) -> list[str]:
    log = home / "gh-calls.log"
    return log.read_text().splitlines() if log.exists() else []


def _wrapper(home: Path) -> str:
    return (home / ".hermes" / "scripts" / f"fj-{CARD}-hermes-r1.sh").read_text()


def _assert_no_force(home: Path):
    for line in _gh_calls(home) + (home / "hermes-calls.log").read_text().splitlines():
        assert "--force" not in line and "--delete-branch" not in line and "push" not in line.split()


def test_default_card_unchanged(tmp_path):
    home, env = _setup(tmp_path, "")
    res = _run(env)
    assert res.returncode == 0, res.stderr
    assert _gh_calls(home) == []
    w = _wrapper(home)
    assert f'export FACTORY_WORKTREE="$HOME/code/factory-wt/{CARD}"' in w
    assert "FACTORY_TARGET_REPO" not in w and "FACTORY_TARGET_BASE" not in w
    _assert_no_force(home)


def test_factory_repo_line_is_default(tmp_path):
    home, env = _setup(tmp_path, "Repo: local-llm-software-factory. ")
    res = _run(env)
    assert res.returncode == 0, res.stderr
    assert _gh_calls(home) == []
    assert "FACTORY_TARGET_REPO" not in _wrapper(home)


def test_target_card_uses_target_slug_and_base(tmp_path):
    home, env = _setup(tmp_path, "Repo: plumerize. ")
    (home / "gh-open-pr").write_text("42\n")
    res = _run(env)
    assert res.returncode == 0, res.stderr
    calls = _gh_calls(home)
    assert calls, "expected a gh pr lookup for the target"
    for c in calls:
        assert f"--repo {DEMO_SLUG}" in c
        assert FACTORY_SLUG not in c
    lookup = calls[0]
    assert lookup.startswith("pr list") and f"--head card/{CARD}" in lookup and "--base develop" in lookup
    assert "existing PR #42" in res.stdout
    w = _wrapper(home)
    assert f"export FACTORY_TARGET_REPO={DEMO_SLUG}" in w
    assert "export FACTORY_TARGET_BASE=develop" in w
    assert f'export FACTORY_WORKTREE="{tmp_path}/wt/plumerize/{CARD}"' in w
    _assert_no_force(home)


def test_target_card_without_pr(tmp_path):
    home, env = _setup(tmp_path, "Repo: jaingxyz/plumerize. ")
    res = _run(env)
    assert res.returncode == 0, res.stderr
    assert "no open PR" in res.stdout
    assert f"export FACTORY_TARGET_REPO={DEMO_SLUG}" in _wrapper(home)
    _assert_no_force(home)


def test_unlisted_target_refused(tmp_path):
    home, env = _setup(tmp_path, "Repo: someone/else. ")
    res = _run(env)
    assert res.returncode != 0
    assert not (home / ".hermes" / "scripts" / f"fj-{CARD}-hermes-r1.sh").exists()
    assert _gh_calls(home) == []
