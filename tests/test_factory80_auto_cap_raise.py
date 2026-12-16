"""factory-80: Hermes raises round caps itself (ops/hermes/factory-requests.py).

Fake Hermes home in tmp_path; ps / report are stubbed, factory-detach.sh is a fake script that
records its argv.  Covers: auto raise allowed (request and scan), limit reached -> hold +
re-scope report + blocked, refusal for excluded cards (and the approval override), race
ordering of raise_cap vs fix_round, wording, the notify classifier, and the installer.
"""
from __future__ import annotations

import importlib.util
import os
import subprocess
import time
from pathlib import Path

import pytest
import yaml

from factory.autonomy_policy import classify

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "ops" / "hermes" / "factory-requests.py"
INSTALL = ROOT / "ops" / "hermes" / "install-factory-requests.sh"

CR = "done engine=claude tests=0 guest=skip review_route=hermes-cron-claude-native verdict=CHANGES REQUESTED"
EMPTY = "failed empty round engine=strands rc=5"
RUNNING = "running engine=claude"


class Env:
    def __init__(self, tmp: Path, monkeypatch):
        self.h = tmp / "hermes"
        self.repo = tmp / "repo"
        (self.repo / "config").mkdir(parents=True)
        (self.repo / "config" / "factory-flags.yaml").write_text("kill_switch: off\n")
        for d in ("handoffs/requests", "handoffs/jobs", "handoffs/tasks", "handoffs/reports", "bin", "cron"):
            (self.h / d).mkdir(parents=True, exist_ok=True)
        (self.h / "cron" / "jobs.json").write_text('{"jobs": []}')
        det = self.h / "bin" / "factory-detach.sh"
        det.write_text('#!/bin/sh\necho "$@" >> "$FACTORY_HERMES_HOME/detach.log"\n')
        det.chmod(0o755)
        monkeypatch.setenv("FACTORY_HERMES_HOME", str(self.h))
        monkeypatch.setenv("FACTORY_REPO", str(self.repo))
        monkeypatch.delenv("FACTORY_AUTO_CAP_RAISE", raising=False)
        spec = importlib.util.spec_from_file_location("factory_requests_t80", SCRIPT)
        self.m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.m)
        self.events: list[tuple[str, str, str]] = []
        self.m.ps = lambda: []
        self.m.report = self._report
        self.hold_at_blocked: list[bool] = []

    def _report(self, card, ev, msg):
        if ev == "blocked":
            self.hold_at_blocked.append((self.tasks / f"{card}.hold").exists()
                                        and any(self.reports.glob(f"*{card}-rescope.md")))
        self.events.append((card, ev, msg))

    @property
    def tasks(self):
        return self.h / "handoffs" / "tasks"

    @property
    def jobs(self):
        return self.h / "handoffs" / "jobs"

    @property
    def rq(self):
        return self.h / "handoffs" / "requests"

    @property
    def reports(self):
        return self.h / "handoffs" / "reports"

    def card(self, card, cap, title="test card", extra_header="", body_extra=""):
        (self.tasks / f"{card}.md").write_text(
            f"# {card} — {title}\n"
            f"Repo: local-llm-software-factory. Data class: O. Engine allowlist: claude, strands. "
            f"Reviewer: claude. Base: main. Round cap: {cap}. Auto-merge on Claude approval.\n"
            f"Never force-push. Never re-enable chotu. {extra_header}\n\n## Scope\n1. do it\n{body_extra}")

    def rnd(self, card, n, st, review=None):
        (self.jobs / f"{card}.r{n}.status").write_text(st + "\n")
        if review is not None:
            (self.jobs / f"{card}.r{n}.review.md").write_text(review)

    def request(self, name, **kw):
        (self.rq / f"{name}.yaml").write_text(yaml.safe_dump(kw))

    def cap(self, card):
        return self.m.card_cap(card)

    def run(self):
        self.m.main()

    def detached(self):
        p = self.h / "detach.log"
        return p.read_text() if p.exists() else ""

    def processed(self):
        return sorted(p.name for p in (self.rq / "processed").glob("*.yaml*") if not p.name.endswith(".result"))

    def rejected(self):
        return {p.name: (p.with_name(p.name + ".result").read_text() if p.with_name(p.name + ".result").exists() else "")
                for p in (self.rq / "rejected").glob("*.yaml*") if not p.name.endswith(".result")}


@pytest.fixture
def env(tmp_path, monkeypatch):
    return Env(tmp_path, monkeypatch)


def review(majors: int) -> str:
    rows = [f"{i}. MAJOR: finding {i} (file.py:{i})" for i in range(1, majors + 1)]
    return "Summary\n" + "\n".join(rows) + "\nVERDICT: CHANGES REQUESTED (only BLOCKING/MAJOR => CR)\n"


C = "factory-90-widget"


# --- 1. auto raise allowed ------------------------------------------------------------------

def test_auto_raise_allowed_on_fix_round_past_cap(env):
    env.card(C, 3)
    env.rnd(C, 1, CR, review(4))
    env.rnd(C, 2, CR, review(3))
    env.rnd(C, 3, CR, review(2))
    env.request("20261121-90-r4", action="fix_round", card=C, round=4, engine="claude", reviewer="claude")
    env.run()
    assert env.cap(C) == 4
    body = (env.tasks / f"{C}.md").read_text()
    assert body.count("## Auto cap raise (") == 1 and "converging" in body
    assert list((env.h / "backups").glob(f"{C}.md.bak-*")), "task file backed up first"
    reps = list(env.reports.glob(f"*{C}-auto-cap-raise.md"))
    assert reps and "3 -> 4" in reps[0].read_text()
    evs = [e[1] for e in env.events]
    assert "auto-fixed" in evs and "blocked" not in evs
    assert not any("needs the maintainer" in e[2] for e in env.events)
    assert f"{C} claude 4 claude" in env.detached()
    assert env.processed() == ["20261121-90-r4.yaml"]


def test_auto_raise_for_mechanical_failure_even_when_findings_grow(env):
    env.card(C, 3)
    env.rnd(C, 2, CR, review(1))
    env.rnd(C, 3, CR, review(3) + "\nBLOCKING: SyntaxError in ops/x.py after rebase\n")
    env.request("r4", action="fix_round", card=C, round=4)
    env.run()
    assert env.cap(C) == 4
    assert "mechanical" in (env.tasks / f"{C}.md").read_text()


def test_scan_raises_after_empty_round_and_queues_next_round(env):
    env.card(C, 2)
    env.rnd(C, 1, CR, review(2))
    env.rnd(C, 2, EMPTY)
    env.run()
    assert env.cap(C) == 3
    assert f"{C} claude 3 claude" in env.detached(), "queued round launched in the same pass"
    done = env.processed()
    assert len(done) == 1 and done[0].startswith(f"auto-cap-{C}-r3")
    assert [e[1] for e in env.events] == ["auto-fixed", "started"]


def test_scan_skips_cards_with_rounds_left_or_old_status_or_pending_requests(env):
    env.card("factory-91-a", 3); env.rnd("factory-91-a", 2, CR, review(1))     # rounds left
    env.card("factory-92-b", 2); env.rnd("factory-92-b", 2, CR, review(1))     # old
    old = time.time() - 3 * 24 * 3600
    os.utime(env.jobs / "factory-92-b.r2.status", (old, old))
    env.card("factory-93-c", 2); env.rnd("factory-93-c", 2, RUNNING)           # still running
    env.run()
    assert env.cap("factory-91-a") == 3 and env.cap("factory-92-b") == 2 and env.cap("factory-93-c") == 2
    assert env.events == [] and env.detached() == ""


# --- 2. limit reached -> hold + re-scope ---------------------------------------------------

def test_auto_raise_limit_reached_holds_and_writes_rescope(env):
    two = "\n## Auto cap raise (2026-11-20)\n\nfirst\n\n## Auto cap raise (2026-11-21)\n\nsecond\n"
    env.card(C, 5, body_extra=two)
    env.rnd(C, 4, CR, review(3))
    env.rnd(C, 5, CR, review(2))
    env.request("r6", action="fix_round", card=C, round=6)
    env.run()
    assert env.cap(C) == 5, "no third auto raise"
    assert (env.tasks / f"{C}.hold").exists()
    reps = list(env.reports.glob(f"*{C}-rescope.md"))
    assert reps and "re-scope" in reps[0].read_text()
    blocked = [e for e in env.events if e[1] == "blocked"]
    assert len(blocked) == 1 and "needs the maintainer" in blocked[0][2]
    assert env.hold_at_blocked == [True], "hold + report written before the blocked event"
    assert "r6.yaml" in env.rejected() and env.detached() == ""


def test_final_allowed_raise_then_failure_ends_in_hold(env):
    """Two auto raises in a row (3->4->5) are allowed; the next exhausted round holds."""
    env.card(C, 3)
    env.rnd(C, 3, EMPTY)
    env.run()
    assert env.cap(C) == 4
    env.rnd(C, 4, EMPTY)
    env.run()
    assert env.cap(C) == 5
    env.rnd(C, 5, CR, review(1))
    env.run()
    assert env.cap(C) == 5 and (env.tasks / f"{C}.hold").exists()
    assert [e[1] for e in env.events].count("auto-fixed") == 2
    assert [e[1] for e in env.events][-1] == "blocked"


def test_never_above_cap_5_even_without_prior_auto_raises(env):
    env.card(C, 5)
    env.rnd(C, 5, EMPTY)
    env.request("r6", action="fix_round", card=C, round=6)
    env.run()
    assert env.cap(C) == 5 and (env.tasks / f"{C}.hold").exists()


def test_diverging_card_is_held_for_rescope(env):
    env.card(C, 3)
    env.rnd(C, 2, CR, review(1))
    env.rnd(C, 3, CR, review(4))
    env.request("r4", action="fix_round", card=C, round=4)
    env.run()
    assert env.cap(C) == 3 and (env.tasks / f"{C}.hold").exists()
    assert "diverging" in [e for e in env.events if e[1] == "blocked"][0][2]


# --- 3. refused for excluded cards ---------------------------------------------------------

@pytest.mark.parametrize("card,title,extra", [
    ("factory-46e-s8-gpu-cloud-trial", "first approved GPU cloud cell test (HUMAN + BUDGET GATE)", ""),
    ("factory-95-cloud-cell-flag", "cloud_cell flag", ""),
    ("factory-96-chotu-reenable", "bring chotu back", ""),
    ("factory-97-tidy", "routine tidy", "Do not raise caps."),
    ("factory-98-provider-spend", "raise provider spend", ""),
])
def test_cap_raise_refused_for_excluded_card(env, card, title, extra):
    env.card(card, 2, title=title, extra_header=extra)
    env.rnd(card, 2, CR, review(1))
    env.request("r3", action="fix_round", card=card, round=3)
    env.run()
    assert env.cap(card) == 2
    assert not (env.tasks / f"{card}.hold").exists()
    res = env.rejected()
    assert "r3.yaml" in res and "needs the maintainer" in res["r3.yaml"]
    assert [e[1] for e in env.events] == ["blocked"]
    assert "auto-fixed" not in [e[1] for e in env.events]


def test_excluded_card_refused_by_scan_only_once(env):
    card = "factory-96-chotu-reenable"
    env.card(card, 2)
    env.rnd(card, 2, CR, review(1))
    env.run(); env.run()
    assert env.cap(card) == 2
    assert [e[1] for e in env.events] == ["blocked"], "refusal posted once, not every 5 minutes"


def test_security_hold_card_refused(env):
    env.card(C, 2)
    env.rnd(C, 2, CR, review(1))
    (env.tasks / f"{C}.hold").write_text("security hold: isolation review pending\n")
    pol = env.m.auto_cap_policy(C, n=2)
    assert pol["decision"] == "refuse" and "security" in pol["reason"]


def test_approval_on_record_allows_excluded_card(env):
    card = "factory-98-provider-spend"
    env.card(card, 2)
    env.rnd(card, 2, CR, review(1))
    env.request("r3", action="fix_round", card=card, round=3, approved_by="the maintainer 2026-11-21")
    env.run()
    assert env.cap(card) == 3 and "auto-fixed" in [e[1] for e in env.events]


def test_approvals_dir_record_allows_excluded_card(env):
    card = "factory-97-tidy"
    env.card(card, 2, extra_header="Do not raise caps.")
    env.rnd(card, 2, CR, review(1))
    adir = env.h / "handoffs" / "approvals"; adir.mkdir()
    (adir / f"{card}.yaml").write_text("approved_by: the maintainer\ncategories: [cap_raise]\n")
    assert env.m.auto_cap_policy(card, n=2)["decision"] == "raise"
    (adir / f"{card}.yaml").write_text("approved_by: the maintainer -- cap_raise ok\n")  # free text: no
    assert env.m.auto_cap_policy(card, n=2)["decision"] == "refuse"


# --- 4. race ordering ----------------------------------------------------------------------

def test_raise_cap_processed_before_fix_round_in_same_pass(env):
    env.card(C, 2)
    env.rnd(C, 2, CR, review(1))
    # The fix_round sorts first by name; the raise_cap must still land first.
    env.request("a-fix-r3", action="fix_round", card=C, round=3, approved_by="the maintainer")
    env.request("z-raise", action="raise_cap", card=C, from_cap=2, to_cap=3, approved_by="the maintainer", note="one more")
    env.run()
    assert env.cap(C) == 3
    body = (env.tasks / f"{C}.md").read_text()
    assert "## Cap raise (" in body and "## Auto cap raise (" not in body, "manual raise used, no auto raise"
    assert sorted(env.processed()) == ["a-fix-r3.yaml", "z-raise.yaml"]
    assert env.rejected() == {}
    assert f"{C} claude 3 claude" in env.detached()


def test_raise_cap_after_auto_raise_is_a_noop_not_a_rejection(env):
    env.card(C, 2)
    env.rnd(C, 2, CR, review(1))
    env.request("a-fix-r3", action="fix_round", card=C, round=3)
    env.run()
    assert env.cap(C) == 3
    env.request("b-raise", action="raise_cap", card=C, from_cap=2, to_cap=3, approved_by="the maintainer")
    env.run()
    assert env.cap(C) == 3 and env.rejected() == {}
    assert "already 3" in (env.rq / "processed" / "b-raise.yaml.result").read_text()


# --- raise_cap and the plan-gate round cap ----------------------------------------------------

def _plan_cap(env, card):
    return env.m.plan_card_cap(env.m.task_body(card))


def test_plan_default_matches_intake_plan_apply(env):
    from factory.s0.intake_plan_apply import DEFAULT_PLAN_ROUND_CAP
    assert env.m.DEFAULT_PLAN_ROUND_CAP == DEFAULT_PLAN_ROUND_CAP


def test_raise_cap_raises_plan_round_cap_line(env):
    env.card(C, 3, extra_header="Plan round cap: 2.")
    env.m.apply_raise_cap({"card": C, "from_cap": 3, "to_cap": 4})
    assert env.cap(C) == 4
    assert _plan_cap(env, C) == 3


def test_raise_cap_below_plan_default_writes_no_plan_line(env):
    env.card(C, 3)
    env.m.apply_raise_cap({"card": C, "from_cap": 3, "to_cap": 4})
    assert env.cap(C) == 4
    assert "Plan round cap:" not in env.m.task_body(C)
    assert _plan_cap(env, C) == 6


def test_raise_cap_above_plan_default_writes_plan_line(env):
    env.card(C, 6)
    env.m.apply_raise_cap({"card": C, "from_cap": 6, "to_cap": 7})
    body = env.m.task_body(C)
    assert env.cap(C) == 7
    assert body.count("Plan round cap:") == 1
    assert _plan_cap(env, C) == 7
    # The new line sits in the header, before the first section heading.
    assert body.index("Plan round cap:") < body.index("## Scope")


def test_fix_round_waits_while_previous_round_runs(env):
    env.card(C, 2)
    env.rnd(C, 2, RUNNING)
    env.request("r3", action="fix_round", card=C, round=3)
    env.run()
    assert env.cap(C) == 2 and env.rejected() == {} and env.processed() == []
    assert (env.rq / "r3.yaml").exists()
    env.rnd(C, 2, CR, review(1))
    env.run()
    assert env.cap(C) == 3 and env.processed() == ["r3.yaml"]


# --- 5. wording / rollback -----------------------------------------------------------------

def test_more_than_one_round_past_cap_is_rejected_without_needs_gaurav(env):
    env.card(C, 2)
    env.rnd(C, 2, CR, review(1))
    env.request("r5", action="fix_round", card=C, round=5)
    env.run()
    res = env.rejected()["r5.yaml"]
    assert "more than one past" in res and "needs the maintainer" not in res
    assert env.cap(C) == 2


def test_approved_round_past_cap_is_not_a_human_decision(env):
    env.card(C, 2)
    env.rnd(C, 2, "done engine=claude tests=0 guest=skip review_route=x verdict=APPROVE")
    env.request("r3", action="fix_round", card=C, round=3)
    env.run()
    assert "needs the maintainer" not in env.rejected()["r3.yaml"] and env.cap(C) == 2


def test_auto_policy_can_be_disabled(env, monkeypatch):
    monkeypatch.setenv("FACTORY_AUTO_CAP_RAISE", "0")
    env.card(C, 2)
    env.rnd(C, 2, CR, review(1))
    env.request("r3", action="fix_round", card=C, round=3)
    env.run()
    assert env.cap(C) == 2 and "auto cap raise disabled" in env.rejected()["r3.yaml"]


def test_needs_gaurav_only_in_human_decision_messages():
    src = SCRIPT.read_text()
    lines = [l for l in src.splitlines() if "needs the maintainer" in l]
    code = [l for l in lines if not l.lstrip().startswith(("#", '"', "*")) and "f\"blocked: needs the maintainer" in l]
    assert len(code) == 2, lines  # apply_auto_hold + refuse_msg
    assert "(needs the maintainer)" not in src


def test_notify_classifier_suppresses_auto_fixed_and_pings_blocked():
    assert classify("factory-90", "auto-fixed", "Hermes auto-raised round cap 3->4 (1/2): converging") is None
    assert classify("factory-90", "blocked",
                    "blocked: needs the maintainer — factory-90 used round cap 5 and Hermes will not auto-raise it") \
        == "round_cap_reached"


# --- installer -----------------------------------------------------------------------------

def test_installer_backs_up_and_verifies_md5(tmp_path):
    hh = tmp_path / "h"
    (hh / "bin").mkdir(parents=True)
    (hh / "bin" / "factory-requests.py").write_text("print('old')\n")
    env = dict(os.environ, HERMES_HOME=str(hh))
    r = subprocess.run(["bash", str(INSTALL), "--force-busy", "--dry-run"], env=env, capture_output=True, text=True)
    assert r.returncode == 0 and "dry-run" in r.stdout
    assert (hh / "bin" / "factory-requests.py").read_text() == "print('old')\n"
    r = subprocess.run(["bash", str(INSTALL), "--force-busy"], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert (hh / "bin" / "factory-requests.py").read_bytes() == SCRIPT.read_bytes()
    baks = list((hh / "backups").glob("factory-requests.py.bak-*"))
    assert len(baks) == 1 and baks[0].read_text() == "print('old')\n"
    r = subprocess.run(["bash", str(INSTALL), "--force-busy"], env=env, capture_output=True, text=True)
    assert r.returncode == 0 and "already installed" in r.stdout


def test_skill_update_backs_up_first_and_is_idempotent(tmp_path):
    hh = tmp_path / "h"
    base = hh / "skills" / "software-factory" / "software-factory-ops"
    (base / "references").mkdir(parents=True)
    skill = base / "SKILL.md"
    orig = ("# ops\n## Hard rules\n3. Respect each card's `Round cap: N`. Raising a cap needs the maintainer.\n"
            "4. other\n\nHard limits:\n- Never raise caps.\n")
    skill.write_text(orig)
    (base / "references" / "lessons-learned.md").write_text("- [2026-11-20] old lesson\n")
    env = dict(os.environ, HERMES_HOME=str(hh))
    r = subprocess.run(["bash", str(INSTALL), "--force-busy", "--dry-run", "--with-skill"], env=env,
                       capture_output=True, text=True)
    assert r.returncode == 0 and skill.read_text() == orig
    r = subprocess.run(["bash", str(INSTALL), "--force-busy", "--with-skill"], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    new = skill.read_text()
    assert "Raising a cap needs the maintainer" not in new and "## Auto cap raise (factory-80)" in new
    assert "- Never raise caps.\n" not in new
    baks = list((hh / "backups").glob("SKILL.md.bak-before-factory80-auto-cap-*"))
    assert len(baks) == 1 and baks[0].read_text() == orig
    lessons = (base / "references" / "lessons-learned.md").read_text()
    assert lessons.startswith("- [2026-11-20] old lesson\n") and "factory-80" in lessons
    r = subprocess.run(["bash", str(INSTALL), "--force-busy", "--with-skill"], env=env, capture_output=True, text=True)
    assert r.returncode == 0 and skill.read_text() == new
    assert (base / "references" / "lessons-learned.md").read_text() == lessons


def test_card_cap_reads_header_after_raise_cap(env):
    env.card(C, 3, extra_header="Plan round cap: 2.")
    env.m.apply_raise_cap({"card": C, "from_cap": 3, "to_cap": 4})
    body = env.m.task_body(C)
    assert "Round cap: 4." in body
    assert env.cap(C) == 4
