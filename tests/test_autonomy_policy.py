"""Tests: autonomy-policy notify classifier (factory-57).

Covers factory/autonomy_policy.py (single source), the
ops/hermes/factory-autonomy-notify.py CLI that imports it, the policy yaml's
ping list, and ops/hermes/factory-report.sh end to end (fake curl, fake HOME):
ping for spend / isolation / round cap / test regressions, suppress routine
started / review / queued / done events, and fail open when the helper breaks.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from factory.autonomy_policy import REASONS, classify, decide


# ---------------------------------------------------------------------------
# classify() – ping reasons
# ---------------------------------------------------------------------------


class TestNewSpend:
    """Events that should ping for new spend."""

    @pytest.mark.parametrize(
        "summary",
        [
            "spend 0.03 on this card",
            "budget exceeded for card",
            "new cost: GPU hours",
            "paid cloud run requested",
            "cloud_cell=on requested",
            "billing account attached",
            "price cap raised",
            "costs $12.50 per run",
        ],
    )
    def test_spend_triggers_ping(self, summary: str) -> None:
        result = classify("factory-57", "started", summary)
        assert result == "new_spend"

    def test_spend_case_insensitive(self) -> None:
        result = classify("factory-57", "started", "NEW SPEND on gpu")
        assert result == "new_spend"


class TestSecurityOrIsolationChanges:
    """Events that should ping for security or isolation changes."""

    @pytest.mark.parametrize(
        "summary",
        [
            "isolated VM with --net-fd",
            "isolation relaxed for tart",
            "security policy updated",
            "clipboard enabled in VM",
            "vnc turned on",
            "shared folder added",
            "keychain credential copied",
            "filevault disabled",
            "usb-accessories allowed",
        ],
    )
    def test_security_triggers_ping(self, summary: str) -> None:
        result = classify("factory-57", "started", summary)
        assert result == "security_or_isolation_changes"


class TestRoundCapReached:
    """Events that should ping for round cap reached."""

    @pytest.mark.parametrize(
        "summary",
        [
            "no more automatic rounds",
            "round cap reached",
            "retry cap reached",
            "exceeded card cap",
            "runtime-cap exceeded",
            "runtime cap exceeded",
            "check_retry_cap",
            "cap reached",
        ],
    )
    def test_round_cap_triggers_ping(self, summary: str) -> None:
        result = classify("factory-57", "started", summary)
        assert result == "round_cap_reached"


class TestTestRegressions:
    """Events that should ping for test regressions."""

    @pytest.mark.parametrize(
        "summary",
        [
            "tests_rc=3",
            "rc=5",
            "10 failed",
            "failing tests detected",
            "suite failed",
            "host suite failed",
            "guest suite failed",
        ],
    )
    def test_tests_fail_triggers_ping(self, summary: str) -> None:
        result = classify("factory-57", "tests", summary)
        assert result == "test_regressions"

    @pytest.mark.parametrize(
        "summary",
        [
            "tests_rc=3",
            "rc=5",
            "10 failed",
        ],
    )
    def test_tests_fail_in_failure_events(self, summary: str) -> None:
        """Test regressions should also ping in needs-action/failed/blocked."""
        for event in ("needs-action", "failed", "blocked"):
            result = classify("factory-57", event, summary)
            assert result == "test_regressions", f"event={event}"


class TestRcZeroWins:
    """When rc=0 is present, tests should NOT be classified as failures."""

    @pytest.mark.parametrize(
        "summary",
        [
            "tests_rc=0",
            "rc=0",
        ],
    )
    def test_rc_zero_suppresses_fail(self, summary: str) -> None:
        result = classify("factory-57", "tests", summary)
        assert result is None

    def test_rc_zero_with_failed_text(self) -> None:
        """rc=0 should win even when 'failed' text is present."""
        result = classify("factory-57", "tests", "rc=0 3 failed")
        assert result is None


class TestSuppress:
    """Events that should be suppressed (ping=False)."""

    @pytest.mark.parametrize(
        "event,summary",
        [
            ("started", "r1 engine=claude worktree=/path/to/wt"),
            ("committed", "r1 engine=claude commits since base: abc123"),
            ("review", "r1 verdict=APPROVE tests_rc=0"),
            ("done", "APPROVED r1 engine=claude"),
            ("queued", "fix round r2 via same engine claude"),
            ("tests", "tests_rc=0"),
            ("tests", "5 passed"),
            ("review", "route=hermes-cron-claude-native"),
        ],
    )
    def test_suppressed_events(self, event: str, summary: str) -> None:
        result = classify("factory-57", event, summary)
        assert result is None


class TestCardNameNeverTriggers:
    """Card names like factory-57-orchestrator-autonomy-policy must never
    trigger a ping by themselves."""

    @pytest.mark.parametrize(
        "summary",
        [
            "factory-57-orchestrator-autonomy-policy started",
            "factory-46d-s8-cloud-cell-flag budget exceeded",
            "card/factory-45b-s7-rust-burst-stub",
        ],
    )
    def test_card_name_no_ping(self, summary: str) -> None:
        result = classify(summary, "started", "")
        assert result is None

    def test_card_id_inside_summary_path_no_ping(self) -> None:
        card = "factory-45b-s7-rust-budget-gate"
        summary = f"r1 verdict=APPROVE tests_rc=0 review=/jobs/{card}.r1.review.md"
        assert classify(card, "review", summary) is None
        assert classify(card, "review", summary + " budget raised") == "new_spend"


class TestExactPingList:
    """Words that used to over-ping must stay quiet (exact ping list)."""

    @pytest.mark.parametrize(
        "summary",
        ["token count 4096", "cost model refreshed", "quota ok", "rate-limit retry 2s",
         "sandbox mode enabled"],
    )
    def test_routine_words_suppressed(self, summary: str) -> None:
        assert classify("factory-57", "started", summary) is None

    def test_reasons_match_policy_yaml(self) -> None:
        import yaml
        path = os.path.join(os.path.dirname(__file__), "..", "ops", "hermes",
                            "factory-autonomy-policy.yaml")
        with open(path, encoding="utf-8") as f:
            doc = yaml.safe_load(f)
        assert tuple(doc["notify_gaurav_only_for"]) == REASONS
        assert doc["auto_merge"]["when"] == {
            "reviewer": "claude", "verdict": "APPROVE",
            "host_suite": "pass", "guest_suite": "pass_when_relevant"}


class TestDecide:
    """Test the decide() helper that wraps classify()."""

    def test_decide_ping_true(self) -> None:
        d = decide("factory-57", "started", "budget exceeded")
        assert d["ping"] is True
        assert d["reason"] == "new_spend"
        assert d["card"] == "factory-57"

    def test_decide_ping_false(self) -> None:
        d = decide("factory-57", "started", "r1 engine=claude")
        assert d["ping"] is False
        assert d["reason"] is None

    def test_decide_summary_truncated(self) -> None:
        long_summary = "x" * 500
        d = decide("factory-57", "started", long_summary)
        assert len(d["summary"]) <= 200


# ---------------------------------------------------------------------------
# CLI interface (ops/hermes/factory-autonomy-notify.py)
# ---------------------------------------------------------------------------


class TestCli:
    """Test the CLI interface of factory-autonomy-notify.py."""

    @pytest.fixture
    def notify_path(self) -> str:
        return os.path.join(
            os.path.dirname(__file__), "..", "ops", "hermes",
            "factory-autonomy-notify.py",
        )

    def test_cli_decide_spend(self, notify_path: str) -> None:
        result = subprocess.run(
            [sys.executable, notify_path, "decide", "factory-57", "started",
             "budget exceeded"],
            capture_output=True, text=True,
        )
        assert result.returncode == 0
        d = json.loads(result.stdout)
        assert d["ping"] is True
        assert d["reason"] == "new_spend"

    def test_cli_decide_suppress(self, notify_path: str) -> None:
        result = subprocess.run(
            [sys.executable, notify_path, "decide", "factory-57", "started",
             "r1 engine=claude"],
            capture_output=True, text=True,
        )
        assert result.returncode == 0
        d = json.loads(result.stdout)
        assert d["ping"] is False
        assert d["reason"] is None

    def test_cli_decide_tests_fail(self, notify_path: str) -> None:
        result = subprocess.run(
            [sys.executable, notify_path, "decide", "factory-57", "tests",
             "tests_rc=3"],
            capture_output=True, text=True,
        )
        assert result.returncode == 0
        d = json.loads(result.stdout)
        assert d["ping"] is True
        assert d["reason"] == "test_regressions"

    def test_cli_decide_round_cap(self, notify_path: str) -> None:
        result = subprocess.run(
            [sys.executable, notify_path, "decide", "factory-57", "started",
             "round cap reached"],
            capture_output=True, text=True,
        )
        assert result.returncode == 0
        d = json.loads(result.stdout)
        assert d["ping"] is True
        assert d["reason"] == "round_cap_reached"

    def test_cli_decide_security(self, notify_path: str) -> None:
        result = subprocess.run(
            [sys.executable, notify_path, "decide", "factory-57", "started",
             "isolated VM with --net-fd"],
            capture_output=True, text=True,
        )
        assert result.returncode == 0
        d = json.loads(result.stdout)
        assert d["ping"] is True
        assert d["reason"] == "security_or_isolation_changes"

    def test_cli_help_returns_2(self, notify_path: str) -> None:
        result = subprocess.run(
            [sys.executable, notify_path],
            capture_output=True, text=True,
        )
        assert result.returncode == 2

    def test_cli_decide_missing_args(self, notify_path: str) -> None:
        result = subprocess.run(
            [sys.executable, notify_path, "decide", "factory-57"],
            capture_output=True, text=True,
        )
        assert result.returncode == 2


# ---------------------------------------------------------------------------
# dry-run-log
# ---------------------------------------------------------------------------


class TestDryRunLog:
    """Test the dry-run-log CLI command."""

    @pytest.fixture
    def notify_path(self) -> str:
        return os.path.join(
            os.path.dirname(__file__), "..", "ops", "hermes",
            "factory-autonomy-notify.py",
        )

    def test_dry_run_log(self, notify_path: str, tmp_path: str) -> None:
        log_file = str(tmp_path / "report-sent.log")
        with open(log_file, "w") as f:
            f.write("2026-11-16 10:00:00 factory-57 started http=200\n")
            f.write("2026-11-16 10:01:00 factory-57 tests tests_rc=3 http=200\n")
            f.write("2026-11-16 10:02:00 factory-57 done http=200\n")
            f.write("2026-11-16 10:03:00 factory-57 started budget exceeded http=200\n")

        result = subprocess.run(
            [sys.executable, notify_path, "dry-run-log", log_file],
            capture_output=True, text=True,
        )
        assert result.returncode == 0
        d = json.loads(result.stdout)
        assert d["counts"]["ping"] == 2  # tests_rc=3 + budget exceeded
        assert d["counts"]["suppress"] == 2  # started + done
        assert d["ping_reasons"]["test_regressions"] == 1
        assert d["ping_reasons"]["new_spend"] == 1


class TestNotifyUsesRepoClassifier:
    """The notify CLI must import factory.autonomy_policy, not keep its own copy."""

    def test_no_duplicate_regexes(self) -> None:
        path = os.path.join(os.path.dirname(__file__), "..", "ops", "hermes",
                            "factory-autonomy-notify.py")
        src = open(path, encoding="utf-8").read()
        assert "re.compile" not in src
        assert "from factory import autonomy_policy" in src

    def test_cli_exit_3_when_classifier_missing(self, tmp_path) -> None:
        import shutil
        script = tmp_path / "factory-autonomy-notify.py"
        shutil.copy(os.path.join(os.path.dirname(__file__), "..", "ops", "hermes",
                                 "factory-autonomy-notify.py"), script)
        env = dict(os.environ, FACTORY_REPO=str(tmp_path), HOME=str(tmp_path),
                   PYTHONPATH="")
        r = subprocess.run([sys.executable, "-I", str(script), "decide", "c", "tests",
                            "rc=1"], capture_output=True, text=True, env=env)
        assert r.returncode == 3
        assert r.stdout == ""


# ---------------------------------------------------------------------------
# factory-report.sh end to end (fake HOME + fake curl; never touches the network)
# ---------------------------------------------------------------------------

REPO = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))
REPORT_SH = os.path.join(REPO, "ops", "hermes", "factory-report.sh")


@pytest.fixture
def report_env(tmp_path):
    home = tmp_path / "home"
    (home / ".hermes" / "secrets").mkdir(parents=True)
    (home / ".hermes" / "handoffs" / "jobs").mkdir(parents=True)
    (home / ".hermes" / "secrets" / "grokbot-webhook.env").write_text(
        "GROKBOT_WEBHOOK_URL=http://127.0.0.1:9/x\nGROKBOT_WEBHOOK_KEY=k\n")
    fbin = tmp_path / "bin"
    fbin.mkdir()
    curl = fbin / "curl"
    curl.write_text(f"#!/bin/bash\necho \"$@\" >> {tmp_path}/curl.calls\nprintf 200\n")
    curl.chmod(0o755)
    env = dict(os.environ, HOME=str(home), FACTORY_REPO=REPO,
               PATH=f"{fbin}:{os.environ.get('PATH', '')}")
    return tmp_path, home, env


def _report(env, *args):
    subprocess.run(["bash", REPORT_SH, *args], env=env, check=True, timeout=60)


def _last_log(home):
    return (home / ".hermes" / "handoffs" / "jobs" / "report-sent.log").read_text().splitlines()[-1]


class TestFactoryReportSh:
    @pytest.mark.parametrize(
        "event,summary",
        [("started", "r1 engine=claude mode=build"),
         ("review", "r1 verdict=APPROVE route=x claude_rc=0 tests_rc=0 guest=skip"),
         ("queued", "fix round r2 via same engine claude"),
         ("done", "APPROVED r1 engine=claude")],
    )
    def test_routine_suppressed(self, report_env, event, summary) -> None:
        tmp, home, env = report_env
        _report(env, "factory-57", event, summary)
        assert "http=suppressed reason=none" in _last_log(home)
        assert not (tmp / "curl.calls").exists()

    @pytest.mark.parametrize(
        "event,summary,reason",
        [("tests", "r1 rc=1 3 failed, 10 passed", "test_regressions"),
         ("tests", "r1 guest suite failed (fail): rc=1", "test_regressions"),
         ("needs-action", "r4 verdict=X; no more automatic rounds", "round_cap_reached"),
         ("started", "paid cloud run", "new_spend"),
         ("started", "isolation change: vnc on", "security_or_isolation_changes")],
    )
    def test_policy_events_ping(self, report_env, event, summary, reason) -> None:
        tmp, home, env = report_env
        _report(env, "factory-57", event, summary)
        assert f"http=200 reason={reason}" in _last_log(home)
        assert (tmp / "curl.calls").exists()

    def test_broken_helper_fails_open(self, report_env, tmp_path) -> None:
        tmp, home, env = report_env
        fake_repo = tmp_path / "fakerepo"
        (fake_repo / "ops" / "hermes").mkdir(parents=True)
        (fake_repo / "ops" / "hermes" / "factory-autonomy-notify.py").write_text(
            "raise SystemExit('boom')\n")
        env["FACTORY_REPO"] = str(fake_repo)
        _report(env, "factory-57", "tests", "r1 rc=1 3 failed")
        assert "http=200 reason=policy-helper-error" in _last_log(home)


class TestGuestRedNotSuppressedByRcZero:
    """Review r2 finding 1: a blocked guest reason quoting exit 0 must still ping."""

    @pytest.mark.parametrize(
        "summary",
        ["r3 guest suite failed (blocked): guest run gave no result (exit 0)",
         "r3 guest suite failed (blocked): guest run failed rc=0",
         "r3 tests_rc=0 guest=blocked"],
    )
    def test_guest_red_pings(self, summary: str) -> None:
        assert classify("factory-57", "tests", summary) == "test_regressions"

    def test_needs_action_blocked_pings(self) -> None:
        s = "r1 approved but guest suite failed (blocked): VM down; infra issue, no code fix round queued"
        assert classify("factory-57", "needs-action", s) == "test_regressions"

    def test_guest_pass_still_suppressed(self) -> None:
        assert classify("factory-57", "tests", "rc=0 guest=pass") is None
