"""factory-191: clear merge-pending for cards that merge in a target repo (not the factory repo)."""
import glob
import json
import os
import subprocess
from pathlib import Path

import pytest

from factory.kanban import target_merge
from factory.kanban.orchestrator import tick
from factory.learn.decisions import DecisionStore

FACTORY_CARD = "factory-12"
PLUM = "factory-300-plum-thing"
FOLLOWER = "factory-301-plum-next"
GIT_ENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}


def _git(cwd, *args):
    out = subprocess.run(["git", "-c", "commit.gpgsign=false", *args], cwd=str(cwd), env=GIT_ENV,
                         check=True, capture_output=True, text=True)
    return out.stdout.strip()


def _target_repo(tmp_path: Path):
    """origin.git + a 'seed' clone that pushes + the 'plumerize' checkout the factory reads."""
    origin, seed, checkout = tmp_path / "origin.git", tmp_path / "seed", tmp_path / "plumerize"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    _git(tmp_path, "clone", "-q", str(origin), str(seed))
    _git(seed, "checkout", "-q", "-b", "main")
    (seed / "a.txt").write_text("a\n")
    _git(seed, "add", "a.txt")
    _git(seed, "commit", "-q", "-m", "init")
    _git(seed, "push", "-q", "origin", "main")
    _git(seed, "checkout", "-q", "-b", "side")
    (seed / "side.txt").write_text("s\n")
    _git(seed, "add", "side.txt")
    _git(seed, "commit", "-q", "-m", "side only")
    _git(seed, "push", "-q", "origin", "side")
    _git(seed, "checkout", "-q", "main")
    _git(tmp_path, "clone", "-q", str(origin), str(checkout))
    return seed, checkout


def _merge_in_target(seed: Path, card: str, pr: int = 5) -> str:
    """Merge card/<card> into origin/main from the seed clone (the checkout has not fetched it)."""
    _git(seed, "checkout", "-q", "-b", f"card/{card}")
    (seed / f"{card}.txt").write_text("x\n")
    _git(seed, "add", f"{card}.txt")
    _git(seed, "commit", "-q", "-m", "work")
    _git(seed, "checkout", "-q", "main")
    _git(seed, "merge", "-q", "--no-ff", f"card/{card}", "-m",
         f"Merge pull request #{pr} from jaingxyz/card/{card}")
    _git(seed, "push", "-q", "origin", "main")
    return _git(seed, "rev-parse", "HEAD")


class _Board:
    def __init__(self, cards):
        self.tasks = {c: {"id": f"t_{i}", "title": c, "status": "review"} for i, c in enumerate(cards)}

    def ensure_board_exists(self, **kw):
        return True

    def get_tasks_by_title(self):
        return {c: dict(t) for c, t in self.tasks.items()}

    def create_task(self, **kw):
        c = kw.get("card_id") or kw.get("title")
        self.tasks[c] = {"id": f"t_{c}", "title": c, "status": kw.get("initial_status", "blocked")}
        return self.tasks[c]["id"]

    def move_task(self, tid, target, desc=""):
        for t in self.tasks.values():
            if t["id"] == tid and t["status"] != "done":
                t["status"] = target
        return target

    def status(self, card):
        return self.tasks[card]["status"]


class _Env:
    def __init__(self, tmp_path: Path, monkeypatch, checkout: Path):
        self.tmp = tmp_path
        names = ("tasks", "jobs", "scripts", "learn", "inbox")
        self.tasks_dir, self.jobs_dir, self.scripts_dir, self.state_dir, self.inbox_dir = (
            str(tmp_path / d) for d in names)
        for d in names:
            os.makedirs(tmp_path / d, exist_ok=True)
        self.flags_path = str(tmp_path / "flags.yaml")
        Path(self.flags_path).write_text("kanban_orchestrator: on\nauto_stall_recovery: off\nlearning_log: on\n")
        cfg = tmp_path / "targets.yaml"
        cfg.write_text(
            "default: local-llm-software-factory\n"
            f"worktree_root: {tmp_path / 'wt'}\n"
            "targets:\n"
            "  local-llm-software-factory:\n"
            f"    path: {tmp_path / 'factory'}\n"
            "    gh: jaingxyz/local-llm-software-factory\n    base: main\n    test_command: pytest -q tests\n"
            "  plumerize:\n"
            f"    path: {checkout}\n"
            "    gh: jaingxyz/plumerize\n    base: main\n    test_command: npm test\n")
        monkeypatch.setenv("FACTORY_TARGETS_CONFIG", str(cfg))
        self.checkout = str(checkout)
        self.factory_log = [""]
        self.gh_prs = []
        self.gh_rc = 0
        self.gh_calls = []
        self.merge_calls = []

    def card(self, card, repo_line="", approved=True, pending=True, hold=False):
        Path(self.tasks_dir, f"{card}.md").write_text(f"# {card}\n{repo_line}\n")
        if approved:
            Path(self.jobs_dir, f"{card}.r1.status").write_text("done engine=hermes tests=0 verdict=APPROVE\n")
        if pending:
            Path(self.jobs_dir, f"{card}.merge-pending").write_text("merge script ok; awaiting git log\n")
        if hold:
            Path(self.tasks_dir, f"{card}.hold").write_text("held\n")

    def runner(self, cmd):
        if cmd[:1] == ["git"] and len(cmd) > 2 and cmd[1] == "-C" and cmd[2] == self.checkout:
            p = subprocess.run(cmd, capture_output=True, text=True, env=GIT_ENV)
            return type("P", (), {"stdout": p.stdout, "returncode": p.returncode})()
        if cmd[:1] == ["git"]:  # the factory repo's git log
            return type("P", (), {"stdout": self.factory_log[0], "returncode": 0})()
        if cmd[:3] == ["gh", "pr", "list"]:
            self.gh_calls.append(cmd)
            return type("P", (), {"stdout": json.dumps(self.gh_prs), "returncode": self.gh_rc})()
        return type("P", (), {"stdout": "", "returncode": 1 if "pgrep" in cmd else 0})()

    def merge(self, cmd):
        self.merge_calls.append(cmd)
        return type("P", (), {"returncode": 0})()

    def tick(self, board):
        return tick(tasks_dir=self.tasks_dir, jobs_dir=self.jobs_dir, scripts_dir=self.scripts_dir,
                    flags_path=self.flags_path, state_dir=self.state_dir, runner=self.runner, board=board,
                    merge_runner=self.merge, report_runner=lambda c: None, inbox_dir=self.inbox_dir,
                    launch_fn=lambda *a: None)

    def path(self, *parts):
        return os.path.join(*parts)

    def cleared(self, card):
        return glob.glob(os.path.join(self.jobs_dir, f"{card}.merge-pending.cleared-*"))

    def pending(self, card):
        return os.path.exists(os.path.join(self.jobs_dir, f"{card}.merge-pending"))

    def actions(self):
        return [r["action"] for r in DecisionStore(flags_path=self.flags_path, state_dir=self.state_dir).read_all()]


@pytest.fixture
def env(tmp_path, monkeypatch):
    seed, checkout = _target_repo(tmp_path)
    e = _Env(tmp_path, monkeypatch, checkout)
    e.seed = seed
    return e


def _queue(env, entries):
    os.makedirs(os.path.join(env.inbox_dir, "state"), exist_ok=True)
    with open(os.path.join(env.inbox_dir, "state", "queue.json"), "w") as f:
        json.dump({"cards": entries}, f)


def _queue_cards(env):
    with open(os.path.join(env.inbox_dir, "state", "queue.json")) as f:
        return [e["card"] for e in json.load(f)["cards"]]


def _waiting(env):
    try:
        with open(os.path.join(env.inbox_dir, "state", "waiting.json")) as f:
            return json.load(f)
    except OSError:
        return {}


def test_factory_repo_card_unchanged(env):
    env.card(FACTORY_CARD)  # no Repo: line -> factory repo
    board = _Board([FACTORY_CARD])
    env.tick(board)
    assert board.status(FACTORY_CARD) == "review"
    assert env.pending(FACTORY_CARD) and not env.cleared(FACTORY_CARD)
    env.factory_log[0] = f"Merge pull request #21 from user/card/{FACTORY_CARD}\n"
    env.tick(board)
    assert board.status(FACTORY_CARD) == "done"
    assert env.merge_calls == [] and env.gh_calls == []
    # the factory path is unchanged: the marker is left as before, no .done written here
    assert env.pending(FACTORY_CARD) and not env.cleared(FACTORY_CARD)
    assert not os.path.exists(os.path.join(env.tasks_dir, f"{FACTORY_CARD}.done"))
    assert "merge-pending-cleared" not in env.actions()


def test_target_card_merged_in_target_origin_main(env):
    env.card(PLUM, "Repo: jaingxyz/plumerize. Data class: O.")
    env.card(FOLLOWER, "Repo: jaingxyz/plumerize.", approved=False, pending=False, hold=True)
    _queue(env, [{"card": PLUM}, {"card": FOLLOWER, "after": PLUM, "order": "sequential"}])
    board = _Board([PLUM, FOLLOWER])

    env.tick(board)  # not merged yet anywhere
    assert env.pending(PLUM) and board.status(PLUM) == "review"
    assert FOLLOWER in _waiting(env)

    sha = _merge_in_target(env.seed, PLUM, pr=5)
    env.tick(board)
    merged = Path(env.jobs_dir, f"{PLUM}.merged").read_text()
    assert "PR=https://github.com/jaingxyz/plumerize/pull/5" in merged
    assert f"merge_commit={sha}\nshort={sha[:7]}\n" in merged and "helper=" in merged
    done = Path(env.tasks_dir, f"{PLUM}.done").read_text()
    assert done.startswith(f"merged https://github.com/jaingxyz/plumerize/pull/5 into main at {sha[:7]}")
    assert not env.pending(PLUM) and len(env.cleared(PLUM)) == 1
    assert board.status(PLUM) == "done"
    assert PLUM not in _queue_cards(env)
    assert FOLLOWER not in _waiting(env)
    assert env.merge_calls == []
    assert len(env.gh_calls) == 1  # tick 1 only; tick 2 found the merge in the target git log
    assert "merge-pending-cleared" in env.actions()


def test_target_card_gh_merged_path(env):
    env.card(PLUM, "Repo: jaingxyz/plumerize")
    head = _git(env.seed, "rev-parse", "origin/main")  # on origin/main, but no merge commit names the card
    env.gh_prs = [{"number": 7, "url": "https://github.com/jaingxyz/plumerize/pull/7", "state": "MERGED",
                   "mergeCommit": {"oid": head}}]
    board = _Board([PLUM])
    env.tick(board)
    assert len(env.gh_calls) == 1 and "card/" + PLUM in env.gh_calls[0]
    assert f"merge_commit={head}" in Path(env.jobs_dir, f"{PLUM}.merged").read_text()
    assert os.path.exists(os.path.join(env.tasks_dir, f"{PLUM}.done"))
    assert not env.pending(PLUM) and board.status(PLUM) == "done"
    assert env.merge_calls == []


def test_target_card_gh_merge_commit_not_on_base(env):
    env.card(PLUM, "Repo: jaingxyz/plumerize")
    side = _git(env.seed, "rev-parse", "origin/side")
    env.gh_prs = [{"number": 7, "url": "u", "state": "MERGED", "mergeCommit": {"oid": side}}]
    board = _Board([PLUM])
    env.tick(board)
    assert env.pending(PLUM) and not os.path.exists(os.path.join(env.jobs_dir, f"{PLUM}.merged"))
    assert board.status(PLUM) == "review"


def test_target_card_not_merged_yet(env):
    env.card(PLUM, "Repo: jaingxyz/plumerize")
    board = _Board([PLUM])
    env.tick(board)
    env.tick(board)
    assert env.pending(PLUM) and not env.cleared(PLUM)
    assert not os.path.exists(os.path.join(env.jobs_dir, f"{PLUM}.merged"))
    assert not os.path.exists(os.path.join(env.tasks_dir, f"{PLUM}.done"))
    assert not os.path.exists(os.path.join(env.tasks_dir, f"{PLUM}.failed"))
    assert env.merge_calls == [] and board.status(PLUM) == "review"


def test_target_card_gh_error_fails_closed(env):
    env.card(PLUM, "Repo: jaingxyz/plumerize")
    env.gh_rc = 1
    board = _Board([PLUM])
    env.tick(board)
    assert env.pending(PLUM) and board.status(PLUM) == "review"
    assert env.actions().count("merge-pending-error") == 1


def test_stale_marker_renamed_aside(env):
    env.card(PLUM, "Repo: jaingxyz/plumerize")
    Path(env.jobs_dir, f"{PLUM}.merged").write_text("PR=hand\n")
    board = _Board([PLUM])
    env.tick(board)
    assert not env.pending(PLUM) and len(env.cleared(PLUM)) == 1
    assert Path(env.jobs_dir, f"{PLUM}.merged").read_text() == "PR=hand\n"
    assert not os.path.exists(os.path.join(env.tasks_dir, f"{PLUM}.done"))
    assert env.merge_calls == [] and env.gh_calls == []
    assert board.status(PLUM) == "done"


def test_unresolvable_repo_not_merged(env):
    env.card(PLUM, "Repo: jaingxyz/not-a-target")
    _merge_in_target(env.seed, PLUM)
    board = _Board([PLUM])
    env.tick(board)
    assert env.pending(PLUM) and not env.cleared(PLUM)
    assert not os.path.exists(os.path.join(env.jobs_dir, f"{PLUM}.merged"))
    assert env.merge_calls == [] and env.gh_calls == []
    assert "merge-pending-error" in env.actions()


def test_missing_target_checkout_fails_closed(env, tmp_path):
    env.card(PLUM, "Repo: jaingxyz/plumerize")
    os.rename(env.checkout, str(tmp_path / "moved"))
    logged = []
    cleared = target_merge.clear_target_merge_pending(env.jobs_dir, env.tasks_dir, runner=env.runner,
                                                      log=lambda *a: logged.append(a))
    assert cleared == set()
    assert env.pending(PLUM)
    assert [(c, act) for c, act, _ in logged] == [(PLUM, "merge-pending-error")]
    assert "target checkout missing" in logged[0][2]


def _fetch_fails(env):
    real = env.runner

    def runner(cmd):
        if cmd[:1] == ["git"] and "fetch" in cmd:
            return type("P", (), {"stdout": "", "returncode": 1})()
        return real(cmd)
    return runner


def test_gh_merged_accepted_when_fetch_failed_and_commit_missing(env):
    env.card(PLUM, "Repo: jaingxyz/plumerize")
    env.gh_prs = [{"number": 8, "url": "https://github.com/jaingxyz/plumerize/pull/8", "state": "MERGED",
                   "mergeCommit": {"oid": "a" * 40}}]
    got = target_merge.clear_target_merge_pending(env.jobs_dir, env.tasks_dir, runner=_fetch_fails(env))
    assert got == {PLUM} and not env.pending(PLUM)
    assert "--base" in env.gh_calls[0] and env.gh_calls[0][env.gh_calls[0].index("--base") + 1] == "main"
    assert Path(env.tasks_dir, f"{PLUM}.done").read_text().startswith(
        "merged https://github.com/jaingxyz/plumerize/pull/8 into main at aaaaaaa")


def test_gh_merge_commit_missing_after_good_fetch_not_merged(env):
    env.card(PLUM, "Repo: jaingxyz/plumerize")
    env.gh_prs = [{"number": 8, "url": "u", "state": "MERGED", "mergeCommit": {"oid": "a" * 40}}]
    assert target_merge.clear_target_merge_pending(env.jobs_dir, env.tasks_dir, runner=env.runner) == set()
    assert env.pending(PLUM) and not os.path.exists(os.path.join(env.jobs_dir, f"{PLUM}.merged"))


def test_unreadable_targets_config_leaves_everything_quiet(env, monkeypatch, tmp_path):
    monkeypatch.setenv("FACTORY_TARGETS_CONFIG", str(tmp_path / "missing.yaml"))
    env.card(FACTORY_CARD, "Repo: local-llm-software-factory")
    env.card(PLUM, "Repo: jaingxyz/plumerize")
    logged = []
    cleared = target_merge.clear_target_merge_pending(env.jobs_dir, env.tasks_dir, runner=env.runner,
                                                      log=lambda *a: logged.append(a))
    assert cleared == set()
    assert logged == [] and env.pending(FACTORY_CARD) and env.pending(PLUM) and env.gh_calls == []


def test_stale_marker_with_unresolvable_repo_stays(env):
    env.card(PLUM, "Repo: jaingxyz/not-a-target")
    Path(env.jobs_dir, f"{PLUM}.merged").write_text("PR=hand\n")
    target_merge.clear_target_merge_pending(env.jobs_dir, env.tasks_dir, runner=env.runner)
    assert env.pending(PLUM) and not env.cleared(PLUM)


# ── metrics: target-repo merges count as merged on the dashboard ────────────────────────────

def _subprocess_runner(cmd):
    p = subprocess.run(cmd, capture_output=True, text=True, env=GIT_ENV)
    return type("P", (), {"stdout": p.stdout, "returncode": p.returncode})()


def test_metrics_counts_target_repo_merge_from_marker(env):
    from factory.metrics import collector as col

    env.card(PLUM, "Repo: jaingxyz/plumerize", pending=False)
    env.card(FACTORY_CARD, "", pending=False)
    sha = _merge_in_target(env.seed, PLUM, pr=5)
    _git(env.checkout, "fetch", "-q", "origin", "main")
    Path(env.jobs_dir, f"{PLUM}.merged").write_text(
        f"PR=https://github.com/jaingxyz/plumerize/pull/5\nmerge_commit={sha}\nshort={sha[:7]}\nwhen=x\nhelper=t\n")
    Path(env.jobs_dir, f"{FACTORY_CARD}.merged").write_text("merged by hand\n")  # factory card: unchanged

    merges = col.target_marker_merges(env.jobs_dir, env.tasks_dir, set(), _subprocess_runner, {})
    assert [m["card"] for m in merges] == [PLUM]
    m = merges[0]
    assert m["sha"] == sha and m["pr"] == 5 and m["added"] == 1 and m["removed"] == 0
    assert m["repo_url"] == "https://github.com/jaingxyz/plumerize"
    assert m["ts"] == int(_git(env.checkout, "show", "-s", "--format=%ct", sha))
    # a card already counted from the factory log is not added twice
    assert col.target_marker_merges(env.jobs_dir, env.tasks_dir, {PLUM}, _subprocess_runner, {}) == []

    factory_pr5 = {"number": 5, "additions": 999, "deletions": 999}
    snap = col.compute([], {"cards": {}, "cap_raises": None}, None, merges, None, None, {}, 0, {5: factory_pr5},
                       None, None, "https://github.com/jaingxyz/local-llm-software-factory", [], float(m["ts"] + 60))
    row = next(r for r in snap["cards"]["table"] if r["card"] == PLUM)
    assert row["state"] == "merged"
    assert row["pr_url"] == "https://github.com/jaingxyz/plumerize/pull/5"
    assert (row["lines_added"], row["lines_removed"]) == (1, 0)  # not the factory repo's PR #5
    assert snap["headline"]["cards_merged"] == 1
