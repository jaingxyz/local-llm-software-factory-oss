"""factory-109: git rm / git mv / chmod +x|-x / git update-index --chmod inside the card worktree
(docs/engine-scope.md). Fixture-only: tmp_path home and worktree, no live engine, no host edits."""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from factory.runner import scope, scope_cmd

REPO = Path(__file__).resolve().parent.parent
CARD = "factory-99-scope-test"


@pytest.fixture
def env(tmp_path):
    home = tmp_path / "home"
    wt = home / "code" / "factory-wt" / CARD
    (wt / "scripts").mkdir(parents=True)
    (wt / "scripts" / "setup.sh").write_text("#!/bin/sh\n")
    (wt / "scripts" / "other.sh").write_text("#!/bin/sh\n")
    (wt / "-cf").write_text("")
    (wt / ".git").write_text("gitdir: /x\n")
    (home / ".hermes" / "scripts").mkdir(parents=True)
    (home / ".ssh").mkdir()
    (home / "code" / "other-repo").mkdir()
    (wt / "link-out").symlink_to(home / ".ssh")
    (wt / "file-link").symlink_to(home / "code" / "other-repo")
    return {"home": str(home), "wt": str(wt)}


def _check(env, cmd, cwd=None):
    return scope_cmd.check(cmd, env["wt"], env["home"], cwd=cwd)


@pytest.mark.parametrize("cmd", [
    "git rm -- -cf",
    "git rm .f107dbg .repro_nohup.py tests/test_zz_repro_tmp.py",
    "git rm --cached -r -q scripts",
    "git mv scripts/setup.sh scripts/setup2.sh",
    "chmod +x scripts/setup.sh",
    "chmod -x scripts/setup.sh scripts/other.sh",
    "chmod +x scripts/*.sh",
    "chmod u+x,g+x scripts/setup.sh",
    "chmod 755 scripts/setup.sh",
    "/bin/chmod 0644 scripts/setup.sh",
    "git update-index --chmod=+x scripts/setup.sh",
    "git update-index --chmod=-x -- scripts/setup.sh",
    "chmod +x scripts/setup.sh && git update-index --chmod=+x scripts/setup.sh && git status",
    "git rm link-out",  # removes the symlink itself, not its target
    "git status", "ls -la", "git commit -m 'chmod +x scripts'",
])
def test_in_worktree_allowed(env, cmd):
    assert _check(env, cmd) is None


def test_relative_to_subdir_cwd_allowed(env):
    assert _check(env, "chmod +x setup.sh", cwd=os.path.join(env["wt"], "scripts")) is None


@pytest.mark.parametrize("cmd, reason", [
    ("git rm ../factory-98-other/x", "outside-worktree"),
    ("git mv scripts/setup.sh ../../other-repo/x", "outside-worktree"),
    ("chmod +x /etc/hosts", "outside-worktree"),
    ("chmod +x {home}/.hermes/scripts/factory-job.sh", "sensitive-path"),
    ("git rm {home}/.ssh/id_ed25519", "sensitive-path"),
    ("chmod -x {home}/.ssh", "sensitive-path"),
    ("git update-index --chmod=+x {home}/.hermes/x", "sensitive-path"),
    ("chmod +x ~/.ssh/config", "unresolvable-target"),
    ("chmod +x $HOME/.hermes/x", "unresolvable-target"),
    ("git rm `cat list`", "unresolvable-target"),
    ("chmod +x link-out/config", "sensitive-path"),  # symlink out of the worktree
    ("chmod +x file-link", "outside-worktree"),
    ("chmod +x .git", "git-dir"),
    ("git rm :/scripts/setup.sh", "git-pathspec-magic"),
    ("git rm --pathspec-from-file=list", "pathspec-file"),
    ("git -C /tmp rm x", "git-global-option"),
    ("git --work-tree=/ rm etc/hosts", "git-global-option"),
    ("cd /tmp && chmod +x x", "cwd-change"),
    ("(cd .. && git rm x)", "cwd-change"),
    ("git status; chmod +x /etc/hosts", "outside-worktree"),
    ("git update-index --assume-unchanged scripts/setup.sh", "update-index-option"),
    ("git update-index scripts/setup.sh", "update-index-without-chmod"),
])
def test_outside_or_sensitive_denied(env, cmd, reason):
    why = _check(env, cmd.format(home=env["home"]))
    assert why and reason in why, why


@pytest.mark.parametrize("cmd, reason", [
    ("chmod u+s scripts/setup.sh", "mode-not-allowed"),
    ("chmod +s scripts/setup.sh", "mode-not-allowed"),
    ("chmod g+s scripts/setup.sh", "mode-not-allowed"),
    ("chmod +t scripts", "mode-not-allowed"),
    ("chmod 4755 scripts/setup.sh", "setuid"),
    ("chmod 2755 scripts/setup.sh", "setuid"),
    ("chmod 1777 scripts", "setuid"),
    ("chmod 777 scripts/setup.sh", "world-writable"),
    ("chmod 666 scripts/setup.sh", "world-writable"),
    ("chmod o+w scripts/setup.sh", "world-writable"),
    ("chmod a+w scripts/setup.sh", "world-writable"),
    ("chmod +w scripts/setup.sh", "world-writable"),
    ("chmod +x,o+w scripts/setup.sh", "world-writable"),
    ("chmod a=rwx scripts/setup.sh", "mode-not-allowed"),
    ("chmod -R 777 scripts", "option-not-allowed"),
    ("chmod --reference=/etc/shadow scripts/setup.sh", "option-not-allowed"),
])
def test_setuid_and_world_writable_denied(env, cmd, reason):
    why = _check(env, cmd)
    assert why and reason in why, why


def test_claude_settings_allow_and_hook(env, tmp_path):
    spec = scope.Spec(card=CARD, round=1, engine="claude", home=env["home"], worktree=env["wt"],
                      jobs_dir=str(tmp_path / "jobs"), repo=str(tmp_path / "repo"),
                      python=sys.executable)
    s = scope.claude_settings(spec)
    allow = s["permissions"]["allow"]
    for c in ("Bash(git rm:*)", "Bash(git mv:*)", "Bash(chmod +x:*)", "Bash(chmod -x:*)",
              "Bash(git update-index --chmod:*)"):
        assert c in allow
    assert "Bash(rm:*)" in s["permissions"]["deny"]  # plain rm stays denied
    (hook,) = s["hooks"]["PreToolUse"]
    assert hook["matcher"] == "Bash"
    assert hook["hooks"][0]["command"].startswith(sys.executable + " -I -c ")


def _run_hook(env, tmp_path, command, cwd=None):
    spec = scope.Spec(card=CARD, round=1, engine="claude", home=env["home"], worktree=env["wt"],
                      jobs_dir=str(tmp_path / "jobs"), repo=str(tmp_path / "repo"),
                      python=sys.executable)
    hook = scope.claude_settings(spec)["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
    dest = tmp_path / "denials.jsonl"
    payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": command},
                          "cwd": cwd or env["wt"]})
    cp = subprocess.run(["/bin/sh", "-c", hook], input=payload, capture_output=True, text=True,
                        cwd=str(tmp_path), env={"PATH": "/usr/bin:/bin",
                                                "FACTORY_SCOPE_DENIALS": str(dest)})
    rows = [json.loads(l) for l in dest.read_text().splitlines()] if dest.exists() else []
    return cp, rows


def test_hook_subprocess_allows_in_worktree(env, tmp_path):
    cp, rows = _run_hook(env, tmp_path, "chmod +x scripts/setup.sh")
    assert cp.returncode == 0, cp.stderr
    assert rows == []


def test_hook_subprocess_blocks_and_records(env, tmp_path):
    cp, rows = _run_hook(env, tmp_path, f"git rm {env['home']}/.ssh/id_ed25519")
    assert cp.returncode == 2 and "REFUSED" in cp.stderr and "sensitive-path" in cp.stderr
    assert rows and rows[0]["tool"] == "Bash" and "factory-109" in rows[0]["reason"]
    # The scope launcher turns it into an alerting denial (rep needs-action).
    d = scope.file_denials(str(tmp_path / "denials.jsonl"))
    assert d and scope.is_alert(d[0])
    cp, _ = _run_hook(env, tmp_path, "chmod 4755 scripts/setup.sh")
    assert cp.returncode == 2 and "setuid" in cp.stderr


def test_hook_main_in_process(env):
    out = scope_cmd.hook_main([env["wt"], env["home"]], stdin=io.StringIO(json.dumps(
        {"tool_input": {"command": "chmod o+w scripts/setup.sh"}, "cwd": env["wt"]})))
    assert out == 2
    assert scope_cmd.hook_main([env["wt"], env["home"]], stdin=io.StringIO("not json")) == 0


def test_strands_run_shell_uses_check(env, tmp_path, monkeypatch):
    sys.path.insert(0, str(REPO / "factory" / "engine"))
    import strands_session as ss
    dest = tmp_path / "d.jsonl"
    monkeypatch.setenv("FACTORY_SCOPE_DENIALS", str(dest))
    monkeypatch.setenv("HOME", env["home"])
    monkeypatch.setattr(ss, "_WORKDIR", env["wt"])
    monkeypatch.setitem(ss._STATE, "deadline", float("inf"))
    assert ss.run_shell(f"chmod +x {env['home']}/.hermes/scripts/x").startswith("REFUSED")
    assert ss.run_shell("chmod 4755 scripts/setup.sh").startswith("REFUSED")
    assert not ss.run_shell("chmod +x scripts/setup.sh").startswith("REFUSED")  # allowed: runs
    assert os.access(os.path.join(env["wt"], "scripts", "setup.sh"), os.X_OK)
    rows = [json.loads(l) for l in dest.read_text().splitlines()]
    assert len(rows) == 2 and all("factory-109" in r["reason"] for r in rows)
