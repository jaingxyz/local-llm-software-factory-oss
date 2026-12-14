"""Tests for factory-75: hardened backup() in factory-kanban-sync.sh.

Covers:
  - backup() retries sqlite3.OperationalError with backoff and succeeds on retry
  - backup() logs the full exception (type + str + traceback) to kanban-sync.log
  - backup() skips writes when it ultimately fails (no backup -> no writes)
  - 0-byte/partial dest files are unlinked on failure
  - fallback from mode=ro to a normal connection works (in the same attempt)
  - a missing tasks table in the copy is not retried

Faults are injected with a sitecustomize.py on PYTHONPATH that wraps sqlite3.connect (and
time.sleep) only inside the sync script's own interpreter (sys.argv[0] == "-").
"""
import glob
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SYNC_SH = os.path.join(REPO_ROOT, "ops", "hermes", "factory-kanban-sync.sh")

# Minimal fake hermes that creates a real SQLite DB (so backup() can actually
# exercise the sqlite3.backup() path).
FAKE_HERMES = r'''#!{py}
import json, os, sqlite3, sys
a = sys.argv[1:]
log = os.environ.get("FAKE_LOG", "")
if log:
    open(log, "a").write(json.dumps(a) + "\n")
if a[:3] == ["kanban", "boards", "list"]:
    print("software-factory"); sys.exit(0)
a = a[3:] if a[:2] == ["kanban", "--board"] else a[1:]
db = os.environ.get("FAKE_DB", os.environ.get("FACTORY_KANBAN_DB"))
con = sqlite3.connect(db)
con.row_factory = sqlite3.Row
# Ensure schema exists
try:
    con.execute("SELECT 1 FROM tasks LIMIT 0")
except sqlite3.OperationalError:
    con.executescript("""
        CREATE TABLE IF NOT EXISTS tasks (id TEXT PRIMARY KEY, title TEXT, body TEXT,
            assignee TEXT, status TEXT, result TEXT, completed_at INTEGER,
            claim_lock TEXT, claim_expires INTEGER, worker_pid INTEGER,
            block_kind TEXT, block_recurrences INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS task_events (id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id TEXT, run_id INTEGER, kind TEXT, payload TEXT, created_at INTEGER);
    """)
    con.commit()
cmd = a[0]
if cmd == "list":
    print(json.dumps([dict(r) for r in con.execute("SELECT id,title,status FROM tasks")]))
elif cmd == "show":
    tid = a[1]
    r = con.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
    print(json.dumps({{"task": dict(r) if r else {{}}}}))
elif cmd == "create":
    rows = con.execute("SELECT count(*) FROM tasks").fetchone()[0]
    tid = "t_%04x" % (rows + 1)
    con.execute(
        "INSERT INTO tasks (id,title,assignee,status,block_recurrences) VALUES (?,?,?,?,0)",
        (tid, a[1], a[a.index("--assignee") + 1], a[a.index("--initial-status") + 1]))
    con.commit()
    print(json.dumps({{"id": tid}}))
elif cmd in ("complete", "promote", "unblock", "block", "reopen-review",
             "schedule", "request-review"):
    tid = a[1]
    t = con.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
    if t:
        con.execute("UPDATE tasks SET status=? WHERE id=?", (a[0], tid))
        con.commit()
'''

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (id TEXT PRIMARY KEY, title TEXT, body TEXT,
  assignee TEXT, status TEXT, result TEXT, completed_at INTEGER,
  claim_lock TEXT, claim_expires INTEGER, worker_pid INTEGER,
  block_kind TEXT, block_recurrences INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS task_events (id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id TEXT, run_id INTEGER, kind TEXT, payload TEXT, created_at INTEGER);
"""


def _setup(tmp_path, tasks=None):
    """Set up a test environment with a real kanban.db."""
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
    # Create the fake hermes script
    fake = home / ".local" / "bin" / "hermes"
    fake.write_text(FAKE_HERMES.format(py=sys.executable))
    fake.chmod(0o755)
    # Create the kanban DB
    db_dir = home / ".hermes" / "kanban" / "boards" / "software-factory"
    db_dir.mkdir(parents=True)
    db = db_dir / "kanban.db"
    con = sqlite3.connect(db)
    con.executescript(SCHEMA)
    if tasks:
        for t in tasks:
            con.execute(
                "INSERT INTO tasks (id,title,assignee,status,block_recurrences) VALUES (?,?,?,?,?)",
                (t["id"], t["title"], t.get("assignee", "factory-mirror"),
                 t["status"], t.get("rec", 0)))
    con.commit()
    con.close()
    # Set up env
    env = dict(os.environ, HOME=str(home),
               FACTORY_KANBAN_DB=str(db))
    env.pop("FACTORY_FLAGS", None)
    # factory-223: arm the first-write lock so these runs write (the marker holds the script hash)
    (jdir / "kanban-mirror.armed").write_text(hashlib.sha256(open(SYNC_SH, "rb").read()).hexdigest())
    return home, tdir, jdir, db, env


def _run(env):
    """Run the sync script and return stdout."""
    res = subprocess.run(["bash", SYNC_SH], env=env, capture_output=True,
                         text=True, timeout=120)
    return res


def _backups(home):
    bk = home / "factory-backups" / "kanban-sync"
    return sorted(bk.glob("kanban.db.*.bak")) if bk.exists() else []


def _log_lines(home):
    lf = home / ".hermes" / "handoffs" / "jobs" / "kanban-sync.log"
    return lf.read_text().splitlines() if lf.exists() else []


def test_backup_succeeds_and_captures_pre_write_state(tmp_path):
    """backup() succeeds and captures the DB state before writes (pre-write snapshot)."""
    home, tdir, jdir, db, env = _setup(tmp_path)
    card = "factory-99-retry-test"
    (tdir / f"{card}.md").write_text("# card\n")
    # Pre-populate the DB with a task so backup captures it
    con = sqlite3.connect(db)
    con.execute(
        "INSERT INTO tasks (id,title,assignee,status,block_recurrences) VALUES (?,?,?,?,?)",
        ("t_0001", "factory-99-retry-test", "factory-mirror", "blocked", 0))
    con.commit()
    con.close()
    res = _run(env)
    assert res.returncode == 0
    bks = _backups(home)
    assert len(bks) >= 1
    # Verify backup is a valid SQLite DB with the pre-write task
    con = sqlite3.connect(bks[-1])
    count = con.execute("SELECT count(*) FROM tasks").fetchone()[0]
    con.close()
    assert count >= 1  # backup captures pre-write state


def test_backup_logs_exception_on_failure(tmp_path):
    """When backup() fails, it logs the full exception (type + str + traceback) to kanban-sync.log.

    We trigger failure by making the backup directory unwritable, which causes
    sqlite3.connect(dst) to fail with OperationalError.
    """
    home, tdir, jdir, db, env = _setup(tmp_path)
    card = "factory-98-log-test"
    (tdir / f"{card}.md").write_text("# card\n")
    # Pre-populate the DB
    con = sqlite3.connect(db)
    con.execute(
        "INSERT INTO tasks (id,title,assignee,status,block_recurrences) VALUES (?,?,?,?,?)",
        ("t_0001", "factory-98-log-test", "factory-mirror", "blocked", 0))
    con.commit()
    con.close()
    # Make the backup directory unwritable to trigger OperationalError
    bk = home / "factory-backups" / "kanban-sync"
    bk.mkdir(parents=True)
    os.chmod(bk, 0o000)
    env = _inject(tmp_path, env)  # no faults; just skips the real 7.5s of backoff sleeps
    try:
        res = _run(env)
        # The script should exit 0 (no writes) due to backup failure
        assert res.returncode == 0
        # Check that kanban-sync.log has error entries
        log_lines = _log_lines(home)
        assert len(log_lines) > 0, "Expected log entries for backup failure"
        log_text = "\n".join(log_lines)
        # type AND the real str(e) from sqlite (not just the type name) AND a traceback
        assert "OperationalError: unable to open database file" in log_text, log_text
        assert 'File "' in log_text, log_text
        assert "failed after 5 attempts; not writing" in log_text, log_text
        assert "attempt 1/5 (mode=ro) failed" in log_text, log_text
        assert "attempt 5/5 (normal connection) failed" in log_text, log_text
    finally:
        os.chmod(bk, 0o755)  # restore for other tests


def test_no_writes_when_backup_fails(tmp_path):
    """When backup() ultimately fails, no writes are made (no-backup-no-writes rule)."""
    home, tdir, jdir, db, env = _setup(tmp_path)
    card = "factory-97-no-write"
    (tdir / f"{card}.md").write_text("# card\n")
    # Pre-populate the DB with one task
    con = sqlite3.connect(db)
    con.execute(
        "INSERT INTO tasks (id,title,assignee,status,block_recurrences) VALUES (?,?,?,?,?)",
        ("t_0001", "existing", "factory-mirror", "blocked", 0))
    con.commit()
    con.close()
    # Make the backup directory unwritable to trigger failure
    bk = home / "factory-backups" / "kanban-sync"
    bk.mkdir(parents=True)
    os.chmod(bk, 0o000)
    env = _inject(tmp_path, env)  # no faults; just skips the real 7.5s of backoff sleeps
    try:
        res = _run(env)
        assert res.returncode == 0
        # The DB should be unchanged (no new tasks, no updates)
        con = sqlite3.connect(db)
        count = con.execute("SELECT count(*) FROM tasks").fetchone()[0]
        con.close()
        # No new tasks should have been created (backup failed, so no writes)
        assert count == 1, f"Expected no writes, but DB has {count} tasks"
    finally:
        os.chmod(bk, 0o755)


def test_steady_state_no_new_backups(tmp_path):
    """Second run with an unchanged card makes no writes, so it takes no new backup."""
    home, tdir, jdir, db, env = _setup(tmp_path)
    card = "factory-93-steady"
    (tdir / f"{card}.md").write_text("# card\n")
    # Pre-populate the DB with the task
    con = sqlite3.connect(db)
    con.execute(
        "INSERT INTO tasks (id,title,assignee,status,block_recurrences) VALUES (?,?,?,?,?)",
        ("t_0001", "factory-93-steady", "factory-mirror", "blocked", 0))
    con.commit()
    con.close()
    # First run: moves the task to its column, takes one backup
    res = _run(env)
    assert res.returncode == 0
    bks1 = _backups(home)
    n1 = len(bks1)
    assert n1 == 1
    # Second run: steady state, no writes, no new backup
    res2 = _run(env)
    assert res2.returncode == 0
    bks2 = _backups(home)
    assert len(bks2) == n1, f"Expected no new backups, got {len(bks2)} vs {n1}"


def test_backup_with_existing_task_in_db(tmp_path):
    """Integration test: backup captures pre-write state when DB already has tasks."""
    home, tdir, jdir, db, env = _setup(tmp_path)
    card = "factory-92-existing"
    (tdir / f"{card}.md").write_text("# card\n")
    # Pre-populate the DB with a task
    con = sqlite3.connect(db)
    con.execute(
        "INSERT INTO tasks (id,title,assignee,status,block_recurrences) VALUES (?,?,?,?,?)",
        ("t_0001", "factory-92-existing", "factory-mirror", "blocked", 0))
    con.commit()
    con.close()
    res = _run(env)
    assert res.returncode == 0
    bks = _backups(home)
    assert len(bks) >= 1
    # The backup should contain the pre-write task
    con = sqlite3.connect(bks[-1])
    count = con.execute("SELECT count(*) FROM tasks").fetchone()[0]
    con.close()
    assert count >= 1
    # The live DB should have the new task (created by sync)
    con = sqlite3.connect(db)
    count2 = con.execute("SELECT count(*) FROM tasks").fetchone()[0]
    con.close()
    assert count2 >= count  # live DB has at least as many as backup (new task added)


# ── fault injection ────────────────────────────────────────────────────────
SITECUSTOMIZE = r'''
import os, sqlite3, sys, time
_real_connect = sqlite3.connect
_real_sleep = time.sleep
_ctr = os.environ["F75_COUNTER"]
def _bump(key):
    path = f"{_ctr}.{key}"
    n = int(open(path).read()) if os.path.exists(path) else 0
    open(path, "w").write(str(n + 1))
    return n
def _connect(database, *a, **kw):
    if sys.argv[:1] == ["-"]:  # only the sync script's heredoc interpreter
        db = str(database)
        src = os.environ.get("FACTORY_KANBAN_DB", "\0")
        is_ro_src = db == f"file:{src}?mode=ro"
        is_rw_src = db == src
        if is_ro_src or is_rw_src:
            n = _bump("src")
            if is_ro_src and _bump("ro") < int(os.environ.get("F75_FAIL_RO", "0")):
                raise sqlite3.OperationalError("unable to open database file (injected ro)")
            if n < int(os.environ.get("F75_FAIL_SRC", "0")):
                raise sqlite3.OperationalError("database is locked (injected)")
        if db.endswith(".bak?mode=ro") and os.environ.get("F75_NO_TABLE"):
            _bump("verify")
            return _real_connect(":memory:")
    return _real_connect(database, *a, **kw)
def _sleep(s):
    # Record only the script's own backoff sleeps (heredoc code is "<stdin>"); stdlib
    # sleeps such as subprocess's wait-with-timeout poll (0.001s, ...) run for real.
    if sys.argv[:1] == ["-"] and sys._getframe(1).f_code.co_filename == "<stdin>":
        open(f"{_ctr}.sleeps", "a").write(f"{s}\n")
        return
    _real_sleep(s)
sqlite3.connect = _connect
time.sleep = _sleep
'''


def _inject(tmp_path, env, **faults):
    sc = tmp_path / "sitecustomize"
    sc.mkdir()
    (sc / "sitecustomize.py").write_text(SITECUSTOMIZE)
    env = dict(env, PYTHONPATH=str(sc), F75_COUNTER=str(tmp_path / "ctr"))
    env.update({k: str(v) for k, v in faults.items()})
    return env


def _ctr(tmp_path, key):
    p = tmp_path / f"ctr.{key}"
    return int(p.read_text()) if p.exists() else 0


def _sleeps(tmp_path):
    p = tmp_path / "ctr.sleeps"
    return [float(x) for x in p.read_text().split()] if p.exists() else []


def _seed_blocked_task(db, card):
    con = sqlite3.connect(db)
    con.execute("INSERT INTO tasks (id,title,assignee,status,block_recurrences) VALUES (?,?,?,?,?)",
                ("t_0001", card, "factory-mirror", "blocked", 0))
    con.commit()
    con.close()


def _status(db):
    con = sqlite3.connect(db)
    st = con.execute("SELECT status FROM tasks WHERE id='t_0001'").fetchone()[0]
    con.close()
    return st


def test_first_backup_fails_then_succeeds_on_retry_and_writes(tmp_path):
    """Attempt 1 fails (ro open AND normal fallback), attempt 2 succeeds; the run then writes."""
    home, tdir, jdir, db, env = _setup(tmp_path)
    card = "factory-91-retry"
    (tdir / f"{card}.md").write_text("# card\n")  # no rounds -> queued -> ready
    _seed_blocked_task(db, card)
    env = _inject(tmp_path, env, F75_FAIL_SRC=2)
    res = _run(env)
    assert res.returncode == 0, res.stderr
    log_text = "\n".join(_log_lines(home))
    assert "attempt 1/5 (mode=ro) failed: OperationalError: database is locked (injected)" in log_text
    assert "attempt 1/5 (normal connection) failed: OperationalError: database is locked (injected)" in log_text
    assert "Traceback" in log_text and 'File "' in log_text
    assert "attempt 2/5 (mode=ro) failed" not in log_text
    assert "backup ok on attempt 2/5 (mode=ro)" in log_text
    assert "not writing" not in log_text
    assert _sleeps(tmp_path) == [0.5]  # backed off exactly once
    bks = _backups(home)
    assert len(bks) == 1 and bks[0].stat().st_size > 0
    con = sqlite3.connect(bks[0])
    assert con.execute("SELECT status FROM tasks WHERE id='t_0001'").fetchone()[0] == "blocked"
    con.close()
    assert _status(db) != "blocked"  # the write went through after the retried backup


def test_ro_open_fails_falls_back_to_normal_connection(tmp_path):
    """mode=ro raises; the same attempt falls back to sqlite3.connect(DB, timeout=30) and succeeds."""
    home, tdir, jdir, db, env = _setup(tmp_path)
    card = "factory-95-fallback"
    (tdir / f"{card}.md").write_text("# card\n")
    _seed_blocked_task(db, card)
    env = _inject(tmp_path, env, F75_FAIL_RO=100)
    res = _run(env)
    assert res.returncode == 0, res.stderr
    log_text = "\n".join(_log_lines(home))
    assert "attempt 1/5 (mode=ro) failed: OperationalError: unable to open database file (injected ro)" in log_text
    assert "backup ok on attempt 1/5 (normal connection)" in log_text
    assert _sleeps(tmp_path) == []  # fallback is immediate, no backoff
    bks = _backups(home)
    assert len(bks) == 1
    con = sqlite3.connect(bks[0])
    assert con.execute("SELECT count(*) FROM tasks").fetchone()[0] == 1
    con.close()
    assert _status(db) != "blocked"


def test_backup_exhausted_logs_message_traceback_and_skips_writes(tmp_path):
    """Every attempt fails: 5 attempts x (ro + normal), backoff 0.5/1/2/4, str(e) + traceback logged, no writes."""
    home, tdir, jdir, db, env = _setup(tmp_path)
    card = "factory-94-exhausted"
    (tdir / f"{card}.md").write_text("# card\n")
    _seed_blocked_task(db, card)
    env = _inject(tmp_path, env, F75_FAIL_SRC=1000)
    res = _run(env)
    assert res.returncode == 0, res.stderr
    log_text = "\n".join(_log_lines(home))
    assert log_text.count("failed: OperationalError: database is locked (injected)") == 10, log_text
    assert log_text.count("Traceback (most recent call last)") == 10, log_text
    assert "kanban db backup failed after 5 attempts; not writing" in log_text
    assert _ctr(tmp_path, "src") == 10
    assert _sleeps(tmp_path) == [0.5, 1.0, 2.0, 4.0]
    assert _backups(home) == []
    assert not list((home / "factory-backups" / "kanban-sync").iterdir())  # no 0-byte/partial left
    assert _status(db) == "blocked"  # no writes
    assert not (jdir / "kanban-sync-state.json").exists()


def test_partial_dest_unlinked_when_verify_fails(tmp_path):
    """The copy is written (non-empty), then verification fails: the partial dest is removed, not retried."""
    home, tdir, jdir, db, env = _setup(tmp_path)
    card = "factory-96-partial"
    (tdir / f"{card}.md").write_text("# card\n")
    _seed_blocked_task(db, card)
    env = _inject(tmp_path, env, F75_NO_TABLE=1)
    res = _run(env)
    assert res.returncode == 0, res.stderr
    log_text = "\n".join(_log_lines(home))
    assert "no such table: tasks" in log_text and "not retrying; not writing" in log_text, log_text
    assert _ctr(tmp_path, "verify") == 1  # schema problem: one attempt, no backoff
    assert _sleeps(tmp_path) == []
    assert not list((home / "factory-backups" / "kanban-sync").iterdir())
    assert _status(db) == "blocked"
