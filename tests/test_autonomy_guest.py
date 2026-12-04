"""Tests: guest-suite gate (factory-57).

Relevance (directive / changed paths), merge decision, isolation check,
the stubbed ``tart exec`` run, the CLI exit code used by factory-job.sh, and
the wiring in factory-job.sh / cards.py / factory-merge-pr.sh.
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import List

import pytest

from factory import autonomy_guest as ag
from factory.autonomy_guest import (
    GuestResult,
    gate,
    guest_relevance,
    is_guest_relevant,
    isolation_problem,
    merge_allowed,
    run_guest_suite,
    should_block_merge,
)

REPO = Path(__file__).resolve().parent.parent
TART = "/fake/tart.app/Contents/MacOS/tart"
GOOD_PS = (
    "/usr/bin/python3 offline_vm_headless.py\n"
    f"{TART} run --net-fd=3 --no-clipboard --no-audio --no-usb-accessories "
    "--no-graphics factory-isolated-macos\n"
    f"{TART} exec factory-isolated-macos /bin/echo PING\n"
)


# ---------------------------------------------------------------------------
# Relevance
# ---------------------------------------------------------------------------


class TestRelevance:
    @pytest.mark.parametrize("text", [
        "Guest suite: required",
        "Repo: x\nGuest-suite: must pass\n",
        "- **Guest suite:** required",
    ])
    def test_card_directive(self, text: str) -> None:
        assert guest_relevance(card_text=text) == "card says guest suite required"

    def test_pr_body_directive(self) -> None:
        assert guest_relevance(pr_body="Guest suite: required") == "PR says guest suite required"

    @pytest.mark.parametrize("text", [
        "factory-57 orchestrator autonomy policy",
        "When the card says the guest suite must pass, run it.",  # prose, not a directive
        "VM isolation stays discard-only",  # free-text VM/toolchain mentions do not count
        "toolchain update",
        "Guest suite: optional",
    ])
    def test_free_text_not_relevant(self, text: str) -> None:
        assert not is_guest_relevant(card_text=text)

    @pytest.mark.parametrize("path", [
        "guest-agent/main.py",
        "ops/hermes/factory-vm-headless.sh",
        "factory/toolchain.py",
        "scripts/tart_exec.py",
        "tests/test_toolchain.py",
        "factory/autonomy_guest.py",
    ])
    def test_guest_paths(self, path: str) -> None:
        assert is_guest_relevant(changed_paths=["README.md", path])

    @pytest.mark.parametrize("path", [
        "ops/hermes/factory-boot-recover.sh",
        "factory/kanban/orchestrator.py",
        "scripts/restart-mlx.sh",  # "tart" inside "restart" is not a token
        "docs/vmstat.md",
    ])
    def test_non_guest_paths(self, path: str) -> None:
        assert not is_guest_relevant(changed_paths=[path])


# ---------------------------------------------------------------------------
# Merge decision
# ---------------------------------------------------------------------------


class TestMergeDecision:
    def test_not_relevant_never_blocks(self) -> None:
        assert should_block_merge(None) is False
        assert should_block_merge(GuestResult("skip", "not guest-relevant")) is False
        assert merge_allowed("APPROVE", 0, GuestResult("skip", "")) is True

    @pytest.mark.parametrize("state", ["fail", "blocked"])
    def test_relevant_and_red_blocks(self, state: str) -> None:
        g = GuestResult(state, "red", rc=1)
        assert should_block_merge(g) is True
        assert merge_allowed("APPROVE", 0, g) is False

    def test_relevant_and_green_allows(self) -> None:
        assert merge_allowed("APPROVE", 0, GuestResult("pass", "ok", rc=0)) is True

    def test_needs_approve_and_host_green(self) -> None:
        g = GuestResult("pass", "ok", rc=0)
        assert merge_allowed("CHANGES REQUESTED", 0, g) is False
        assert merge_allowed("APPROVE", 1, g) is False


# ---------------------------------------------------------------------------
# Isolation check
# ---------------------------------------------------------------------------


class TestIsolation:
    def test_supervisor_flags_ok(self) -> None:
        assert isolation_problem(GOOD_PS) is None

    def test_not_running(self) -> None:
        assert "no running" in isolation_problem("/bin/zsh\n")

    @pytest.mark.parametrize("extra", ["--dir=src:/x", "--net-bridged=en0", "--net-softnet", "--vnc"])
    def test_extra_flags_rejected(self, extra: str) -> None:
        ps = GOOD_PS.replace("--no-graphics", f"--no-graphics {extra}")
        assert "unexpected" in isolation_problem(ps)

    @pytest.mark.parametrize("flag", ["--no-clipboard", "--no-audio", "--no-usb-accessories", "--no-graphics"])
    def test_missing_flag_rejected(self, flag: str) -> None:
        assert "missing" in isolation_problem(GOOD_PS.replace(f" {flag}", ""))

    def test_nat_rejected(self) -> None:
        assert "net-fd" in isolation_problem(GOOD_PS.replace("--net-fd=3 ", ""))


# ---------------------------------------------------------------------------
# run_guest_suite (stubbed runner: no tart, no VM)
# ---------------------------------------------------------------------------


class FakeRunner:
    def __init__(self, *, ping_ok: bool = True, guest_rc: int = 0, guest_stdout: str | None = None):
        self.calls: List[list] = []
        self.ping_ok, self.guest_rc, self.guest_stdout = ping_ok, guest_rc, guest_stdout

    def __call__(self, argv, **kw):
        self.calls.append(list(argv))
        if argv[0] == "git" and "rev-parse" in argv:
            return SimpleNamespace(returncode=0, stdout="abc123\n", stderr="")
        if argv[0] == "git" and "bundle" in argv:
            Path(argv[-2]).write_bytes(b"bundle")
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if argv[0] == "git" and "diff" in argv:
            return SimpleNamespace(returncode=0, stdout="factory/toolchain.py\n", stderr="")
        if argv[0] == TART and "/bin/echo" in argv:
            return SimpleNamespace(returncode=0 if self.ping_ok else 1,
                                   stdout="PING\n" if self.ping_ok else "", stderr="")
        if argv[0] == TART:
            payload = json.loads(kw["input"])
            assert payload["sha"] == "abc123" and payload["bundle_b64"]
            out = self.guest_stdout if self.guest_stdout is not None else json.dumps(
                {"returncode": self.guest_rc, "tail": f"1 failed, 9 passed" if self.guest_rc else "10 passed"})
            return SimpleNamespace(returncode=0, stdout=out + "\n", stderr="")
        raise AssertionError(f"unexpected command {argv}")


class TestRunGuestSuite:
    def test_green(self) -> None:
        r = FakeRunner()
        res = run_guest_suite("/wt", "c", tart=TART, runner=r, ps_output=GOOD_PS)
        assert (res.state, res.rc, res.ok) == ("pass", 0, True)

    def test_red_blocks(self) -> None:
        res = run_guest_suite("/wt", "c", tart=TART, runner=FakeRunner(guest_rc=1), ps_output=GOOD_PS)
        assert (res.state, res.rc) == ("fail", 1)
        assert "1 failed" in res.reason
        assert should_block_merge(res)

    def test_only_tart_exec_touches_vm(self) -> None:
        r = FakeRunner()
        run_guest_suite("/wt", "c", tart=TART, runner=r, ps_output=GOOD_PS)
        tart_calls = [c for c in r.calls if c[0] == TART]
        assert len(tart_calls) == 2
        for c in tart_calls:
            assert c[1] == "exec"
            assert "factory-isolated-macos" in c
            assert not any(a.startswith(("--net", "--dir", "--vnc")) for a in c)

    def test_tart_missing_fails_closed(self, monkeypatch) -> None:
        monkeypatch.setattr(ag, "find_tart", lambda env=None: None)
        res = run_guest_suite("/wt", "c", runner=FakeRunner(), ps_output=GOOD_PS)
        assert res.state == "blocked" and should_block_merge(res)

    def test_isolation_mismatch_fails_closed(self) -> None:
        r = FakeRunner()
        res = run_guest_suite("/wt", "c", tart=TART, runner=r,
                              ps_output=GOOD_PS.replace("--no-clipboard", "--dir=a:/b"))
        assert res.state == "blocked" and "isolation" in res.reason
        assert not any(c[0] == TART for c in r.calls)

    def test_guest_agent_down_fails_closed(self) -> None:
        res = run_guest_suite("/wt", "c", tart=TART, runner=FakeRunner(ping_ok=False), ps_output=GOOD_PS)
        assert res.state == "blocked"

    def test_garbled_guest_output_fails_closed(self) -> None:
        res = run_guest_suite("/wt", "c", tart=TART, runner=FakeRunner(guest_stdout="Traceback"),
                              ps_output=GOOD_PS)
        assert res.state == "blocked"


class TestGate:
    def test_skip_when_not_relevant(self) -> None:
        def runner(argv, **kw):
            return SimpleNamespace(returncode=0, stdout="docs/x.md\n", stderr="")

        def suite(*a, **k):
            raise AssertionError("guest suite must not run")

        res = gate(card="c", worktree="/wt", base="b", runner=runner, suite=suite)
        assert res.state == "skip" and res.ok

    def test_relevant_and_red_blocks(self) -> None:
        res = gate(card="c", worktree="/wt", base="b", runner=FakeRunner(),
                   suite=lambda wt, card, runner: GuestResult("fail", "guest suite failed rc=1", rc=1))
        assert res.state == "fail" and not res.ok
        assert "factory/toolchain.py" in res.reason

    def test_host_red_does_not_run_guest(self) -> None:
        def suite(*a, **k):
            raise AssertionError("guest suite must not run when host is red")

        res = gate(card="c", worktree="/wt", base="b", host_rc=1, runner=FakeRunner(), suite=suite)
        assert res.state == "blocked"


class TestCli:
    def _git(self, wt: Path, *args: str) -> None:
        subprocess.run(["git", "-C", str(wt), *args], check=True, capture_output=True,
                       env=dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
                                GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t"))

    def _repo(self, tmp_path: Path, path: str) -> Path:
        wt = tmp_path / "wt"
        wt.mkdir()
        self._git(wt, "init", "-q")
        (wt / "README.md").write_text("x")
        self._git(wt, "add", "-A")
        self._git(wt, "commit", "-qm", "base")
        self._git(wt, "tag", "base")
        (wt / path).parent.mkdir(parents=True, exist_ok=True)
        (wt / path).write_text("y")
        self._git(wt, "add", "-A")
        self._git(wt, "commit", "-qm", "change")
        return wt

    def test_cli_skip_exit_0(self, tmp_path: Path, capsys) -> None:
        wt = self._repo(tmp_path, "docs/note.md")
        assert ag.main(["gate", "--card", "c", "--worktree", str(wt), "--base", "base"]) == 0
        assert json.loads(capsys.readouterr().out)["state"] == "skip"

    def test_cli_relevant_without_tart_exit_1(self, tmp_path: Path, capsys, monkeypatch) -> None:
        monkeypatch.setattr(ag, "find_tart", lambda env=None: None)
        wt = self._repo(tmp_path, "guest-agent/main.py")
        assert ag.main(["gate", "--card", "c", "--worktree", str(wt), "--base", "base"]) == 1
        out = json.loads(capsys.readouterr().out)
        assert out["state"] == "blocked" and out["ok"] is False


# ---------------------------------------------------------------------------
# Orchestrator wiring
# ---------------------------------------------------------------------------


class TestWiring:
    def test_factory_job_runs_gate_before_review_and_gates_done(self) -> None:
        s = (REPO / "ops" / "hermes" / "factory-job.sh").read_text()
        i_tests = s.index("=== TESTS")
        i_gate = s.index("factory.autonomy_guest gate")
        i_review = s.index('run_review "$REVIEWER"')
        assert i_tests < i_gate < i_review
        assert 'guest=$guest review_route' in s
        assert ('if [ "$v" = APPROVE ] && [ $trc -eq 0 ] && '
                '{ [ "$guest" = pass ] || [ "$guest" = skip ]; }; then rep done') in s
        assert "[ -n \"$guest\" ] || guest=blocked" in s  # gate crash fails closed

    def test_blocked_guest_goes_to_needs_action_not_fix_round(self) -> None:
        s = (REPO / "ops" / "hermes" / "factory-job.sh").read_text()
        i_blocked = s.index('[ "$guest" = blocked ]; then rep needs-action')
        assert i_blocked < s.index('rep queued "fix round')

    def test_merge_script_refuses_red_guest(self) -> None:
        s = (REPO / "ops" / "hermes" / "factory-merge-pr.sh").read_text()
        assert s.index("guest=(fail|blocked)") < s.index('gh pr merge "$PR" --merge')


class TestKanbanState:
    def _state(self, tmp_path: Path, status: str):
        from factory.kanban.cards import derive_card_state
        tasks, jobs = tmp_path / "tasks", tmp_path / "jobs"
        tasks.mkdir()
        jobs.mkdir()
        (tasks / "c.md").write_text("# c\n")
        (jobs / "c.r1.status").write_text(status + "\n")
        (jobs / "c.r1.log").write_text("")
        return derive_card_state("c", str(tasks), str(jobs), set())

    def test_failed_guest_queues_fix_round(self, tmp_path: Path) -> None:
        st = self._state(tmp_path, "done engine=claude tests=0 guest=fail review_route=r verdict=APPROVE")
        assert st[0] == "changes-requested"
        assert "guest suite" in st[1]

    def test_blocked_guest_needs_human_not_fix_round(self, tmp_path: Path) -> None:
        st = self._state(tmp_path, "done engine=claude tests=0 guest=blocked review_route=r verdict=APPROVE")
        assert st[0] == "blocked"
        assert "guest gate blocked" in st[1]

    @pytest.mark.parametrize("guest", ["pass", "skip"])
    def test_green_guest_approved(self, tmp_path: Path, guest: str) -> None:
        st = self._state(tmp_path, f"done engine=claude tests=0 guest={guest} review_route=r verdict=APPROVE")
        assert st[0] == "approved"

    def test_pre57_status_without_guest_still_approved(self, tmp_path: Path) -> None:
        st = self._state(tmp_path, "done engine=claude tests=0 review_route=r verdict=APPROVE")
        assert st[0] == "approved"
