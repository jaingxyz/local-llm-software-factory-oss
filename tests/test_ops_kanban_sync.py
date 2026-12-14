"""Tests for ops/hermes/factory-kanban-sync.sh: .done markers, triage, quiet done cards; card 26 flags."""
import hashlib
import json
import os
import subprocess
import sys

import yaml

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SYNC_SH = os.path.join(REPO_ROOT, "ops", "hermes", "factory-kanban-sync.sh")
FLAGS = os.path.join(REPO_ROOT, "config", "factory-flags.yaml")

# Fake `hermes kanban` backed by a JSON file; source-status rules mirror hermes_cli/kanban_db.py.
FAKE_HERMES = r'''#!{py}
import json, os, sys
db, log = os.environ["FAKE_DB"], os.environ["FAKE_LOG"]
a = sys.argv[1:]
open(log, "a").write(json.dumps(a) + "\n")
if a[:3] == ["kanban", "boards", "list"]: print("software-factory"); sys.exit(0)
a = a[3:] if a[:2] == ["kanban", "--board"] else a[1:]
tasks = json.load(open(db)) if os.path.exists(db) else {{}}
cmd = a[0]
ALLOWED = {{"complete": ("running", "ready", "blocked", "review"), "promote": ("todo", "blocked"),
           "unblock": ("blocked", "scheduled"), "block": ("running", "ready"), "reopen-review": ("review",),
           "schedule": ("todo", "ready", "running", "blocked"), "request-review": ("running", "ready")}}
DEST = {{"complete": "done", "promote": "ready", "unblock": "ready", "block": "blocked",
        "reopen-review": "ready", "schedule": "scheduled", "request-review": "review"}}
def _opt(flag):
    if flag in a:
        i = a.index(flag)
        if i + 1 < len(a):
            return a[i + 1]
    return None
if cmd == "list": print(json.dumps([dict(t) for t in tasks.values()]))
elif cmd == "show": print(json.dumps({{"task": tasks[a[1]]}}))
elif cmd == "create":
    tid = "t_%04x" % (len(tasks) + 1)
    rec = {{"id": tid, "title": a[1], "status": a[a.index("--initial-status") + 1] if "--initial-status" in a else "blocked"}}
    body = _opt("--body")
    if body is not None:
        rec["body"] = body
    tasks[tid] = rec
    print(json.dumps({{"id": tid}}))
elif cmd == "edit":
    t = tasks[a[1]]
    body, title = _opt("--body"), _opt("--title")
    if body is not None:
        t["body"] = body
    if title is not None:
        t["title"] = title
elif cmd in ALLOWED:
    t = tasks[a[1]]
    if t["status"] in ALLOWED[cmd]: t["status"] = DEST[cmd]
    else: sys.exit(1)
json.dump(tasks, open(db, "w"))
'''


def _setup(tmp_path, tasks=None, state=None):
    home = tmp_path / "home"
    (home / ".local" / "bin").mkdir(parents=True)
    tdir = home / ".hermes" / "handoffs" / "tasks"
    jdir = home / ".hermes" / "handoffs" / "jobs"
    tdir.mkdir(parents=True)
    jdir.mkdir(parents=True)
    repo = home / "code" / "local-llm-software-factory"
    repo.mkdir(parents=True)
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run(git[:3] + ["init", "-q", "-b", "main"], check=True)
    subprocess.run(git + ["commit", "-q", "--allow-empty", "-m", "init"], check=True)
    fake = home / ".local" / "bin" / "hermes"
    fake.write_text(FAKE_HERMES.format(py=sys.executable))
    fake.chmod(0o755)
    db, log = tmp_path / "db.json", tmp_path / "calls.log"
    if tasks:
        db.write_text(json.dumps(tasks))
    if state:
        (jdir / "kanban-sync-state.json").write_text(json.dumps(state))
    py_path = REPO_ROOT + (os.pathsep + os.environ["PYTHONPATH"] if os.environ.get("PYTHONPATH") else "")
    env = dict(os.environ, HOME=str(home), FAKE_DB=str(db), FAKE_LOG=str(log), PYTHONPATH=py_path)
    # factory-223: arm the first-write lock so these runs write (the marker holds the script hash)
    (jdir / "kanban-mirror.armed").write_text(hashlib.sha256(open(SYNC_SH, "rb").read()).hexdigest())
    return tdir, jdir, db, log, env


def _run(env):
    res = subprocess.run(["bash", SYNC_SH], env=env, capture_output=True, text=True, timeout=120)
    assert res.returncode == 0, res.stderr
    return res.stdout


def _calls(log):
    return [json.loads(l) for l in log.read_text().splitlines()] if log.exists() else []


MOVES = {"complete", "promote", "unblock", "block", "reopen-review", "schedule", "request-review", "specify"}


def _moves(log):
    return [c for c in _calls(log) if len(c) > 3 and c[3] in MOVES]


def test_done_marker_moves_card_to_done(tmp_path):
    tdir, jdir, db, log, env = _setup(tmp_path)
    (tdir / "factory-03-foo.md").write_text("# card\n")
    (tdir / "factory-03-foo.done").write_text("merged via PR #15\nmore\n")
    out = _run(env)
    task = next(iter(json.loads(db.read_text()).values()))
    assert task["status"] == "done"
    assert "merged (merged via PR #15)" in out
    assert "move incomplete" not in out


def test_merge_commit_wins_over_done_marker(tmp_path):
    tdir, jdir, db, log, env = _setup(tmp_path)
    repo = tmp_path / "home" / "code" / "local-llm-software-factory"
    msg = "Merge pull request #42 from someone/card/factory-05-bar"
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t",
                    "commit", "-q", "--allow-empty", "-m", "x"], check=True)
    base = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD~1"], capture_output=True, text=True).stdout.strip()
    tree = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD^{tree}"], capture_output=True, text=True).stdout.strip()
    merge = subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", "commit-tree", tree,
                            "-p", "HEAD", "-p", base, "-m", msg], capture_output=True, text=True, check=True).stdout.strip()
    subprocess.run(["git", "-C", str(repo), "update-ref", "refs/heads/main", merge], check=True)
    (tdir / "factory-05-bar.md").write_text("# card\n")
    (tdir / "factory-05-bar.done").write_text("whatever\n")
    out = _run(env)
    assert "merged PR #42" in out


def test_triage_card_never_specified_and_warns_once(tmp_path):
    tdir, jdir, db, log, env = _setup(tmp_path, tasks={"t_0001": {"id": "t_0001", "title": "factory-19-x", "status": "triage"}})
    (tdir / "factory-19-x.md").write_text("# card\n")
    (tdir / "factory-19-x.done").write_text("merged PR #21\n")
    out = _run(env)
    assert out.count("cannot leave triage: factory-19-x") == 1
    assert "move incomplete" not in out
    assert not any("specify" in c or "decompose" in c for c in _calls(log))
    assert _moves(log) == []
    # second run: still in triage, stays quiet
    out2 = _run(env)
    assert "cannot leave triage" not in out2 and "move incomplete" not in out2
    # once moved out of triage by hand, the next sync completes it via allowed CLI calls
    tasks = json.loads(db.read_text())
    tasks["t_0001"]["status"] = "todo"
    db.write_text(json.dumps(tasks))
    _run(env)
    assert json.loads(db.read_text())["t_0001"]["status"] == "done"
    assert not any("specify" in c for c in _calls(log))


def test_done_card_with_non_done_target_is_silent(tmp_path):
    tasks = {"t_0001": {"id": "t_0001", "title": "factory-30-y", "status": "done"}}
    state = {"factory-30-y": {"id": "t_0001", "key": "merged", "desc": "merged (x)", "col": "done"}}
    tdir, jdir, db, log, env = _setup(tmp_path, tasks=tasks, state=state)
    (tdir / "factory-30-y.md").write_text("# card\n")  # no rounds => queued => ready
    for _ in range(2):
        out = _run(env)
        assert out == ""
    assert _moves(log) == []
    assert json.loads(db.read_text())["t_0001"]["status"] == "done"


def test_flags_three_on_breaker_shadow():
    data = yaml.safe_load(open(FLAGS))
    for k in ("auto_stall_recovery", "kanban_orchestrator", "learning_loop"):
        assert data[k] is True  # bare `on` parses as YAML 1.1 true
    assert data["circuit_breaker"] is True  # `on`; shadow->on approved by the maintainer 2026-11-02
    from factory.flags import get_flag
    assert get_flag("kanban_orchestrator") == "on"
    assert get_flag("circuit_breaker") == "on"


def _write_queue(home, cards):
    qdir = home / ".hermes" / "handoffs" / "inbox" / "state"
    qdir.mkdir(parents=True, exist_ok=True)
    (qdir / "queue.json").write_text(json.dumps({"cards": cards}))


def test_waiting_on_after_maps_to_scheduled(tmp_path):
    tdir, jdir, db, log, env = _setup(tmp_path)
    home = tmp_path / "home"
    _write_queue(home, [
        {"card": "factory-40-a", "after": None, "order": "listed"},
        {"card": "factory-40-b", "after": "factory-40-a", "order": "sequential"},
    ])
    (tdir / "factory-40-a.md").write_text("# card\n")
    (tdir / "factory-40-b.md").write_text("# card\n")
    out = _run(env)
    tasks = json.loads(db.read_text())
    ids = {t["title"]: tid for tid, t in tasks.items()}
    assert tasks[ids["factory-40-b"]]["status"] == "scheduled"
    assert tasks[ids["factory-40-a"]]["status"] == "ready"


def test_runnable_queue_head_stays_ready(tmp_path):
    tdir, jdir, db, log, env = _setup(tmp_path)
    home = tmp_path / "home"
    _write_queue(home, [
        {"card": "factory-41-a", "after": None, "order": "listed"},
        {"card": "factory-41-b", "after": "factory-41-a", "order": "sequential"},
    ])
    (tdir / "factory-41-a.md").write_text("# card\n")
    (tdir / "factory-41-b.md").write_text("# card\n")
    out = _run(env)
    tasks = json.loads(db.read_text())
    ids = {t["title"]: tid for tid, t in tasks.items()}
    assert tasks[ids["factory-41-a"]]["status"] == "ready"


def test_orphan_card_not_in_queue_stays_ready(tmp_path):
    tdir, jdir, db, log, env = _setup(tmp_path)
    home = tmp_path / "home"
    _write_queue(home, [{"card": "factory-42-x", "after": None, "order": "listed"}])
    (tdir / "factory-42-y.md").write_text("# card\n")
    out = _run(env)
    tasks = json.loads(db.read_text())
    tid = next(iter(tasks))
    assert tasks[tid]["status"] == "ready"


def test_plan_backlog_blocked_moves_to_scheduled_and_is_never_completed(tmp_path):
    tdir, jdir, db, log, env = _setup(tmp_path, tasks={"t_9001": {"id": "t_9001", "title": "PLAN BACKLOG — do not complete", "status": "blocked", "created_by": "taskfree-plan-lineup", "idempotency_key": "plan-lineup-20261201:backlog-parent"}})
    out = _run(env)
    tasks = json.loads(db.read_text())
    assert tasks["t_9001"]["status"] == "scheduled"
    assert "complete" not in [c[3] for c in _moves(log)]


def test_queue_stalled_nothing_runnable_nothing_building_keeps_ready_signal(tmp_path):
    tdir, jdir, db, log, env = _setup(tmp_path, tasks={"t_9002": {"id": "t_9002", "title": "factory-43-a", "status": "blocked"}})
    home = tmp_path / "home"
    _write_queue(home, [{"card": "factory-43-a", "after": None, "order": "listed"}])
    (tdir / "factory-43-a.md").write_text("# card\n")
    (tdir / "factory-43-a.failed").write_text("x\n")
    out = _run(env)
    tasks = json.loads(db.read_text())
    tid = next(tid for tid, t in tasks.items() if t["title"] == "factory-43-a")
    assert "queue stalled" in out
    assert tasks[tid]["status"] == "ready"
    out2 = _run(env)
    assert "queue stalled" not in out2  # factory-223: unchanged cards are not re-logged
    assert json.loads(db.read_text())[tid]["status"] == "ready"
    # no blocked<->ready flip: reopen/block is not used to shuttle the card
    verbs = [c[3] for c in _moves(log)]
    assert "block" not in verbs or verbs.count("unblock") <= 1

def test_claim_lane_on_skips_maintained_sync(tmp_path):
    tdir, jdir, db, log, env = _setup(tmp_path)
    flags = tmp_path / "flags.yaml"
    flags.write_text("kanban_claim_lane: on\n")
    env["FACTORY_FLAGS"] = str(flags)
    (tdir / "factory-50-a.md").write_text("# card\n")
    res = subprocess.run(["bash", SYNC_SH], env=env, capture_output=True, text=True, timeout=120)
    assert res.returncode == 0, res.stderr
    assert "kanban_claim_lane is on" in res.stderr
    assert _calls(log) == []

def test_head_in_review_successor_waits_no_stall(tmp_path):
    tdir, jdir, db, log, env = _setup(tmp_path)
    home = tmp_path / "home"
    _write_queue(home, [
        {"card": "factory-44-a", "after": None, "order": "listed"},
        {"card": "factory-44-b", "after": "factory-44-a", "order": "sequential"},
    ])
    (tdir / "factory-44-a.md").write_text("# card\n")
    (tdir / "factory-44-b.md").write_text("# card\n")
    (jdir / "factory-44-a.r1.status").write_text(
        "done engine=hermes tests=0 guest=skip review_route=hermes-cron-claude-tokenfile-fallback verdict=APPROVE\n"
    )
    out = _run(env)
    tasks = json.loads(db.read_text())
    ids = {t["title"]: tid for tid, t in tasks.items()}
    assert "queue stalled" not in out
    assert tasks[ids["factory-44-a"]]["status"] == "review"
    assert tasks[ids["factory-44-b"]]["status"] == "scheduled"
    out2 = _run(env)
    assert "queue stalled" not in out2
    assert json.loads(db.read_text())[ids["factory-44-a"]]["status"] == "review"

def test_listed_card_behind_failed_chain_stays_runnable(tmp_path):
    tdir, jdir, db, log, env = _setup(tmp_path)
    home = tmp_path / "home"
    _write_queue(home, [
        {"card": "factory-45-a", "after": None, "order": "listed"},
        {"card": "factory-45-b", "after": None, "order": "listed"},
    ])
    (tdir / "factory-45-a.md").write_text("# card\n")
    (tdir / "factory-45-b.md").write_text("# card\n")
    (tdir / "factory-45-a.failed").write_text("x\n")
    out = _run(env)
    tasks = json.loads(db.read_text())
    ids = {t["title"]: tid for tid, t in tasks.items()}
    assert "queue stalled" not in out
    assert tasks[ids["factory-45-a"]]["status"] == "blocked"
    assert tasks[ids["factory-45-b"]]["status"] == "ready"

def test_merged_marker_unblocks_after_successor(tmp_path):
    tdir, jdir, db, log, env = _setup(tmp_path)
    home = tmp_path / "home"
    _write_queue(home, [
        {"card": "factory-46-a", "after": None, "order": "listed"},
        {"card": "factory-46-b", "after": "factory-46-a", "order": "sequential"},
    ])
    (tdir / "factory-46-a.md").write_text("# card\n")
    (tdir / "factory-46-b.md").write_text("# card\n")
    (jdir / "factory-46-a.merged").write_text("merged 2026-12-02 08:37:41\n")
    out = _run(env)
    tasks = json.loads(db.read_text())
    ids = {t["title"]: tid for tid, t in tasks.items()}
    assert tasks[ids["factory-46-a"]]["status"] == "done"
    assert tasks[ids["factory-46-b"]]["status"] == "ready"
    assert "queue stalled" not in out

def test_in_flight_head_parks_later_queued_cards(tmp_path):
    """An earlier in-flight queue card parks later cards, even if their after is missing or already merged."""
    tdir, jdir, db, log, env = _setup(tmp_path)
    home = tmp_path / "home"
    _write_queue(home, [
        {"card": "factory-47-a", "after": None, "order": "listed"},
        {"card": "factory-47-b", "after": None, "order": "listed"},
        {"card": "factory-47-c", "after": "factory-47-z", "order": "sequential"},
    ])
    for name in ("factory-47-a", "factory-47-b", "factory-47-c", "factory-47-z"):
        (tdir / f"{name}.md").write_text("# card\n")
    (tdir / "factory-47-z.done").write_text("merged\n")
    (jdir / "factory-47-a.r1.status").write_text("running engine=hermes round=1\n")
    out = _run(env)
    tasks = json.loads(db.read_text())
    ids = {t["title"]: tid for tid, t in tasks.items()}
    assert "queue stalled" not in out
    assert tasks[ids["factory-47-a"]]["status"] == "ready"  # building maps to ready
    assert tasks[ids["factory-47-b"]]["status"] == "scheduled"
    assert tasks[ids["factory-47-c"]]["status"] == "scheduled"
    assert "waiting on factory-47-a" in out


def test_round_capped_head_is_not_runnable_queue_still_alerts(tmp_path):
    """A head out of auto rounds (stuck) must not count as runnable and hide a deadlock."""
    tdir, jdir, db, log, env = _setup(tmp_path)
    home = tmp_path / "home"
    _write_queue(home, [
        {"card": "factory-48-a", "after": None, "order": "listed"},
        {"card": "factory-48-b", "after": "factory-48-a", "order": "sequential"},
    ])
    (tdir / "factory-48-a.md").write_text("# card\n")
    (tdir / "factory-48-b.md").write_text("# card\n")
    (jdir / "factory-48-a.r4.status").write_text("done engine=claude tests=0 verdict=CHANGES REQUESTED\n")
    out = _run(env)
    tasks = json.loads(db.read_text())
    ids = {t["title"]: tid for tid, t in tasks.items()}
    assert "queue stalled" in out
    assert tasks[ids["factory-48-a"]]["status"] == "ready"
    assert tasks[ids["factory-48-b"]]["status"] == "scheduled"


def test_plan_backlog_left_in_ready_moves_to_scheduled(tmp_path):
    tasks = {"t_9003": {"id": "t_9003", "title": "PLAN BACKLOG — do not complete", "status": "ready"}}
    tdir, jdir, db, log, env = _setup(tmp_path, tasks=tasks)
    _run(env)
    assert json.loads(db.read_text())["t_9003"]["status"] == "scheduled"
    assert "complete" not in [c[3] for c in _moves(log)]
    _run(env)  # idempotent: already scheduled, no further moves
    assert [c[3] for c in _moves(log)] == ["schedule"]


def test_readable_title_and_body_from_task_file(tmp_path):
    tdir, jdir, db, log, env = _setup(tmp_path)
    card = "factory-156-merge-gate-target-repo-a-a"
    (tdir / f"{card}.md").write_text(
        f"# {card} — Resolve the card's target slug in factory-merge-pr.sh\n"
        "Repo: local-llm-software-factory.\n"
    )
    (tdir / f"{card}.done").write_text("merged via PR #273\n")
    _run(env)
    task = next(iter(json.loads(db.read_text()).values()))
    assert task["title"].startswith("Resolve the card's target slug")
    assert task["title"].endswith(f"({card})")
    assert task["body"].startswith("Status: Merged.")
    assert "PR:" in task["body"] and "/pull/273" in task["body"]
    assert "Resolve the card's target slug" in task["body"]
    assert f"Card: {card}" in task["body"]
    assert "Card spec:" not in task["body"]


WRITE_VERBS = MOVES | {"create", "edit", "comment"}


def test_unarmed_first_pass_is_a_dry_run_then_arms(tmp_path):
    """factory-223: no armed marker (or a stale one) -> no kanban writes, report + marker only."""
    tdir, jdir, db, log, env = _setup(tmp_path)
    marker = jdir / "kanban-mirror.armed"
    marker.write_text("stale\n")
    (tdir / "factory-03-foo.md").write_text("# card\n")
    (tdir / "factory-03-foo.done").write_text("merged via PR #15\n")
    sync_log = jdir / "kanban-sync.log"
    sync_log.write_text("old\n")
    out = _run(env)
    assert out == ""  # silent: the planned changes go to the report only
    assert not [c for c in _calls(log) if len(c) > 3 and c[3] in WRITE_VERBS]
    assert not db.exists() or json.loads(db.read_text()) == {}
    assert sync_log.read_text() == "old\n"
    assert not (tmp_path / "home" / "factory-backups").exists()
    assert not (jdir / "kanban-sync-state.json").exists()
    assert (jdir / "kanban-mirror.report.md").exists()
    assert marker.read_text().strip() == hashlib.sha256(open(SYNC_SH, "rb").read()).hexdigest()
    _run(env)  # armed now: the second pass writes
    assert next(iter(json.loads(db.read_text()).values()))["status"] == "done"


def test_unarmed_pass_run_like_the_report_leaves_the_log_unchanged(tmp_path):
    """factory-223: factory-report.sh appends stdout+stderr to kanban-sync.log; unarmed adds nothing."""
    tdir, jdir, db, log, env = _setup(tmp_path, tasks={"t_9001": {"id": "t_9001", "title": "PLAN BACKLOG — do not complete", "status": "blocked"}})
    (jdir / "kanban-mirror.armed").unlink()
    (tdir / "factory-03-foo.md").write_text("# card\n")
    (tdir / "factory-03-foo.done").write_text("merged via PR #15\n")
    (tdir / "factory-04-bar.md").write_text("# card\n")
    sync_log = jdir / "kanban-sync.log"
    sync_log.write_text("old\n")
    with open(sync_log, "a") as fh:
        res = subprocess.run(["bash", SYNC_SH], env=env, stdout=fh, stderr=subprocess.STDOUT, timeout=120)
    assert res.returncode == 0
    assert sync_log.read_text() == "old\n"
    assert (jdir / "kanban-mirror.report.md").exists()


def test_plan_backlog_line_only_when_moved(tmp_path):
    tasks = {"t_9001": {"id": "t_9001", "title": "PLAN BACKLOG — do not complete", "status": "blocked"}}
    tdir, jdir, db, log, env = _setup(tmp_path, tasks=tasks)
    assert "PLAN BACKLOG" in _run(env)
    assert json.loads(db.read_text())["t_9001"]["status"] == "scheduled"
    assert "PLAN BACKLOG" not in _run(env)


def test_explicit_dry_run_makes_no_writes(tmp_path):
    tdir, jdir, db, log, env = _setup(tmp_path)
    (tdir / "factory-03-foo.md").write_text("# card\n")
    res = subprocess.run(["bash", SYNC_SH, "--dry-run"], env=env, capture_output=True, text=True, timeout=120)
    assert res.returncode == 0, res.stderr
    assert "dry-run:" in res.stdout and "create" in res.stdout
    assert not [c for c in _calls(log) if len(c) > 3 and c[3] in WRITE_VERBS]
    assert not db.exists() or json.loads(db.read_text()) == {}
    assert not (jdir / "kanban-sync-state.json").exists()


def test_unchanged_cards_are_not_reprinted(tmp_path):
    """factory-223: a second pass with nothing new prints (logs) nothing for merged cards."""
    tdir, jdir, db, log, env = _setup(tmp_path)
    (tdir / "factory-03-foo.md").write_text("# card\n")
    (tdir / "factory-03-foo.done").write_text("merged via PR #15\n")
    assert "factory-03-foo" in _run(env)
    assert "factory-03-foo" not in _run(env)

