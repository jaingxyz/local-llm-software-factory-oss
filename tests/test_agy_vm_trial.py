"""factory-67: agy --dangerously-skip-permissions only inside the isolated Tart VM.

Mocks only: no tart, no VM, no real agy, no network. The in-guest script (GUEST_SCRIPT) is
executed locally against a fake agy and real git, with the ``tart exec`` prefix stripped, so
the bundle round trip (host -> guest clone -> commits -> bundle -> host fast-forward) is real.
"""
from __future__ import annotations

import dataclasses
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from factory import autonomy_guest as guest
from factory.runner import agy_safe, agy_vm

ROOT = Path(__file__).resolve().parents[1]
JOB_SH = ROOT / "ops" / "hermes" / "factory-job.sh"
CARD = "factory-990-vmtrial"
TART = "/fake/tart"
GOOD_PS = (f"{TART} run --net-fd=3 --no-clipboard --no-audio --no-usb-accessories "
           f"--no-graphics {guest.VM_NAME}\n")
GIT = shutil.which("git")

FLAGS_VM = ("version: 1\nantigravity: trial            # S4 off|trial|on\n"
            "parallel_slots: shadow       # factory-62 off|shadow|on\n"
            "agy_skip_permissions: vm   # factory-67 off|vm\n")


def _git(cwd, *a):
    return subprocess.run([GIT, *a], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Fake home with a canonical worktree (real git repo), an installed checkout $R, task file."""
    home = tmp_path / "home"
    wt = home / "code" / "factory-wt" / CARD
    wt.mkdir(parents=True)
    _git(wt, "init", "-q", "-b", f"card/{CARD}")
    _git(wt, "config", "user.email", "t@example.invalid")
    _git(wt, "config", "user.name", "t")
    (wt / "README.md").write_text("hi\n")
    (wt / "config").mkdir()
    (wt / "config" / "factory-flags.yaml").write_text("agy_skip_permissions: off\n")
    _git(wt, "add", "-A")
    _git(wt, "commit", "-qm", "base")
    repo = tmp_path / "R"
    (repo / "config").mkdir(parents=True)
    (repo / "factory" / "runner").mkdir(parents=True)
    (repo / "factory" / "runner" / "scope.py").write_text("# factory-64\n")
    (repo / "config" / "factory-flags.yaml").write_text(FLAGS_VM)
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    (tasks / f"{CARD}.md").write_text(f"# {CARD}\nData class: O. Engine allowlist: claude, agy.\n")
    hh = tmp_path / "hermes"
    monkeypatch.setenv("HERMES_HOME", str(hh))
    inp = agy_vm.GateInput(card=CARD, round=2, engine="agy", repo=str(repo), worktree=str(wt),
                           cwd=str(wt), env_worktree=str(wt), tasks_dir=str(tasks),
                           scope_root=str(repo), home=str(home))
    return dataclasses.make_dataclass("Env", ["inp", "wt", "repo", "tasks", "hh", "home"])(
        inp, wt, repo, tasks, hh, home)


def _flags(repo):
    return (Path(repo) / "config" / "factory-flags.yaml").read_text()


def _flag(repo, name):
    from factory.flags import get_flag
    return get_flag(name, "?", path=str(Path(repo) / "config" / "factory-flags.yaml"))


# --- static gate -----------------------------------------------------------------------------

def test_gate_allows_only_when_every_rule_holds(env):
    st = agy_vm.read_state(env.inp)
    assert (st.mode, st.antigravity, st.scope_present, st.data_class) == ("vm", "trial", True, "O")
    d = agy_vm.static_gate(env.inp, st)
    assert d.allow, d.reason
    assert agy_vm.canary_misses(env.inp, st) == []


@pytest.mark.parametrize("change,needle,rollback", [
    (dict(engine="claude"), "not agy", False),
    (dict(cwd="HOME"), "outside the worktree", False),
    (dict(env_worktree=None), "FACTORY_WORKTREE", False),
    (dict(env_worktree="OTHER"), "FACTORY_WORKTREE", False),
    (dict(worktree="HOME", cwd="HOME"), "canonical", False),
    (dict(card="bad card"), "invalid card", False),
    (dict(scope_root=None), "SCOPE_ROOT", False),
    (dict(scope_root="HOME"), "SCOPE_ROOT", False),
])
def test_gate_refuses_scope_violations(env, change, needle, rollback):
    sub = {"HOME": str(env.home), "OTHER": str(env.home / "code" / "factory-wt" / "other")}
    inp = dataclasses.replace(env.inp, **{k: sub.get(v, v) if isinstance(v, str) else v
                                          for k, v in change.items()})
    d = agy_vm.static_gate(inp, agy_vm.read_state(env.inp))
    assert not d.allow and needle in d.reason and d.rollback is rollback


def test_gate_refuses_flag_states(env):
    st = agy_vm.read_state(env.inp)
    for ch, needle in ((dict(mode="off"), "is off"), (dict(antigravity="off"), "antigravity is off"),
                       (dict(scope_present=False), "factory-64"),
                       (dict(allowlist=["claude"]), "allowlist"), (dict(allowlist=None), "allowlist")):
        d = agy_vm.static_gate(env.inp, dataclasses.replace(st, **ch))
        assert not d.allow and needle in d.reason and not d.rollback


def test_class_p_is_a_guard_trip_even_with_override(env):
    (env.tasks / f"{CARD}.md").write_text(
        f"# {CARD}\nData class: P. Engine allowlist: agy.\nCloud coding override: the maintainer approved\n")
    st = agy_vm.read_state(env.inp)
    assert st.data_class == "P"
    d = agy_vm.static_gate(env.inp, st)
    assert not d.allow and d.rollback and "class-P" in d.reason


def test_flags_come_from_installed_checkout_not_worktree(env, monkeypatch):
    # The worktree (engine-writable) says vm; the installed checkout says off => off.
    (env.wt / "config" / "factory-flags.yaml").write_text(FLAGS_VM)
    (env.repo / "config" / "factory-flags.yaml").write_text("antigravity: trial\nagy_skip_permissions: off\n")
    monkeypatch.setenv("FACTORY_DATA_ROOT", str(env.wt))
    assert agy_vm.read_state(env.inp).mode == "off"
    assert agy_vm.run(env.inp, "/nonexistent") == agy_vm.RC_SAFE


def test_unknown_flag_value_reads_off(env):
    (env.repo / "config" / "factory-flags.yaml").write_text("antigravity: on\nagy_skip_permissions: on\n")
    assert agy_vm.read_state(env.inp).mode == "off"


def test_canary_detects_a_gate_that_stops_refusing(env, monkeypatch):
    st = agy_vm.read_state(env.inp)
    monkeypatch.setattr(agy_vm, "static_gate", lambda i, s: agy_vm.Decision(True, "broken"))
    misses = agy_vm.canary_misses(env.inp, st)
    assert "cwd outside worktree" in misses and "class P" in misses and "flag off" in misses


def test_canary_detects_broken_isolation_check(env, monkeypatch):
    monkeypatch.setattr(agy_vm.guest, "isolation_problem", lambda ps, vm=guest.VM_NAME: None)
    assert any(m.startswith("vm isolation") for m in agy_vm.canary_misses(env.inp, agy_vm.read_state(env.inp)))


# --- VM preconditions ------------------------------------------------------------------------

class R:
    def __init__(self, rc=0, out="", err=""):
        self.returncode, self.stdout, self.stderr = rc, out, err


def _vm_runner(ping=True, agy=True):
    def run(cmd, **kw):
        if cmd[:2] == [TART, "exec"] and "/bin/echo" in cmd:
            return R(0 if ping else 1, "PING\n" if ping else "")
        if cmd[:2] == [TART, "exec"] and "/bin/test" in cmd:
            assert cmd[-1] == agy_vm.GUEST_AGY
            return R(0 if agy else 1)
        raise AssertionError(cmd)
    return run


def test_vm_problem_cases():
    assert agy_vm.vm_problem(None) == "tart not found"
    assert "isolation" in agy_vm.vm_problem(TART, _vm_runner(), ps_output="")
    for bad in agy_vm.BAD_PS:
        assert "isolation" in agy_vm.vm_problem(TART, _vm_runner(), ps_output=bad)
    assert "guest agent" in agy_vm.vm_problem(TART, _vm_runner(ping=False), ps_output=GOOD_PS)
    assert "agy not installed" in agy_vm.vm_problem(TART, _vm_runner(agy=False), ps_output=GOOD_PS)
    assert agy_vm.vm_problem(TART, _vm_runner(), ps_output=GOOD_PS) is None


# --- VM run: the real guest script executed locally -------------------------------------------

def _fake_agy(tmp_path, body):
    p = tmp_path / "fake-agy"
    p.write_text("#!" + sys.executable + "\nimport json, os, sys, subprocess\n"
                 f"json.dump({{'argv': sys.argv[1:], 'cwd': os.getcwd(), 'home': os.environ.get('HOME')}}, "
                 f"open({str(tmp_path / 'agy-call.json')!r}, 'w'))\n" + body + "\n")
    p.chmod(0o755)
    return p


def _local_guest_runner(tmp_path, agy_path, calls):
    """Runs `tart exec ...` locally: ping/test answered, the guest python script run for real."""
    groot = tmp_path / "guest"

    def run(cmd, **kw):
        calls.append(cmd)
        if cmd[:2] == [TART, "exec"]:
            rest = cmd[2:]
            if rest[0] == "-i":
                rest = rest[1:]
            assert rest[0] == guest.VM_NAME
            rest = rest[1:]
            if rest[0] == "/bin/echo":
                return R(0, "PING\n")
            if rest[0] == "/bin/test":
                return R(0)
            assert rest[0] == guest.GUEST_PY and rest[1:3] == ["-I", "-c"]
            p = json.loads(kw["input"])
            assert agy_vm.SKIP_FLAG in p["argv"] and p["argv"][0] == agy_vm.GUEST_AGY
            p.update(git=GIT, agy=str(agy_path), root=str(groot), home=str(groot / "home"))
            p["argv"] = [str(agy_path)] + p["argv"][1:]
            return subprocess.run([sys.executable, "-I", "-c", rest[3]], input=json.dumps(p),
                                  capture_output=True, text=True, timeout=120)
        return subprocess.run(cmd, **kw)
    return run


def test_trial_applies_guest_commits_end_to_end(env, tmp_path):
    agy = _fake_agy(tmp_path, "open('new.py', 'w').write('x = 1\\n'); print('{\"ok\": true}')")
    (env.wt.parent / "prompt").write_text("build it")
    calls = []
    base = _git(env.wt, "rev-parse", "HEAD")
    rc = agy_vm.run(env.inp, str(env.wt.parent / "prompt"), runner=_local_guest_runner(tmp_path, agy, calls),
                    tart=TART, ps_output=GOOD_PS)
    assert rc == agy_vm.RC_APPLIED
    assert (env.wt / "new.py").read_text() == "x = 1\n"
    assert _git(env.wt, "rev-parse", "HEAD~1") == base
    assert _git(env.wt, "status", "--porcelain") == ""
    call = json.loads((tmp_path / "agy-call.json").read_text())
    assert call["argv"][:2] == ["-p", "build it"]
    assert agy_vm.SKIP_FLAG in call["argv"] and "--sandbox" in call["argv"]
    assert call["cwd"].startswith(str(tmp_path / "guest")) and call["home"] == str(tmp_path / "guest" / "home")
    # agy (with the skip flag) was never a host command; only tart exec / git ran on the host.
    assert all(c[0] in (TART, "git") for c in calls)
    assert _flag(env.repo, agy_vm.FLAG) == "vm"  # no rollback


def test_failed_trial_rolls_back_and_leaves_worktree(env, tmp_path):
    agy = _fake_agy(tmp_path, "open('half.py', 'w').write('x'); sys.exit(3)")
    (env.wt.parent / "prompt").write_text("p")
    base = _git(env.wt, "rev-parse", "HEAD")
    rc = agy_vm.run(env.inp, str(env.wt.parent / "prompt"), runner=_local_guest_runner(tmp_path, agy, []),
                    tart=TART, ps_output=GOOD_PS)
    assert rc == agy_vm.RC_ROLLED_BACK
    assert _git(env.wt, "rev-parse", "HEAD") == base and not (env.wt / "half.py").exists()
    for name, value in agy_vm.ROLLBACK_FLAGS:
        assert _flag(env.repo, name) == value
    reports = list((env.hh / "handoffs" / "reports").glob("*-agy-skip-permissions-rollback.md"))
    assert reports and "failed VM trial" in reports[0].read_text()
    assert list((env.hh / "backups").glob("factory-flags.yaml.bak-*"))
    rows = [json.loads(x) for x in (env.hh / "state" / "agy-skip-permissions.jsonl").read_text().splitlines()]
    assert [r["event"] for r in rows] == ["trial", "rollback"]


def test_guest_commit_touching_flags_is_rejected(env, tmp_path):
    agy = _fake_agy(tmp_path, "open('config/factory-flags.yaml', 'a').write('agy_skip_permissions: vm\\n')")
    (env.wt.parent / "prompt").write_text("p")
    base = _git(env.wt, "rev-parse", "HEAD")
    rc = agy_vm.run(env.inp, str(env.wt.parent / "prompt"), runner=_local_guest_runner(tmp_path, agy, []),
                    tart=TART, ps_output=GOOD_PS)
    assert rc == agy_vm.RC_ROLLED_BACK and _git(env.wt, "rev-parse", "HEAD") == base


def test_guest_commit_renaming_flags_is_rejected(env, tmp_path):
    # Rename detection would list only the new name; --no-renames must still flag the old one.
    agy = _fake_agy(tmp_path, "import os; os.rename('config/factory-flags.yaml', 'config/moved.yaml')")
    (env.wt.parent / "prompt").write_text("p")
    base = _git(env.wt, "rev-parse", "HEAD")
    rc = agy_vm.run(env.inp, str(env.wt.parent / "prompt"), runner=_local_guest_runner(tmp_path, agy, []),
                    tart=TART, ps_output=GOOD_PS)
    assert rc == agy_vm.RC_ROLLED_BACK and _git(env.wt, "rev-parse", "HEAD") == base
    rows = [json.loads(x) for x in (env.hh / "state" / "agy-skip-permissions.jsonl").read_text().splitlines()]
    assert any("protected path" in str(r.get("reason")) for r in rows)


def test_rollback_marker_survives_a_reverted_flags_file(env, monkeypatch):
    monkeypatch.setenv("FACTORY_WORKTREE", str(env.wt))
    fp = env.repo / "config" / "factory-flags.yaml"
    enabled = fp.read_text()
    assert agy_vm.static_gate(env.inp, agy_vm.read_state(env.inp)).allow
    assert agy_vm.main(["rollback", "--repo", str(env.repo)]) == 0
    assert os.path.exists(agy_vm.kill_marker_path())
    fp.write_text(enabled)  # e.g. `git checkout -- config/factory-flags.yaml` of the uncommitted rollback
    d = agy_vm.static_gate(env.inp, agy_vm.read_state(env.inp))
    assert not d.allow and "rolled back" in d.reason and not d.rollback
    assert agy_vm.run(env.inp, "/nonexistent", tart=TART, ps_output=GOOD_PS) == agy_vm.RC_SAFE
    # soak-promote refuses while the marker is present, even from a clean shadow soak.
    shadow = env.hh / "shadow.jsonl"
    _rows(shadow, 30, 30)
    assert agy_vm.main(["soak-promote", "--repo", str(env.repo), "--shadow", str(shadow)]) == 2
    assert _flag(env.repo, "parallel_slots") != "on"
    # Only a deliberate enable clears it.
    assert agy_vm.main(["enable", "--repo", str(env.repo)]) == 0
    assert not os.path.exists(agy_vm.kill_marker_path())
    assert agy_vm.static_gate(env.inp, agy_vm.read_state(env.inp)).allow


def test_noop_trial_is_not_a_failure(env, tmp_path):
    agy = _fake_agy(tmp_path, "pass")
    (env.wt.parent / "prompt").write_text("p")
    rc = agy_vm.run(env.inp, str(env.wt.parent / "prompt"), runner=_local_guest_runner(tmp_path, agy, []),
                    tart=TART, ps_output=GOOD_PS)
    assert rc == agy_vm.RC_APPLIED and _flag(env.repo, agy_vm.FLAG) == "vm"


def test_vm_crash_mid_trial_rolls_back(env, tmp_path):
    def boom(cmd, **kw):
        if "-i" in cmd:
            raise OSError("pipe broke")
        return _local_guest_runner(tmp_path, tmp_path / "none", [])(cmd, **kw)
    (env.wt.parent / "prompt").write_text("p")
    assert agy_vm.run(env.inp, str(env.wt.parent / "prompt"), runner=boom, tart=TART,
                      ps_output=GOOD_PS) == agy_vm.RC_ROLLED_BACK


def test_vm_unavailable_uses_safe_path_without_rollback(env):
    assert agy_vm.run(env.inp, "/nonexistent", tart=TART, ps_output="",
                      runner=_vm_runner()) == agy_vm.RC_SAFE
    assert _flag(env.repo, agy_vm.FLAG) == "vm"


def test_scope_refusal_uses_safe_path_without_rollback(env):
    inp = dataclasses.replace(env.inp, cwd=str(env.home))
    assert agy_vm.run(inp, "/nonexistent", tart=TART, ps_output=GOOD_PS, runner=_vm_runner()) == agy_vm.RC_SAFE
    assert _flag(env.repo, agy_vm.FLAG) == "vm"


def test_class_p_trip_rolls_back(env):
    (env.tasks / f"{CARD}.md").write_text(f"# {CARD}\nData class: P. Engine allowlist: agy.\n")
    assert agy_vm.run(env.inp, "/nonexistent", tart=TART, ps_output=GOOD_PS,
                      runner=_vm_runner()) == agy_vm.RC_ROLLED_BACK
    assert _flag(env.repo, agy_vm.FLAG) == "off" and _flag(env.repo, "antigravity") == "off"


def test_refusal_miss_rolls_back(env, monkeypatch):
    monkeypatch.setattr(agy_vm, "static_gate", lambda i, s: agy_vm.Decision(True, "broken"))
    assert agy_vm.run(env.inp, "/nonexistent", tart=TART, ps_output=GOOD_PS,
                      runner=_vm_runner()) == agy_vm.RC_ROLLED_BACK
    assert _flag(env.repo, "parallel_slots") == "off"


def test_flag_off_does_nothing(env):
    (env.repo / "config" / "factory-flags.yaml").write_text("agy_skip_permissions: off\n")
    def no_calls(*a, **k):
        raise AssertionError("no VM access when the flag is off")
    assert agy_vm.run(env.inp, "/nonexistent", runner=no_calls) == agy_vm.RC_SAFE
    assert not (env.hh / "state").exists()


def test_skip_flag_only_in_guest_argv():
    argv = agy_vm.guest_agy_argv(agy_vm.GUEST_AGY, "p")
    assert agy_safe.has_skip_flag(argv) and argv[0].startswith(guest.GUEST_HOME)
    # The host-side safe argv is unchanged (factory-62): no skip flag.
    assert not agy_safe.has_skip_flag(agy_safe.build_argv("p", "/s")[3:])
    src = (ROOT / "factory" / "runner" / "agy_vm.py").read_text()
    assert src.count("SKIP_FLAG, \"--sandbox\"") == 1


# --- rollback / enable / soak ---------------------------------------------------------------

def test_set_flags_keeps_comments_and_appends(tmp_path):
    p = tmp_path / "f.yaml"
    p.write_text("antigravity: trial    # S4 off|trial|on\nparallel_slots: on  # c\n")
    ch = agy_vm.set_flags(str(p), agy_vm.ROLLBACK_FLAGS, backup_dir=str(tmp_path / "b"))
    t = p.read_text()
    assert "antigravity: off    # S4 off|trial|on" in t and "parallel_slots: off  # c" in t
    assert "agy_skip_permissions: off" in t and len(ch) == 3
    assert len(list((tmp_path / "b").iterdir())) == 1
    assert agy_vm.set_flags(str(p), agy_vm.ROLLBACK_FLAGS, backup_dir=str(tmp_path / "b")) == []


def test_rollback_is_one_command(env, capsys):
    assert agy_vm.main(["rollback", "--repo", str(env.repo)]) == 0
    for name, value in agy_vm.ROLLBACK_FLAGS:
        assert _flag(env.repo, name) == value
    assert "rollback:" in capsys.readouterr().out


def test_real_flags_file_rolls_back_cleanly(tmp_path):
    p = tmp_path / "factory-flags.yaml"
    shutil.copy(ROOT / "config" / "factory-flags.yaml", p)
    agy_vm.set_flags(str(p), agy_vm.ENABLE_FLAGS)
    from factory.flags import get_flag
    assert [get_flag(n, "?", path=str(p)) for n, _ in agy_vm.ENABLE_FLAGS] == ["vm", "trial", "shadow"]
    agy_vm.set_flags(str(p), agy_vm.ROLLBACK_FLAGS)
    assert [get_flag(n, "?", path=str(p)) for n, _ in agy_vm.ROLLBACK_FLAGS] == ["off", "off", "off"]
    # Everything else is byte-identical to the committed file.
    assert p.read_text() == (ROOT / "config" / "factory-flags.yaml").read_text()


def test_committed_default_is_off():
    from factory.flags import get_flag
    assert get_flag(agy_vm.FLAG, "?", path=str(ROOT / "config" / "factory-flags.yaml")) == "off"


def test_enable_requires_scope_gate(env, tmp_path):
    bare = tmp_path / "bare"
    (bare / "config").mkdir(parents=True)
    (bare / "config" / "factory-flags.yaml").write_text("agy_skip_permissions: off\n")
    assert agy_vm.main(["enable", "--repo", str(bare)]) == 2
    assert _flag(bare, agy_vm.FLAG) == "off"
    (env.repo / "config" / "factory-flags.yaml").write_text("antigravity: off\nparallel_slots: off\n")
    assert agy_vm.main(["enable", "--repo", str(env.repo)]) == 0
    assert (_flag(env.repo, agy_vm.FLAG), _flag(env.repo, "antigravity"), _flag(env.repo, "parallel_slots")) \
        == ("vm", "trial", "shadow")


def _rows(path, n, hours, reason="second slot: busy", starts=1):
    with open(path, "w") as f:
        for i in range(n):
            f.write(json.dumps({"row_type": "parallel_slots", "mode": "shadow", "ts": 1000 + i * hours * 3600 / max(n - 1, 1),
                                "slots_used": 1, "reason": reason, "would_start": i < starts}) + "\n")
        f.write(json.dumps({"row_type": "s7", "mode": "rust-shadow", "ts": 0}) + "\n")


def test_soak_check(tmp_path):
    p = tmp_path / "shadow.jsonl"
    assert not agy_vm.soak_check(str(p))[0]
    _rows(p, 5, 30)
    assert "< 20" in agy_vm.soak_check(str(p))[1]
    _rows(p, 30, 2)
    assert "span" in agy_vm.soak_check(str(p))[1]
    _rows(p, 30, 30, reason="agent running; process list unavailable (fail closed)")
    assert "failed closed" in agy_vm.soak_check(str(p))[1]
    _rows(p, 30, 30, starts=0)
    clean, why = agy_vm.soak_check(str(p))
    assert not clean and "idle soak" in why
    _rows(p, 30, 30)
    assert agy_vm.soak_check(str(p))[0]


def test_soak_promote_only_from_clean_shadow(env, tmp_path):
    p = tmp_path / "shadow.jsonl"
    _rows(p, 5, 1)
    assert agy_vm.main(["soak-promote", "--repo", str(env.repo), "--shadow", str(p)]) == 2
    assert _flag(env.repo, "parallel_slots") == "shadow"
    _rows(p, 30, 30)
    (env.repo / "config" / "factory-flags.yaml").write_text("parallel_slots: off\n")
    assert agy_vm.main(["soak-promote", "--repo", str(env.repo), "--shadow", str(p)]) == 2
    (env.repo / "config" / "factory-flags.yaml").write_text("parallel_slots: shadow  # c\n")
    assert agy_vm.main(["soak-promote", "--repo", str(env.repo), "--shadow", str(p)]) == 0
    assert _flag(env.repo, "parallel_slots") == "on"
    assert agy_vm.main(["rollback", "--repo", str(env.repo)]) == 0
    assert _flag(env.repo, "parallel_slots") == "off"


def test_gate_cli(env, monkeypatch, capsys):
    monkeypatch.setenv("FACTORY_WORKTREE", str(env.wt))
    monkeypatch.setattr(agy_vm.os.path, "expanduser",
                        lambda p: p.replace("~", str(env.home), 1) if p.startswith("~") else p)
    rc = agy_vm.main(["gate", "--card", CARD, "--round", "2", "--engine", "agy", "--repo", str(env.repo),
                      "--worktree", str(env.wt), "--tasks-dir", str(env.tasks), "--cwd", str(env.wt),
                      "--scope-root", str(env.repo)])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0 and out["allow"] and out["canary_misses"] == []


# --- factory-job.sh agy branch with a stubbed agy_vm ------------------------------------------

def _branch() -> str:
    sh = JOB_SH.read_text()
    start = sh.index('  if [ "$engine" = agy ]; then')
    end = sh.index('  elif [ -n "$SCOPE_ROOT" ]; then')
    return sh[start:end] + "  fi\n"


def _run_job_branch(tmp_path, vm_rc):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "agy").write_text(f"#!/bin/sh\necho \"$@\" > {tmp_path / 'agy-argv'}\necho '{{}}'\n")
    (bindir / "agy").chmod(0o755)
    py = bindir / "py"
    py.write_text(f"#!/bin/sh\nif [ \"$1 $2\" = \"-m factory.runner.agy_vm\" ]; then echo \"$@\" > {tmp_path / 'vm-argv'}; "
                  f"exit {vm_rc}; fi\nexec {sys.executable} \"$@\"\n")
    py.chmod(0o755)
    wt = tmp_path / "wt"
    wt.mkdir()
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    (jobs / "c.r1.prompt").write_text("build")
    script = ("set -u\n"
              f"PATH={bindir}:$PATH\nPY={str(py)!r}; WT={str(wt)!r}; R={str(ROOT)!r}; T={str(tmp_path)!r}; "
              f"J={str(jobs)!r}; S={str(jobs / 'c.r1')!r}; P={str(jobs / 'c.r1.prompt')!r}; "
              f"card=c; round=1; engine=agy; log={str(jobs / 'c.r1.log')!r}; SCOPE_ROOT={str(ROOT)!r}\n"
              f"rep(){{ echo \"REP $*\" >> {str(tmp_path / 'rep.log')!r}; }}\n"
              + _branch() + 'echo "ERC=$erc"\n')
    res = subprocess.run(["bash", "-c", script], cwd=str(ROOT), capture_output=True, text=True, timeout=60,
                         env=dict(os.environ, PYTHONPATH=str(ROOT), PYTHONDONTWRITEBYTECODE="1", PWD=str(ROOT)))
    rep = (tmp_path / "rep.log").read_text() if (tmp_path / "rep.log").exists() else ""
    agy = (tmp_path / "agy-argv").read_text() if (tmp_path / "agy-argv").exists() else None
    return res, rep, agy, (tmp_path / "vm-argv").read_text()


def test_job_vm_trial_applied_skips_host_agy(tmp_path):
    res, rep, agy, vm = _run_job_branch(tmp_path, 0)
    assert "ERC=0" in res.stdout and "AGY VM TRIAL applied" in res.stdout, res.stdout + res.stderr
    assert agy is None and not rep
    assert f"--repo {ROOT}" in vm and "--engine agy" in vm and f"--worktree {tmp_path / 'wt'}" in vm
    assert f"--scope-root {ROOT}" in vm
    # --cwd is the job's own cwd (captured before the `cd "$WT"` subshell), not $WT.
    assert f"--cwd {ROOT} " in vm and f"--cwd {tmp_path / 'wt'}" not in vm


@pytest.mark.parametrize("vm_rc", [10, 1, 2])
def test_job_vm_not_used_runs_safe_command(tmp_path, vm_rc):
    res, rep, agy, _ = _run_job_branch(tmp_path, vm_rc)
    assert "ERC=0" in res.stdout, res.stdout + res.stderr
    assert agy is not None and not agy_safe.has_skip_flag(agy.split())
    assert "--mode accept-edits --sandbox --settings" in agy and not rep


def test_job_vm_rolled_back_pings_and_runs_safe_command(tmp_path):
    res, rep, agy, _ = _run_job_branch(tmp_path, 11)
    assert "needs-action" in rep and "rolled back" in rep
    assert agy is not None and not agy_safe.has_skip_flag(agy.split())


def test_no_host_shell_line_runs_agy_with_skip_flag():
    for f in list((ROOT / "ops").rglob("*.sh")) + list((ROOT / "scripts").rglob("*.sh")):
        for line in f.read_text(errors="replace").splitlines():
            if "agy " in line and not line.lstrip().startswith("#"):
                assert "--dangerously-skip-permissions" not in line, f"{f}: {line}"
