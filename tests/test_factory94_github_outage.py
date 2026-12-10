"""factory-94: keep building when GitHub is down (docs/github-outage.md).

* classification of gh/git failures as github-unavailable (auth / network) and redaction
* outage state: exactly one needs-action per outage, reset on recovery
* pending-publish marker lifecycle (job-fail CLI, orchestrator hand-off, retrier clear)
* publish retrier: queue order, idempotency, stop on outage, merge refusal, already-merged PR
* orchestrator: no merge call / no .failed while GitHub is down; exit 75 is not a refusal
* factory-merge-pr.sh: gh 401 => exit 75, marker, no per-card needs-action
* dependent cards wait, independent cards stay eligible; dashboard publish view; autonomy ping
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from factory.autonomy_policy import classify as policy_classify
from factory.kanban.cards import CardMetadata, derive_card_state, is_card_eligible
from factory.kanban.orchestrator import tick
from factory.learn.decisions import DecisionStore
from factory.metrics.collector import publish_view
from factory.publish import __main__ as cli
from factory.publish import github, markers, retrier

import test_factory_71_merge_gate as m71

REPO_ROOT = Path(__file__).resolve().parent.parent
GH_401 = "gh: Bad credentials (HTTP 401)\n"
PUSH_401 = ("remote: Invalid username or password.\n"
            "fatal: Authentication failed for 'https://github.com/jaingxyz/local-llm-software-factory.git/'\n")
APPROVED = "done engine=claude tests=0 guest=skip review_route=hermes-cron-claude-native verdict=APPROVE"


class Reports:
    def __init__(self):
        self.calls = []

    def __call__(self, card, event, summary):
        self.calls.append((card, event, summary))

    def needs_action(self):
        return [c for c in self.calls if c[1] == "needs-action"]


# ---------------------------------------------------------------------------
# classification + redaction
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("text,kind", [
    (GH_401, "auth"),
    ("HTTP 401: Bad credentials (https://api.github.com/repos/x/y)", "auth"),
    (PUSH_401, "auth"),
    ("To get started with GitHub CLI, please run:  gh auth login", "auth"),
    ("git@github.com: Permission denied (publickey).", "auth"),
    ("fatal: could not read Username for 'https://github.com': terminal prompts disabled", "auth"),
    ("fatal: unable to access 'https://github.com/x/y/': Could not resolve host: github.com", "network"),
    ("error connecting to api.github.com", "network"),
    ("ssh: connect to host github.com port 22: Operation timed out", "network"),
    ("HTTP 502: Server Error", "network"),
    ("GraphQL: API rate limit exceeded for user", "network"),
])
def test_classify_outages(text, kind):
    assert github.classify(text) == kind


@pytest.mark.parametrize("text", [
    "", "! [rejected] card/x -> card/x (non-fast-forward)", "HTTP 404: Not Found",
    "pull request create failed: GraphQL: No commits between main and card/x",
    "PR has merge conflicts", "repo not confirmed private",
])
def test_classify_card_failures_are_not_outages(text):
    assert github.classify(text) is None


def test_redact_strips_secrets():
    raw = ("fatal: Authentication failed for 'https://x-access-token:ghs_abcdefghijklmnopqrstuvwxyz0123@github.com/a/b' "
           "token=ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ012345 Authorization: Bearer sekrit github_pat_11AAAAAAA0abcdefghijklmnopqrstuv")
    out = github.redact(raw)
    for secret in ("ghs_abcdef", "ghp_ABCDEF", "sekrit", "github_pat_11", "x-access-token"):
        assert secret not in out
    assert "[REDACTED]" in out
    assert len(github.redact("x" * 5000)) == github.MAX_REASON


# ---------------------------------------------------------------------------
# outage state: one ping per outage
# ---------------------------------------------------------------------------
def test_one_needs_action_per_outage_and_reset_on_recovery(tmp_path):
    jobs = str(tmp_path)
    rep = Reports()
    markers.write(jobs, "factory-48a", "push", "auth", PUSH_401, round_num=8)
    for card_src in ("job:a", "job:b", "merge", "retrier"):
        github.note_outage(jobs, "auth", GH_401, card_src, report=rep, now=1000.0)
    na = rep.needs_action()
    assert len(na) == 1
    card, _, summary = na[0]
    assert card == "factory"
    assert summary.startswith("github unavailable (auth)")
    assert "gh auth login --hostname github.com" in summary and "gh auth setup-git" in summary
    assert "1 card(s) pending publish" in summary
    assert github.is_down(jobs, now=1000.0)
    assert not github.is_down(jobs, now=1000.0 + github.STALE_DOWN_S + 1)  # stale record not trusted

    assert github.note_up(jobs, report=rep, now=2000.0) is True
    assert github.read_status(jobs)["state"] == "up"
    assert github.note_up(jobs, report=rep, now=2001.0) is False
    assert len(rep.needs_action()) == 1  # recovery is logged, not pinged as needs-action

    github.note_outage(jobs, "network", "Could not resolve host: github.com", "job", report=rep, now=3000.0)
    github.note_outage(jobs, "network", "Could not resolve host: github.com", "job", report=rep, now=3001.0)
    assert len(rep.needs_action()) == 2  # a NEW outage pings once more
    st = github.read_status(jobs)
    assert st["outage"] == 2 and st["kind"] == "network"


def test_outage_ping_passes_autonomy_policy():
    summary = github.outage_summary("auth", GH_401, 2)
    assert policy_classify("factory", "needs-action", summary) == "queue_stalled"


def test_status_file_has_no_secrets(tmp_path):
    jobs = str(tmp_path)
    github.note_outage(jobs, "auth", "Authorization: token ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ012345 401",
                       "job", report=Reports())
    markers.write(jobs, "c1", "push", "auth", "https://u:ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ012345@github.com")
    for p in (f for f in tmp_path.iterdir() if f.is_file()):
        assert "ghp_ABCDEF" not in p.read_text(), p.name


# ---------------------------------------------------------------------------
# marker lifecycle
# ---------------------------------------------------------------------------
def test_marker_write_is_idempotent_and_ordered(tmp_path):
    jobs = str(tmp_path)
    markers.write(jobs, "b", "push", "auth", "x", round_num=1, now=10.0)
    markers.write(jobs, "a", "merge", "auth", "x", round_num=2, now=20.0)
    markers.write(jobs, "b", "pr", "network", "y", now=30.0)  # refresh keeps created
    b = markers.read(jobs, "b")
    assert b["created"] == 10.0 and b["stage"] == "pr" and b["round"] == 1
    order = [d["card"] for d in markers.queue_order(markers.list_all(jobs), [])]
    assert order == ["b", "a"]  # oldest first
    order = [d["card"] for d in markers.queue_order(markers.list_all(jobs), ["x", "a", "b"])]
    assert order == ["a", "b"]  # inbox queue order wins
    removed_first = markers.remove(jobs, "a", "done")
    removed_second = markers.remove(jobs, "a", "again")
    assert removed_first and not removed_second
    assert [d["card"] for d in markers.list_all(jobs)] == ["b"]


def test_job_fail_cli(tmp_path, monkeypatch):
    jobs = tmp_path / "jobs"
    err = tmp_path / "gh.err"
    sent = Reports()
    monkeypatch.setattr(github, "default_reporter", sent)
    err.write_text("! [rejected] card/c -> card/c (non-fast-forward)\n")
    assert cli.main(["job-fail", "--card", "c", "--stage", "push", "--err-file", str(err),
                     "--jobs-dir", str(jobs)]) == 1
    assert not markers.exists(str(jobs), "c")
    err.write_text(PUSH_401)
    for card in ("c", "d"):
        assert cli.main(["job-fail", "--card", card, "--round", "3", "--stage", "push", "--err-file", str(err),
                         "--jobs-dir", str(jobs)]) == 0
    assert markers.read(str(jobs), "c")["round"] == 3
    assert markers.exists(str(jobs), "d")
    assert len(sent.needs_action()) == 1  # two cards, one outage, one ping


def test_adopt_hands_merge_failed_card_to_retrier(tmp_path):
    jobs, tasks = tmp_path / "jobs", tmp_path / "tasks"
    tasks.mkdir()
    (tasks / "factory-89.failed").write_text("merge failed for factory-89\n")
    (tasks / "factory-90.failed").write_text("empty round\n")
    cli.adopt("factory-89", str(jobs), str(tasks))
    cli.adopt("factory-90", str(jobs), str(tasks))
    assert not (tasks / "factory-89.failed").exists()
    assert (tasks / "factory-90.failed").exists()
    assert markers.exists(str(jobs), "factory-89") and markers.exists(str(jobs), "factory-90")


def test_card_state_desc_shows_pending_publish(tmp_path):
    jobs, tasks = tmp_path / "jobs", tmp_path / "tasks"
    jobs.mkdir(), tasks.mkdir()
    (tasks / "c.md").write_text("# c\n")
    (jobs / "c.r2.status").write_text(APPROVED + "\n")
    markers.write(str(jobs), "c", "push", "auth", GH_401)
    st, desc, rn, _ = derive_card_state("c", str(tasks), str(jobs), set())
    assert st == "approved" and rn == 2 and "pending-publish" in desc


def test_dependent_cards_wait_independent_cards_proceed(tmp_path):
    jobs, tasks = tmp_path / "jobs", tmp_path / "tasks"
    jobs.mkdir(), tasks.mkdir()
    (jobs / "factory-48a.r8.status").write_text(APPROVED + "\n")
    markers.write(str(jobs), "factory-48a", "push", "auth", GH_401)
    dep = CardMetadata(card="factory-95", depends=["factory-48a"])
    indep = CardMetadata(card="factory-96", depends=[])
    assert not is_card_eligible("factory-95", dep, str(tasks), "ready", set(), jobs_dir=str(jobs))
    assert is_card_eligible("factory-96", indep, str(tasks), "ready", set(), jobs_dir=str(jobs))
    # once the retrier merges it, the dependent card becomes eligible
    assert is_card_eligible("factory-95", dep, str(tasks), "ready", {"factory-48a"}, jobs_dir=str(jobs))


# ---------------------------------------------------------------------------
# publish retrier
# ---------------------------------------------------------------------------
class FakeGitHub:
    """Fake `run` for the retrier: remote branches, open/merged PRs, merge script, auth state."""

    def __init__(self, local_heads, down=False, merge_rc=0):
        self.local = dict(local_heads)
        self.remote = {}
        self.open_prs = {}
        self.merged_prs = {}
        self.down = down
        self.merge_rc = merge_rc
        self.calls = []

    def _fail(self):
        return 1, "", GH_401

    def __call__(self, cmd, cwd=None):
        self.calls.append(cmd)
        if cmd[0] == "gh":
            if self.down:
                return self._fail()
            if cmd[1] == "api":
                return 0, "private\n", ""
            branch = cmd[cmd.index("--head") + 1]
            card = branch.split("/", 1)[1]
            if cmd[1:3] == ["pr", "list"]:
                if "open" in cmd:
                    return 0, (self.open_prs.get(card, "") + "\n"), ""
                return 0, (self.merged_prs.get(card, "") + "\n"), ""
            if cmd[1:3] == ["pr", "create"]:
                url = f"https://github.com/o/r/pull/{100 + len(self.open_prs)}"
                self.open_prs[card] = url
                return 0, url + "\n", ""
        if cmd[0] == "git":
            sub = cmd[3]
            if sub == "rev-parse" and "--verify" in cmd:
                card = cmd[-1].split("card/", 1)[1]
                return (0, self.local[card] + "\n", "") if card in self.local else (1, "", "")
            if sub in ("ls-remote", "push", "fetch") and self.down:
                return 128, "", PUSH_401
            if sub == "ls-remote":
                card = cmd[-1].split("card/", 1)[1]
                return 0, (f"{self.remote[card]}\trefs/heads/card/{card}\n" if card in self.remote else ""), ""
            if sub == "push":
                card = cmd[-1].split(":")[0].split("card/", 1)[1]
                self.remote[card] = self.local[card]
                return 0, "", ""
            return 0, "", ""
        if cmd[0].endswith("merge-pr.sh"):
            return self.merge_rc, "", ""
        raise AssertionError(f"unexpected command {cmd}")

    def count(self, pred):
        return sum(1 for c in self.calls if pred(c))


def _dirs(tmp_path):
    jobs, tasks, inbox = tmp_path / "jobs", tmp_path / "tasks", tmp_path / "inbox"
    for d in (jobs, tasks, inbox):
        d.mkdir()
    return str(jobs), str(tasks), str(inbox)


def _retry(jobs, tasks, inbox, fake, rep, **kw):
    return retrier.retry(jobs, tasks, str(Path(jobs).parent / "no-repo"), inbox_dir=inbox, run=fake, report=rep,
                         merge_bin="/x/factory-merge-pr.sh", merged_cards=kw.pop("merged", set()),
                         merge_enabled=kw.pop("merge_enabled", True), **kw)


def test_retrier_does_not_merge_when_orchestrator_flag_off(tmp_path):
    """Review r1 #1: a paused factory (kanban_orchestrator off) is never merged by the cron."""
    jobs, tasks, inbox = _dirs(tmp_path)
    Path(jobs, "c1.r1.status").write_text(APPROVED + "\n")
    markers.write(jobs, "c1", "push", "auth", PUSH_401, round_num=1)
    fake = FakeGitHub({"c1": "a" * 40})
    for _ in range(2):
        res = _retry(jobs, tasks, inbox, fake, Reports(), merge_enabled=False)
        assert res["results"] == {"c1": "merge-deferred"}
    assert fake.count(lambda c: c[0].endswith("merge-pr.sh")) == 0
    assert fake.count(lambda c: c[:1] == ["git"] and c[3] == "push") == 1  # pushed once, idempotent
    assert fake.count(lambda c: c[:3] == ["gh", "pr", "create"]) == 1
    m = markers.read(jobs, "c1")
    assert m and m["stage"] == "merge" and m["pr"]
    # flag read from flags.yaml when not given explicitly; unreadable/off => no merge
    flags = tmp_path / "flags.yaml"
    flags.write_text("kanban_orchestrator: off\n")
    assert retrier._orchestrator_on(str(flags)) is False
    res = retrier.retry(jobs, tasks, str(tmp_path / "no-repo"), inbox_dir=inbox, run=fake, report=Reports(),
                        merge_bin="/x/factory-merge-pr.sh", merged_cards=set(), flags_path=str(flags))
    assert res["results"] == {"c1": "merge-deferred"}
    flags.write_text("kanban_orchestrator: on\n")
    assert retrier._orchestrator_on(str(flags)) is True
    res = retrier.retry(jobs, tasks, str(tmp_path / "no-repo"), inbox_dir=inbox, run=fake, report=Reports(),
                        merge_bin="/x/factory-merge-pr.sh", merged_cards=set(), flags_path=str(flags))
    assert res["results"] == {"c1": "merged"} and not markers.exists(jobs, "c1")


def test_retrier_publishes_in_queue_order_and_is_idempotent(tmp_path):
    jobs, tasks, inbox = _dirs(tmp_path)
    (Path(inbox) / "state").mkdir()
    (Path(inbox) / "state" / "queue.json").write_text(json.dumps({"cards": [{"card": "c2"}, {"card": "c1"}]}))
    for c, n in (("c1", 1), ("c2", 2)):
        Path(jobs, f"{c}.r{n}.status").write_text(APPROVED + "\n")
        markers.write(jobs, c, "push", "auth", PUSH_401, round_num=n)
    fake = FakeGitHub({"c1": "a" * 40, "c2": "b" * 40})
    rep = Reports()
    github.note_outage(jobs, "auth", GH_401, "job", report=rep)
    res = _retry(jobs, tasks, inbox, fake, rep)
    assert res["status"] == "ok"
    assert list(res["results"]) == ["c2", "c1"]  # queue.json order
    assert set(res["results"].values()) == {"merged"}
    assert markers.list_all(jobs) == []
    assert github.read_status(jobs)["state"] == "up"
    merges = [c[1] for c in fake.calls if c[0].endswith("merge-pr.sh")]
    assert merges == ["c2", "c1"]
    for c in ("c1", "c2"):
        assert Path(jobs, f"{c}.merge-pending").exists() or Path(jobs, f"{c}.merged").exists()
    n_calls = len(fake.calls)
    # second pass: nothing pending => only the probe; no push, no PR, no merge
    res2 = _retry(jobs, tasks, inbox, fake, rep)
    assert res2["status"] == "idle"
    assert len(fake.calls) == n_calls + 1
    assert len(rep.needs_action()) == 1


def test_retrier_skips_push_and_pr_create_when_already_done(tmp_path):
    jobs, tasks, inbox = _dirs(tmp_path)
    Path(jobs, "c1.r1.status").write_text(APPROVED + "\n")
    markers.write(jobs, "c1", "merge", "auth", GH_401)
    fake = FakeGitHub({"c1": "a" * 40})
    fake.remote["c1"] = "a" * 40
    fake.open_prs["c1"] = "https://github.com/o/r/pull/5"
    res = _retry(jobs, tasks, inbox, fake, Reports())
    assert res["results"] == {"c1": "merged"}
    assert fake.count(lambda c: c[:1] == ["git"] and c[3] == "push") == 0
    assert fake.count(lambda c: c[:3] == ["gh", "pr", "create"]) == 0


def test_retrier_outage_keeps_markers_and_pings_once(tmp_path):
    jobs, tasks, inbox = _dirs(tmp_path)
    for c in ("c1", "c2"):
        Path(jobs, f"{c}.r1.status").write_text(APPROVED + "\n")
        markers.write(jobs, c, "push", "auth", PUSH_401)
    fake = FakeGitHub({"c1": "a" * 40, "c2": "b" * 40}, down=True)
    rep = Reports()
    for _ in range(3):
        res = _retry(jobs, tasks, inbox, fake, rep)
        assert res["status"] == "github-unavailable" and res["kind"] == "auth"
    assert len(markers.list_all(jobs)) == 2
    assert len(rep.needs_action()) == 1
    assert fake.count(lambda c: c[0].endswith("merge-pr.sh")) == 0


def test_retrier_stops_when_merge_script_reports_outage(tmp_path):
    jobs, tasks, inbox = _dirs(tmp_path)
    for i, c in enumerate(("c1", "c2")):
        Path(jobs, f"{c}.r1.status").write_text(APPROVED + "\n")
        markers.write(jobs, c, "push", "auth", PUSH_401, now=float(i))
    fake = FakeGitHub({"c1": "a" * 40, "c2": "b" * 40}, merge_rc=github.EXIT_GITHUB_UNAVAILABLE)
    res = _retry(jobs, tasks, inbox, fake, Reports())
    assert res["status"] == "github-unavailable"
    assert res["results"] == {"c1": "github-unavailable"}
    assert len(markers.list_all(jobs)) == 2  # both still pending
    assert markers.read(jobs, "c1")["attempts"] == 1
    assert not Path(tasks, "c1.failed").exists()


def test_retrier_merge_refusal_blocks_card_once(tmp_path):
    jobs, tasks, inbox = _dirs(tmp_path)
    Path(jobs, "c1.r1.status").write_text(APPROVED + "\n")
    markers.write(jobs, "c1", "merge", "auth", GH_401)
    fake = FakeGitHub({"c1": "a" * 40}, merge_rc=1)
    res = _retry(jobs, tasks, inbox, fake, Reports())
    assert res["results"] == {"c1": "merge-refused"}
    assert Path(tasks, "c1.failed").read_text().startswith("merge failed")
    assert not markers.exists(jobs, "c1")
    assert _retry(jobs, tasks, inbox, fake, Reports())["status"] == "idle"
    assert fake.count(lambda c: c[0].endswith("merge-pr.sh")) == 1


def test_retrier_not_approved_card_is_published_without_merge(tmp_path):
    jobs, tasks, inbox = _dirs(tmp_path)
    Path(jobs, "c1.r1.status").write_text(
        "done engine=claude tests=0 guest=skip review_route=hermes-cron-claude-native verdict=CHANGES REQUESTED\n")
    markers.write(jobs, "c1", "push", "auth", PUSH_401)
    fake = FakeGitHub({"c1": "a" * 40})
    res = _retry(jobs, tasks, inbox, fake, Reports())
    assert res["results"] == {"c1": "published"}
    assert fake.remote["c1"] == "a" * 40 and "c1" in fake.open_prs
    assert fake.count(lambda c: c[0].endswith("merge-pr.sh")) == 0
    assert not markers.exists(jobs, "c1")


def test_retrier_already_merged_pr_and_already_merged_card(tmp_path):
    jobs, tasks, inbox = _dirs(tmp_path)
    for c in ("c1", "c2"):
        Path(jobs, f"{c}.r1.status").write_text(APPROVED + "\n")
        markers.write(jobs, c, "merge", "auth", GH_401)
    fake = FakeGitHub({"c1": "a" * 40, "c2": "b" * 40})
    fake.remote.update(fake.local)
    fake.merged_prs["c1"] = "a" * 40  # merged on GitHub before the outage hit the fetch
    res = _retry(jobs, tasks, inbox, fake, Reports(), merged={"c2"})
    assert res["results"] == {"c1": "already-merged", "c2": "already-merged"}
    assert Path(jobs, "c1.merged").exists()
    assert fake.count(lambda c: c[0].endswith("merge-pr.sh")) == 0
    assert fake.count(lambda c: c[:3] == ["gh", "pr", "create"]) == 0


def test_retrier_card_error_notifies_once_and_continues(tmp_path):
    jobs, tasks, inbox = _dirs(tmp_path)
    for i, c in enumerate(("gone", "c2")):
        Path(jobs, f"{c}.r1.status").write_text(APPROVED + "\n")
        markers.write(jobs, c, "push", "auth", PUSH_401, now=float(i))
    fake = FakeGitHub({"c2": "b" * 40})  # no local branch for "gone"
    rep = Reports()
    res = _retry(jobs, tasks, inbox, fake, rep)
    assert res["results"] == {"gone": "error", "c2": "merged"}
    _retry(jobs, tasks, inbox, fake, rep)
    assert [c[0] for c in rep.needs_action()] == ["gone"]
    assert markers.exists(jobs, "gone")


def test_retrier_lock_prevents_overlap(tmp_path):
    jobs, tasks, inbox = _dirs(tmp_path)
    os.mkdir(os.path.join(jobs, retrier.LOCK_DIRNAME))
    fake = FakeGitHub({})
    assert _retry(jobs, tasks, inbox, fake, Reports())["status"] == "locked"
    assert fake.calls == []


def test_retrier_refuses_public_repo(tmp_path):
    jobs, tasks, inbox = _dirs(tmp_path)
    markers.write(jobs, "c1", "push", "auth", PUSH_401)

    def run(cmd, cwd=None):
        assert cmd[:2] == ["gh", "api"], cmd
        return 0, "public\n", ""
    res = retrier.retry(jobs, tasks, jobs, inbox_dir=inbox, run=run, report=Reports(), merged_cards=set())
    assert res["status"] == "refused"
    assert markers.exists(jobs, "c1")


# ---------------------------------------------------------------------------
# orchestrator
# ---------------------------------------------------------------------------
def _orch_env(tmp_path):
    tasks, jobs, scripts, learn = (str(tmp_path / d) for d in ("tasks", "jobs", "scripts", "learn"))
    for d in (tasks, jobs, scripts, learn):
        os.makedirs(d)
    flags = str(tmp_path / "flags.yaml")
    Path(flags).write_text("kanban_orchestrator: on\nlearning_log: on\n")
    card = "factory-11"
    Path(tasks, f"{card}.md").write_text(f"# {card}\n")
    Path(jobs, f"{card}.r1.status").write_text(APPROVED + "\n")
    board = []

    def runner(cmd):
        P = lambda out="", rc=0: type("P", (), {"stdout": out, "returncode": rc})()  # noqa: E731
        if "boards" in cmd and "list" in cmd:
            return P("software-factory\n")
        if "create" in cmd:
            board.append({"id": "t_11", "title": card, "status": "blocked"})
            return P('{"id": "t_11"}')
        if "list" in cmd:
            return P(json.dumps(board))
        if "move" in cmd and len(cmd) >= 6:
            for t in board:
                if t["id"] == cmd[4]:
                    t["status"] = cmd[5]
        return P("", 1 if "pgrep" in cmd else 0)
    return card, tasks, jobs, scripts, learn, flags, runner


def _tick(env, merge_rc, reports):
    card, tasks, jobs, scripts, learn, flags, runner = env
    calls = []

    def merge(cmd):
        calls.append(cmd)
        return type("P", (), {"returncode": merge_rc})()
    tick(tasks_dir=tasks, jobs_dir=jobs, scripts_dir=scripts, flags_path=flags, state_dir=learn, runner=runner,
         merge_runner=merge, report_runner=lambda c: reports.append(c) or type("P", (), {"returncode": 0})(),
         merged_cards_override=set())
    return calls


def test_orchestrator_exit_75_is_pending_publish_not_failure(tmp_path):
    env = _orch_env(tmp_path)
    card, tasks, jobs, _, learn, flags, _ = env
    reports = []
    assert len(_tick(env, github.EXIT_GITHUB_UNAVAILABLE, reports)) == 1
    assert markers.exists(jobs, card)
    assert not Path(tasks, f"{card}.failed").exists()
    rows = DecisionStore(flags_path=flags, state_dir=learn).read_all()
    assert any(r.get("action") == "pending-publish" for r in rows)
    assert not any(r.get("action") == "escalation" for r in rows)
    # next tick: the retrier owns the card; the orchestrator does not call the merge script again
    assert _tick(env, 0, reports) == []
    assert not [r for r in reports if len(r) > 2 and r[2] == "needs-action"]


def test_orchestrator_does_not_merge_while_github_down(tmp_path):
    env = _orch_env(tmp_path)
    card, tasks, jobs, *_ = env
    github.note_outage(jobs, "auth", GH_401, "job", report=Reports())
    assert _tick(env, 0, []) == []
    m = markers.read(jobs, card)
    assert m["stage"] == "merge" and m["kind"] == "auth" and m["source"] == "orchestrator"
    assert not Path(tasks, f"{card}.failed").exists()


def test_orchestrator_real_refusal_still_blocks(tmp_path):
    env = _orch_env(tmp_path)
    card, tasks, jobs, *_ = env
    assert len(_tick(env, 1, [])) == 1
    assert Path(tasks, f"{card}.failed").exists()
    assert not markers.exists(jobs, card)


# ---------------------------------------------------------------------------
# factory-merge-pr.sh: gh 401 => exit 75 + marker, no per-card needs-action
# ---------------------------------------------------------------------------
def test_merge_script_gh_401_exits_75_with_marker(tmp_path):
    home = m71._home(tmp_path)
    m71._repo(home)
    m71._status(home, 1, APPROVED)
    gh = home / ".local" / "bin" / "gh"
    gh.write_text('#!/bin/bash\necho "$*" >> "$HOME/gh-calls.log"\necho "gh: Bad credentials (HTTP 401)" >&2\nexit 1\n')
    gh.chmod(0o755)
    r = m71._run_merge(home)
    assert r.returncode == 75, m71._merge_log(home)
    jobs = m71._jobs(home)
    m = markers.read(str(jobs), m71.CARD)
    assert m and m["stage"] == "visibility" and m["kind"] == "auth" and m["source"] == "factory-merge-pr.sh"
    assert m["round"] == 1  # review r1 #5
    st = github.read_status(str(jobs))
    assert st["state"] == "down" and st["notified"] is True
    reports = (home / "reports.log").read_text().splitlines()
    assert len(reports) == 1 and reports[0].startswith("factory needs-action github unavailable (auth)")
    assert "repo not confirmed private" not in m71._merge_log(home)
    # second card-run during the same outage: still exit 75, no second ping
    assert m71._run_merge(home).returncode == 75
    assert len((home / "reports.log").read_text().splitlines()) == 1


def test_merge_script_public_repo_still_refuses(tmp_path):
    home = m71._home(tmp_path)
    m71._repo(home)
    m71._status(home, 1, APPROVED)
    (home / "gh-visibility").write_text("public\n")
    r = m71._run_merge(home)
    assert r.returncode == 1
    assert "repo not confirmed private" in m71._merge_log(home)
    assert not markers.exists(str(m71._jobs(home)), m71.CARD)


def test_job_script_routes_github_failures_to_publish_cli():
    job = (REPO_ROOT / "ops" / "hermes" / "factory-job.sh").read_text()
    i = job.index("if [ $trc -eq 0 ]; then\n  vis=")
    block = job[i - 400:i + 2500]
    assert "-m factory.publish job-fail" in block
    assert "ghu visibility" in block and "ghu push ||" in block and "ghu pr ||" in block
    assert '2>"$GHE"' in block


# ---------------------------------------------------------------------------
# dashboard
# ---------------------------------------------------------------------------
def test_publish_view(tmp_path):
    jobs = str(tmp_path)
    assert publish_view(jobs) == {"github": {"state": "unknown", "kind": None, "since": None, "last_seen": None,
                                             "last_ok": None, "reason": None, "notified": None, "fix": None,
                                             "last_outage": None}, "pending": []}
    github.note_outage(jobs, "auth", GH_401, "job", report=Reports())
    markers.write(jobs, "factory-89", "merge", "auth", GH_401, round_num=6)
    v = publish_view(jobs)
    assert v["github"]["state"] == "down" and "gh auth login" in v["github"]["fix"]
    assert [p["card"] for p in v["pending"]] == ["factory-89"] and v["pending"][0]["round"] == 6
    js = (REPO_ROOT / "ops/hermes/plugins/factory-metrics/dashboard/dist/index.js").read_text()
    assert "PublishView" in js and "Pending publish" in js


def test_retry_cron_script_and_install():
    sh = REPO_ROOT / "scripts" / "factory-publish-retry.sh"
    assert os.access(sh, os.X_OK)
    assert "-m factory.publish retry" in sh.read_text()
    inst = (REPO_ROOT / "ops" / "install.sh").read_text()
    assert 'setup_publish_cron "$BACKUP_DIR"' in inst and 'setup_publish_cron ""' in inst
    r = subprocess.run([sys.executable, "-m", "factory.publish", "status", "--jobs-dir", "/nonexistent-dir"],
                       capture_output=True, text=True, cwd=REPO_ROOT)
    assert r.returncode == 0 and json.loads(r.stdout) == {"github": {}, "pending": []}


def _run_job_pr_block(tmp_path, gh_body, git_body):
    """Run factory-job.sh's GitHub PR block alone, with fake gh/git, and return (jobs, rep log, PRURL)."""
    job = (REPO_ROOT / "ops" / "hermes" / "factory-job.sh").read_text().splitlines(keepends=True)
    i = next(n for n, line in enumerate(job) if line.startswith('PRURL=""; PRD='))
    j = next(n for n in range(i, len(job)) if job[n].startswith("  else ghu push ||"))
    block = "".join(job[i:j + 2])
    assert job[j + 1].startswith("fi")
    bin_dir, jobs = tmp_path / "bin", tmp_path / "jobs"
    bin_dir.mkdir(), jobs.mkdir(exist_ok=True)
    for name, body in (("gh", gh_body), ("git", git_body)):
        (bin_dir / name).write_text("#!/bin/bash\n" + body)
        (bin_dir / name).chmod(0o755)
    (tmp_path / "home").mkdir()
    pre = (f'card=factory-48a round=8 engine=claude trc=0 base=main FACTORY_BASE=main J="{jobs}" S="{jobs}/factory-48a.r8" '
           f'log="{jobs}/factory-48a.r8.log" PY="{sys.executable}"\n'
           f'rep(){{ echo "$*" >> "{tmp_path}/rep.log"; }}\n')
    env = dict(os.environ, PATH=f"{bin_dir}:/usr/bin:/bin", PYTHONPATH=str(REPO_ROOT), HOME=str(tmp_path / "home"))
    r = subprocess.run(["bash", "-c", pre + block + 'echo "PRURL=$PRURL"'], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    rep = tmp_path / "rep.log"
    return str(jobs), (rep.read_text() if rep.exists() else ""), r.stdout


@pytest.mark.parametrize("gh_body,git_body,stage", [
    ('echo "gh: Bad credentials (HTTP 401)" >&2; exit 1\n', "exit 0\n", "visibility"),
    ('echo private\n', "echo \"$(cat <<'X'\n" + PUSH_401 + "X\n)\" >&2; exit 128\n", "push"),
    ('case "$*" in *"api repos"*) echo private;; *) echo "error connecting to api.github.com" >&2; exit 1;; esac\n',
     "exit 0\n", "pr"),
])
def test_job_pr_block_outage_marks_pending_publish_without_card_ping(tmp_path, gh_body, git_body, stage):
    jobs, rep, out = _run_job_pr_block(tmp_path, gh_body, git_body)
    assert rep == ""  # no per-card needs-action
    m = markers.read(jobs, "factory-48a")
    assert m and m["stage"] == stage and m["round"] == 8
    assert github.read_status(jobs)["state"] == "down"
    assert "PRURL=\n" in out  # review proceeds on the local diff


def test_job_pr_block_real_push_failure_still_reports(tmp_path):
    jobs, rep, _ = _run_job_pr_block(tmp_path, "echo private\n",
                                     'echo "! [rejected] card/x (non-fast-forward)" >&2; exit 1\n')
    assert "git push of card/factory-48a failed" in rep
    assert not markers.exists(jobs, "factory-48a")
    assert github.read_status(jobs) == {}


def test_ok_cli_ends_outage_and_clears_marker(tmp_path, monkeypatch):
    """Review r1 #2/#3: a successful GitHub step outside the retrier records recovery and clears the marker."""
    jobs = str(tmp_path)
    rep = Reports()
    monkeypatch.setattr(github, "default_reporter", rep)
    github.note_outage(jobs, "auth", GH_401, "job", report=rep)
    markers.write(jobs, "c1", "push", "auth", PUSH_401, round_num=1)
    env = dict(os.environ, PYTHONPATH=str(REPO_ROOT), HOME=str(tmp_path / "home"), PATH="/usr/bin:/bin")
    r = subprocess.run([sys.executable, "-m", "factory.publish", "ok", "--card", "c1", "--jobs-dir", jobs],
                       capture_output=True, text=True, cwd=REPO_ROOT, env=env)
    assert r.returncode == 0, r.stderr
    assert github.read_status(jobs)["state"] == "up" and not markers.exists(jobs, "c1")
    # next outage pings again
    github.note_outage(jobs, "network", "error connecting to api.github.com", "job", report=rep)
    assert len(rep.needs_action()) == 2
    # idempotent with no card / no marker
    assert cli.main(["ok", "--card", "c1", "--jobs-dir", jobs]) == 0
    assert cli.main(["ok", "--jobs-dir", jobs]) == 0


def test_redact_cli_in_place_keeps_layout(tmp_path, capsys):
    f = tmp_path / "e.err"
    tok = "ghp_" + "A" * 36
    f.write_text(f"fatal: unable to access 'https://x-access-token:{tok}@github.com/o/r.git/'\nline two\n")
    assert cli.main(["redact", "--err-file", str(f)]) == 0
    out = capsys.readouterr().out
    assert tok not in out and "[REDACTED]" in out and out.endswith("line two\n")
    assert tok in f.read_text()
    assert cli.main(["redact", "--in-place", "--err-file", str(f), str(tmp_path / "missing")]) == 0
    assert tok not in f.read_text() and "line two" in f.read_text()


def test_job_pr_block_success_clears_earlier_round_marker(tmp_path):
    """Review r1 #3: round N+1 pushes and opens its PR => round N's marker is cleared, outage ended."""
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    markers.write(str(jobs), "factory-48a", "push", "auth", PUSH_401, round_num=7)
    github.note_outage(str(jobs), "auth", GH_401, "job", report=Reports())
    gh = ('case "$*" in *"api repos"*) echo private;; *"pr list"*) echo https://github.com/o/r/pull/7;; '
          '*) echo ok;; esac\n')
    jdir, rep, out = _run_job_pr_block(tmp_path, gh, "exit 0\n")
    assert rep == ""
    assert "PRURL=https://github.com/o/r/pull/7" in out
    assert not markers.exists(jdir, "factory-48a")
    assert github.read_status(jdir)["state"] == "up"


def test_job_pr_block_scrubs_gh_err(tmp_path):
    """Review r1 #4: raw gh/git stderr kept in <S>.gh.err is redacted."""
    tok = "ghp_" + "B" * 36
    git = f'echo "fatal: unable to access https://u:{tok}@github.com/o/r.git: Could not resolve host" >&2; exit 128\n'
    jdir, rep, _ = _run_job_pr_block(tmp_path, "echo private\n", git)
    err = Path(jdir, "factory-48a.r8.gh.err").read_text()
    assert "Could not resolve host" in err and tok not in err
    assert tok not in Path(jdir, "factory-48a.r8.log").read_text()


def test_merge_script_ghdown_records_round_and_redacts(tmp_path):
    """Review r1 #4/#5: merge-script markers carry the round; ghdown/gecat wiring is present."""
    sh = (REPO_ROOT / "ops" / "hermes" / "factory-merge-pr.sh").read_text()
    assert '${_rn:+--round "$_rn"}' in sh
    assert 'cat "$GE"' not in sh and "{ gecat; ghdown merge;" in sh
    assert 'pub ok --jobs-dir "$J"' in sh


@pytest.mark.parametrize("script", ["ops/hermes/factory-job.sh", "ops/hermes/factory-merge-pr.sh"])
def test_scripts_disable_credential_prompts(script):
    """A dead credential must fail fast (then classify as github-unavailable), never block the round
    on an interactive git/gh credential prompt until the watchdog kills it."""
    head = (REPO_ROOT / script).read_text().splitlines()[:10]
    export = next(l for l in head if l.startswith("export PATH="))
    assert "GIT_TERMINAL_PROMPT=0" in export and "GH_PROMPT_DISABLED=1" in export
    # "terminal prompts disabled" (git's message with the prompt off) classifies as auth
    assert github.classify("fatal: could not read Username for 'https://github.com': "
                           "terminal prompts disabled") == "auth"
