"""factory-96: the Rust start pick equals the dispatcher's, card for card.

Hermetic: every fixture is a temp tasks/ jobs/ scripts/ inbox tree plus a tiny
temp git repo for the merged set; no live factory, no flag is read or set.
The Python side is ``factory.kanban.start_pick`` (the selection ``tick()``
runs); the Rust side is the real binary (``--dry-run``), which reads the same
dirs and runs ``git log`` in the temp repo itself.  Both start picks (the card
that would start, not only the ready set) must match, and so must the
expected card.
"""
import json
import os
import shutil
import subprocess

import pytest

from factory.kanban import controller_parity as cp
from factory.kanban.cards import get_merged_cards_from_git, parse_merge_log
from factory.kanban.start_pick import start_pick

needs_cargo = pytest.mark.skipif(shutil.which("cargo") is None, reason="cargo not available")

FLAGS = "controller: rust-shadow\nkanban_orchestrator: on\n"
GIT_ENV = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid",
               GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")


@pytest.fixture(scope="module")
def binary():
    if shutil.which("cargo") is None:
        pytest.skip("cargo not available")
    return cp.build_binary()


def _git(repo, *args):
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, env=GIT_ENV)


class Factory:
    """One hermetic fixture: dirs, a queue, and a git repo with merges on main."""

    def __init__(self, tmp_path):
        self.root = tmp_path
        self.tasks = tmp_path / "tasks"
        self.jobs = tmp_path / "jobs"
        self.scripts = tmp_path / "scripts"
        self.inbox = tmp_path / "inbox"
        self.repo = tmp_path / "repo"
        for d in (self.tasks, self.jobs, self.scripts, self.inbox / "state", self.repo / "config"):
            d.mkdir(parents=True)
        (self.repo / "config" / "factory-flags.yaml").write_text(FLAGS)
        (self.repo / "README").write_text("x\n")
        _git(tmp_path, "init", "-q", "-b", "main", str(self.repo))
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "-m", "init")
        self.queue = []
        self.crons = []
        self.prs = 100

    def card(self, card, body="", queue=True, after=None):
        (self.tasks / f"{card}.md").write_text(body if body.startswith("#") else f"# {card}\n{body}")
        if queue:
            self.queue.append({"card": card, "after": after,
                               "order": "sequential" if after else "listed"})
        return self

    def marker(self, d, name, text=""):
        (getattr(self, d) / name).write_text(text)
        return self

    def merge(self, branch, title):
        """A GitHub-style PR merge commit of ``user/<branch>`` on main."""
        _git(self.repo, "checkout", "-q", "-b", branch)
        (self.repo / branch.replace("/", "_")).write_text(branch)
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "-m", title)
        _git(self.repo, "checkout", "-q", "main")
        self.prs += 1
        _git(self.repo, "merge", "-q", "--no-ff", branch,
             "-m", f"Merge pull request #{self.prs} from jaingxyz/{branch}", "-m", title)
        return self

    def python(self):
        (self.inbox / "state" / "queue.json").write_text(json.dumps({"cards": self.queue}))
        merged = get_merged_cards_from_git(str(self.repo), jobs_dir=str(self.jobs), tasks_dir=str(self.tasks))
        return start_pick(str(self.tasks), str(self.jobs), str(self.scripts),
                          self.queue, merged, self.crons)

    def rust(self, binary):
        (self.inbox / "state" / "queue.json").write_text(json.dumps({"cards": self.queue}))
        cmd = [binary, "--repo-root", str(self.repo), "--dry-run",
               "--queue", str(self.inbox / "state" / "queue.json"),
               "--waiting", str(self.inbox / "state" / "waiting.json"),
               "--tasks-dir", str(self.tasks), "--jobs-dir", str(self.jobs),
               "--scripts-dir", str(self.scripts),
               "--active-crons", json.dumps(self.crons), "--agent-running", "false"]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        assert res.returncode == 0, res.stderr
        return json.loads(res.stdout)

    def assert_pick(self, binary, expected):
        py_pick, ready = self.python()
        out = self.rust(binary)
        assert py_pick == expected, f"python picked {py_pick} (ready {ready})"
        assert out["next_card"] == py_pick, f"rust picked {out['next_card']}, python {py_pick} (ready {ready})"
        if expected is not None and not self.crons:
            assert out["status"] == "started"
        return ready


@pytest.fixture
def fx(tmp_path):
    return Factory(tmp_path)


# --- tonight (2026-11-24): the live shapes that diverged ---------------------------------


@needs_cargo
def test_56b_waits_while_56a_is_held(fx, binary):
    fx.card("factory-56a-x").card("factory-56b-factory-scrub-garvis-mentions", after="factory-56a-x")
    fx.marker("tasks", "factory-56a-x.hold", "AUTO_MAX_CAP\n")
    fx.assert_pick(binary, None)


@needs_cargo
def test_56b_waits_while_56a_is_unmerged(fx, binary):
    fx.card("factory-56a-x").card("factory-56b-y", after="factory-56a-x")
    assert fx.assert_pick(binary, "factory-56a-x") == ["factory-56a-x"]
    fx.marker("jobs", "factory-56a-x.r1.status", "running engine=claude\n")
    fx.assert_pick(binary, None)
    # merged via a jobs/ marker (not yet pruned from the queue): 56b may start
    fx.marker("jobs", "factory-56a-x.merged", "")
    fx.assert_pick(binary, "factory-56b-y")


@needs_cargo
def test_held_head_65_blocks_the_sequential_chain(fx, binary):
    fx.card("factory-65-s7-rust-shadow-parity")
    chain = ["factory-66-l4-import-fix-and-eval-promote", "factory-46e-x", "factory-47b-y", "factory-54-z"]
    prev = "factory-65-s7-rust-shadow-parity"
    for c in chain:
        fx.card(c, after=prev)
        prev = c
    fx.marker("tasks", "factory-65-s7-rust-shadow-parity.hold", "until rust cutover exit criteria\n")
    fx.assert_pick(binary, None)


@needs_cargo
def test_tonight_queue_and_factory_91_after_the_direct_merge(fx, binary):
    fx.card("factory-65-s7-rust-shadow-parity")
    fx.card("factory-66-l4", after="factory-65-s7-rust-shadow-parity").card("factory-46e-x", after="factory-66-l4")
    fx.card("factory-56a-x").card("factory-56b-y", after="factory-56a-x")
    fx.card("factory-91-memory-graceful-degrade",
            "Data class: O.\nDepends: factory-90-hermes-builder-reliability (PR #124).\n")
    fx.card("factory-90-hermes-builder-reliability", queue=False)
    fx.marker("tasks", "factory-65-s7-rust-shadow-parity.hold").marker("tasks", "factory-56a-x.hold")
    # 90 not merged anywhere yet: 91 waits; 90 itself has no queue entry but is a
    # card, so it is the pick (outside-the-queue cards follow the queue).
    fx.assert_pick(binary, "factory-90-hermes-builder-reliability")
    # #124 merged from direct/, not card/: the old parser missed it.
    fx.merge("direct/hermes-builder-reliability", "direct: factory-90 Hermes builder profile + resume")
    assert fx.assert_pick(binary, "factory-91-memory-graceful-degrade") == ["factory-91-memory-graceful-degrade"]


@needs_cargo
def test_done_or_merged_marker_alone_satisfies_depends(fx, binary):
    fx.card("factory-91-a", "Depends on factory-90.\n")
    fx.assert_pick(binary, None)
    fx.marker("tasks", "factory-90-hermes-builder-reliability.done", "merged d85a67e\n")
    fx.assert_pick(binary, "factory-91-a")
    (fx.tasks / "factory-90-hermes-builder-reliability.done").unlink()
    fx.marker("jobs", "factory-90-hermes-builder-reliability.merged")
    fx.assert_pick(binary, "factory-91-a")


# --- each eligibility rule -------------------------------------------------------------------


@needs_cargo
def test_depends_tokens(fx, binary):
    fx.card("factory-10-a", "# factory-10-a\nEngine: claude.\nRuns only after factory-3 and card-4b.\n")
    fx.card("factory-11-b", "Chain after factory-2-x\n")
    fx.card("factory-12-c", "Depends on (see notes). factory-77\n")
    fx.assert_pick(binary, None)
    fx.merge("card/factory-2-x-full", "factory-2-x-full")
    fx.assert_pick(binary, "factory-11-b")
    fx.merge("card/factory-3", "factory-3").merge("card/card-4b", "card-4b")
    fx.assert_pick(binary, "factory-10-a")


@needs_cargo
def test_body_section_ends_the_header(fx, binary):
    fx.card("factory-1", "Build\nDepends: factory-99\n")
    fx.assert_pick(binary, "factory-1")


@needs_cargo
def test_superseded_card_is_skipped_and_does_not_block(fx, binary):
    fx.card("factory-1-old", "# SUPERSEDED by factory-2\n").card("factory-2-new", after="factory-1-old")
    fx.assert_pick(binary, "factory-2-new")


@needs_cargo
def test_leftover_r1_wrapper_and_started_residue(fx, binary):
    fx.card("factory-1").card("factory-2").card("factory-3").card("factory-4").card("factory-5")
    fx.marker("scripts", "fj-factory-1-claude-r1.sh", "#!/bin/sh\n")
    fx.marker("scripts", "fj-factory-5-claude-r2.sh", "#!/bin/sh\n")  # only r1 wrappers count
    fx.marker("jobs", "factory-2.started").marker("jobs", "factory-3.r1.status", "done engine=claude\n")
    fx.marker("jobs", "factory-4.state")
    fx.assert_pick(binary, "factory-5")


@needs_cargo
def test_failed_hold_merged_and_active_cron(fx, binary):
    for c in ("factory-1", "factory-2", "factory-3", "factory-4", "factory-5"):
        fx.card(c)
    fx.marker("tasks", "factory-1.failed", "stuck\n").marker("tasks", "factory-2.hold")
    fx.merge("card/factory-3", "factory-3")
    fx.crons = ["fj-factory-4-claude-r1"]
    fx.assert_pick(binary, "factory-5")
    out = fx.rust(binary)
    assert (out["slots_used"], out["status"]) == (1, "running")


@needs_cargo
def test_typo_after_is_not_done(fx, binary):
    fx.card("factory-1", after="factory-0-typo").card("factory-2")
    fx.assert_pick(binary, "factory-2")


@needs_cargo
def test_queue_order_beats_card_order_and_others_follow(fx, binary):
    fx.card("factory-9").card("factory-3", queue=False).card("factory-1", queue=False)
    assert fx.assert_pick(binary, "factory-9") == ["factory-9", "factory-1", "factory-3"]
    fx.queue = []
    fx.assert_pick(binary, "factory-1")


@needs_cargo
def test_card_merged_from_direct_by_prefix_is_not_started(fx, binary):
    fx.card("factory-90-hermes-builder-reliability").card("factory-92")
    fx.merge("direct/hermes-builder-reliability", "direct: factory-90 Hermes builder")
    fx.assert_pick(binary, "factory-92")


HEADER_CORPUS = [
    "Depends: factory-90-hermes-builder-reliability.",
    "Depends on factory-1, factory-2a-x- and card-12b.",
    "Runs only after factory-5. Also factory-6",
    "Run after factory-5",
    "runs   after factory-7/factory-8",
    "Chain after factory-7/factory-8",
    "HELD until factory-9 merges",
    "Depends on (see notes). factory-12",
    "Depends: factory-card, factory-cards, card-id, factory-orchestrator",
    "Independent of factory-1",
    "Engine: claude. Depends: Factory-1 factory-2",
    "DEPENDENCY: factory-3; Dependencies: factory-4",
    "## Order: 3\nDepends: factory-5",
    "Order: 50",
    "Build\nDepends: factory-1",
    "1. Do it\nDepends: factory-1",
    "1.x\nDepends: factory-1",
    "Files to touch\nDepends: factory-1",
    "Builder note\nDepends: factory-1",
    "\n" * 30 + "Depends: factory-1",
    "Depends:",
    "Depends.",
    "depends onfactory-3",
    "x-factory-5 depends factory-6_x",
    "Depends: factory-é1 factory-2",
    "Depends: factory-inbox, factory-1",
    "Depends: factory-134-intake-plan-claude.\nHold or supersede the parent and enqueue the children in dependency order through factory-inbox only (release plus order listed).",
    "DEPENDENCY: see notes. factory-3",
]


@needs_cargo
def test_header_corpus_ready_sets_match(tmp_path, binary):
    """Each corpus header is its own card; merged sets toggle which deps are met.

    The ready set (eligibility and Order) must match on every merged set, so
    the Rust header parser agrees with ``parse_card_metadata`` on the corpus.
    """
    from factory.kanban.controller_parity import check, live_paths

    paths = live_paths(str(tmp_path / "hermes"), str(tmp_path / "repo"))
    for d in (paths["tasks_dir"], paths["jobs_dir"], paths["scripts_dir"],
              os.path.dirname(paths["queue"]), os.path.dirname(paths["flags"])):
        os.makedirs(d, exist_ok=True)
    with open(paths["flags"], "w") as f:
        f.write(FLAGS)
    for i, header in enumerate(HEADER_CORPUS):
        with open(os.path.join(paths["tasks_dir"], f"factory-{200 + i}-c.md"), "w") as f:
            f.write(f"# factory-{200 + i}-c\n{header}\n")
    merged_sets = [set(), {"factory-1", "factory-5", "factory-7", "factory-90"},
                   {"factory-2", "factory-3", "factory-4", "factory-6_x", "factory-8", "factory-9",
                    "factory-12", "card-12b", "factory-2a-x"}]
    sizes = []
    for merged in merged_sets:
        rc, msg = check(paths, merged, binary=binary, repo_root=str(tmp_path / "repo"))
        assert rc == 0, f"{sorted(merged)}: {msg}"
        sizes.append(tuple(cp.python_ready_set(paths, merged)))
    # Not vacuous: each merged set makes a different set of corpus cards eligible.
    assert len(set(sizes)) == len(sizes), sizes
    # Order: header beats the name (factory-213 has `Order: 50`; factory-212's
    # `Order: 3` card waits on factory-5 until it merges).
    assert cp.python_ready_set(paths, set())[0] == "factory-213-c"
    assert cp.python_ready_set(paths, merged_sets[1])[0] == "factory-212-c"


# --- merged-set parsing (no cargo) -----------------------------------------------------------


def test_parse_merge_log_card_direct_and_prose():
    log = ("\x1eMerge pull request #124 from u/direct/hermes-builder-reliability\n"
           "direct: factory-90 Hermes builder profile\n\n"
           "\x1eMerge pull request #121 from u/direct/hermes-default-engine\n"
           "direct: default builder (replaces factory-88)\n\n"
           "\x1eMerge pull request #139 from u/card/factory-95-x\nfactory-95-x\n\n"
           "\x1eMerge pull request #7 from u/direct/factory-70-fix\nfix\nCard: factory-71\n\n"
           "\x1eMerge pull request #8 from u/direct/followup\nfactory-56a follow-up: tweak\n\n"
           "\x1eMerge branch 'card/factory-3' into main\n\n")
    assert parse_merge_log(log) == {"factory-3", "factory-70-fix", "factory-71", "factory-90", "factory-95-x"}
    # old %s-only output (test runners): card/ subjects only
    assert parse_merge_log("Merge pull request #1 from u/card/factory-1\n"
                           "Merge pull request #2 from u/direct/x\n") == {"factory-1"}


def test_get_merged_cards_reads_git_and_markers(fx):
    fx.merge("direct/hermes-builder-reliability", "direct: factory-90 Hermes builder profile")
    fx.merge("card/factory-95-x", "factory-95-x")
    fx.marker("jobs", "factory-7.merged").marker("tasks", "factory-8.done").marker("jobs", ".merged")
    assert get_merged_cards_from_git(str(fx.repo)) == {"factory-90", "factory-95-x"}
    assert get_merged_cards_from_git(str(fx.repo), jobs_dir=str(fx.jobs), tasks_dir=str(fx.tasks)) == {
        "factory-90", "factory-95-x", "factory-7", "factory-8"}
