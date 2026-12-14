"""Card 28: factory-kanban-sync.sh stops block/unblock churn into triage, moves merged triage cards to done,
and backs up the board DB before any write. Fake `hermes kanban` is SQLite-backed and mirrors the real
hermes_cli/kanban_db.py rules (same-kind re-block after unblock at BLOCK_RECURRENCE_LIMIT=2 -> triage)."""
import hashlib
import json
import os
import sqlite3
import subprocess
import sys

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SYNC_SH = os.path.join(REPO_ROOT, "ops", "hermes", "factory-kanban-sync.sh")

FAKE_HERMES = r'''#!{py}
import json, os, sqlite3, sys, time
a = sys.argv[1:]
open(os.environ["FAKE_LOG"], "a").write(json.dumps(a) + "\n")
if a[:3] == ["kanban", "boards", "list"]: print("software-factory"); sys.exit(0)
a = a[3:] if a[:2] == ["kanban", "--board"] else a[1:]
con = sqlite3.connect(os.environ["FAKE_DB"]); con.row_factory = sqlite3.Row
cmd = a[0]
ALLOWED = {{"complete": ("running", "ready", "blocked", "review"), "promote": ("todo", "blocked"),
           "unblock": ("blocked", "scheduled"), "block": ("running", "ready"), "reopen-review": ("review",),
           "schedule": ("todo", "ready", "running", "blocked"), "request-review": ("running", "ready")}}
DEST = {{"complete": "done", "promote": "ready", "unblock": "ready", "reopen-review": "ready",
        "schedule": "scheduled", "request-review": "review"}}
def row(tid): return con.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
with con:
    if cmd == "list": print(json.dumps([dict(r) for r in con.execute("SELECT id,title,status FROM tasks")]))
    elif cmd == "show": print(json.dumps({{"task": dict(row(a[1]))}}))
    elif cmd == "create":
        tid = "t_%04x" % (con.execute("SELECT count(*) FROM tasks").fetchone()[0] + 1)
        con.execute("INSERT INTO tasks (id,title,assignee,status,block_recurrences) VALUES (?,?,?,?,0)",
                    (tid, a[1], a[a.index("--assignee") + 1], a[a.index("--initial-status") + 1]))
        print(json.dumps({{"id": tid}}))
    elif cmd in ALLOWED:
        t = row(a[1])
        if t["status"] not in ALLOWED[cmd]: sys.exit(1)
        if cmd == "block":
            rec = (t["block_recurrences"] or 0) + 1
            con.execute("UPDATE tasks SET status=?, block_recurrences=? WHERE id=?",
                        ("triage" if rec >= 2 else "blocked", rec, a[1]))
        else:
            con.execute("UPDATE tasks SET status=? WHERE id=?", (DEST[cmd], a[1]))
'''

SCHEMA = """
CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT, body TEXT, assignee TEXT, status TEXT, result TEXT,
  completed_at INTEGER, claim_lock TEXT, claim_expires INTEGER, worker_pid INTEGER, block_kind TEXT,
  block_recurrences INTEGER DEFAULT 0);
CREATE TABLE task_events (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, run_id INTEGER, kind TEXT,
  payload TEXT, created_at INTEGER);
"""


def _setup(tmp_path, tasks=()):
    home = tmp_path / "home"
    (home / ".local" / "bin").mkdir(parents=True)
    tdir = home / ".hermes" / "handoffs" / "tasks"
    jdir = home / ".hermes" / "handoffs" / "jobs"
    tdir.mkdir(parents=True)
    jdir.mkdir(parents=True)
    repo = home / "code" / "local-llm-software-factory"
    repo.mkdir(parents=True)
    subprocess.run(["git", "-C", str(repo), "init", "-q", "-b", "main"], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t",
                    "commit", "-q", "--allow-empty", "-m", "init"], check=True)
    fake = home / ".local" / "bin" / "hermes"
    fake.write_text(FAKE_HERMES.format(py=sys.executable))
    fake.chmod(0o755)
    db = home / ".hermes" / "kanban" / "boards" / "software-factory" / "kanban.db"  # default path the sync uses
    db.parent.mkdir(parents=True)
    con = sqlite3.connect(db)
    con.executescript(SCHEMA)
    for t in tasks:
        con.execute("INSERT INTO tasks (id,title,assignee,status,block_recurrences) VALUES (?,?,?,?,?)",
                    (t["id"], t["title"], t.get("assignee", "factory-mirror"), t["status"], t.get("rec", 0)))
    con.commit()
    con.close()
    log = tmp_path / "calls.log"
    env = dict(os.environ, HOME=str(home), FAKE_DB=str(db), FAKE_LOG=str(log))
    env.pop("FACTORY_KANBAN_DB", None)
    # factory-223: arm the first-write lock so these runs write (the marker holds the script hash)
    (jdir / "kanban-mirror.armed").write_text(hashlib.sha256(open(SYNC_SH, "rb").read()).hexdigest())
    return home, tdir, jdir, db, log, env


def _run(env):
    res = subprocess.run(["bash", SYNC_SH], env=env, capture_output=True, text=True, timeout=120)
    assert res.returncode == 0, res.stderr
    return res.stdout


def _task(db, tid="t_0001"):
    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    r = dict(con.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone())
    con.close()
    return r


def _backups(home):
    return sorted((home / "factory-backups" / "kanban-sync").glob("kanban.db.*.bak"))


def test_stuck_retry_stuck_cycle_stays_blocked_not_triage(tmp_path):
    home, tdir, jdir, db, log, env = _setup(tmp_path)
    card = "factory-40-flaky"
    (tdir / f"{card}.md").write_text("# card\n")
    st = jdir / f"{card}.r1.status"
    for status in ("aborted stalled", "running", "aborted watchdog-timeout", "running", "aborted stalled"):
        st.write_text(status + "\n")
        out = _run(env)
        assert "cannot leave triage" not in out
    t = _task(db)
    assert t["status"] == "blocked"
    assert t["block_recurrences"] == 1


def test_merged_card_in_triage_moves_to_done(tmp_path):
    home, tdir, jdir, db, log, env = _setup(
        tmp_path, tasks=[{"id": "t_0001", "title": "factory-19-x", "status": "triage", "rec": 2}])
    (tdir / "factory-19-x.md").write_text("# card\n")
    (tdir / "factory-19-x.done").write_text("merged PR #21\n")
    out = _run(env)
    t = _task(db)
    assert t["status"] == "done" and t["block_recurrences"] == 0 and t["completed_at"]
    assert "merged PR #21" in t["result"]
    assert "cannot leave triage" not in out and "move incomplete" not in out
    con = sqlite3.connect(db)
    ev = con.execute("SELECT kind, payload FROM task_events WHERE task_id='t_0001'").fetchall()
    con.close()
    assert ev and ev[0][0] == "completed" and json.loads(ev[0][1])["from"] == "triage"
    calls = [json.loads(l) for l in log.read_text().splitlines()]
    assert not any("specify" in c or "decompose" in c for c in calls)
    # backup taken before the write still holds the pre-write triage state
    bks = _backups(home)
    assert len(bks) == 1
    con = sqlite3.connect(bks[0])
    assert con.execute("SELECT status FROM tasks WHERE id='t_0001'").fetchone()[0] == "triage"
    con.close()
    # second run: nothing to write, no new backup, stays done
    _run(env)
    assert _task(db)["status"] == "done"
    assert len(_backups(home)) == 1


def test_unmerged_triage_card_left_alone(tmp_path):
    home, tdir, jdir, db, log, env = _setup(
        tmp_path, tasks=[{"id": "t_0001", "title": "factory-41-y", "status": "triage"}])
    (tdir / "factory-41-y.md").write_text("# card\n")
    out = _run(env)
    assert out.count("cannot leave triage: factory-41-y") == 1
    assert _task(db)["status"] == "triage"


def test_non_mirror_triage_task_never_touched(tmp_path):
    home, tdir, jdir, db, log, env = _setup(
        tmp_path, tasks=[{"id": "t_0001", "title": "factory-42-z", "status": "triage", "assignee": "someone"}])
    (tdir / "factory-42-z.md").write_text("# card\n")
    (tdir / "factory-42-z.done").write_text("merged\n")
    _run(env)
    assert _task(db)["status"] == "triage"


def test_no_backup_when_nothing_written(tmp_path):
    home, tdir, jdir, db, log, env = _setup(tmp_path)
    (tdir / "factory-43-q.md").write_text("# card\n")
    _run(env)  # creates + moves the task: one backup
    n = len(_backups(home))
    assert n == 1
    _run(env)  # steady state: no writes
    assert len(_backups(home)) == n
