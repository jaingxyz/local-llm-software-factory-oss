"""factory.kanban.mirror_boards: every project board mirrors factory card state (temp DBs only)."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from pathlib import Path

import pytest

from factory.kanban import mirror_boards as MB

SCHEMA = """
CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT NOT NULL, body TEXT, assignee TEXT, status TEXT NOT NULL,
  priority INTEGER DEFAULT 0, created_by TEXT, created_at INTEGER, completed_at INTEGER, idempotency_key TEXT,
  claim_lock TEXT, claim_expires INTEGER, worker_pid INTEGER);
CREATE TABLE task_events (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, run_id INTEGER, kind TEXT,
  payload TEXT, created_at INTEGER);
CREATE TABLE task_comments (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, author TEXT,
  body TEXT NOT NULL, created_at INTEGER);
"""
REAL_HOME = os.path.realpath(os.path.expanduser("~"))


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Every mirror path points into tmp_path; the guard fails on any real path under HOME."""
    home = tmp_path / "home"
    values = {
        "HOME": str(home),
        "FACTORY_KANBAN_MIRROR_TASKS": str(tmp_path / "tasks"),
        "FACTORY_KANBAN_MIRROR_JOBS": str(tmp_path / "jobs"),
        "FACTORY_KANBAN_MIRROR_QUEUE": str(tmp_path / "queue.json"),
        "FACTORY_KANBAN_BOARDS_ROOT": str(tmp_path / "boards"),
        "FACTORY_KANBAN_MIRROR_BACKUPS": str(tmp_path / "backups"),
        "FACTORY_KANBAN_MIRROR_ARMED": str(tmp_path / "jobs" / "kanban-mirror.armed"),
        "FACTORY_KANBAN_MIRROR_REPORT": str(tmp_path / "jobs" / "kanban-mirror.report.md"),
        "FACTORY_KANBAN_SYNC_LOG": str(tmp_path / "jobs" / "kanban-sync.log"),
    }
    for k, v in values.items():
        monkeypatch.setenv(k, v)
    for d in ("tasks", "jobs", "boards"):
        (tmp_path / d).mkdir()
    paths = MB.resolve_paths()
    for name, p in paths.all().items():
        real = os.path.realpath(p)
        assert real.startswith(os.path.realpath(tmp_path)), f"{name} resolves outside the test dir: {p}"
        assert not (real.startswith(REAL_HOME + os.sep) and not real.startswith(os.path.realpath(tmp_path))), name
    script = tmp_path / "factory-kanban-sync.sh"
    script.write_text("#!/bin/bash\necho installed\n")
    return paths, script


def _board(paths, slug, tasks=()):
    d = Path(paths.boards_root) / slug
    d.mkdir(parents=True)
    con = sqlite3.connect(d / "kanban.db")
    con.executescript(SCHEMA)
    for i, t in enumerate(tasks):
        con.execute("INSERT INTO tasks (id,title,body,status,idempotency_key,created_at) VALUES (?,?,?,?,?,?)",
                    (t["id"], t["title"], t.get("body", ""), t["status"], t.get("key"), i))
    con.commit()
    con.close()
    return d / "kanban.db"


def _card(paths, card, heading="", repo="jaingxyz/plumerize", extra=""):
    text = f"# {card} — {heading}\n" if heading else "# card\n"
    if repo:
        text += f"Repo: {repo}\n"
    Path(paths.tasks_dir, f"{card}.md").write_text(text + extra)


def _merged(paths, card, pr="https://github.com/jaingxyz/plumerize/pull/7"):
    Path(paths.jobs_dir, f"{card}.merged").write_text(f"PR={pr}\nwhen=2026-12-10 10:00:00 PST\n")


def _queue(paths, cards):
    Path(paths.queue_path).write_text(json.dumps({"cards": [{"card": c} for c in cards]}))


def _rows(db):
    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute("SELECT * FROM tasks ORDER BY rowid")]
    finally:
        con.close()


def _comments(db):
    con = sqlite3.connect(db)
    try:
        return con.execute("SELECT task_id, body FROM task_comments ORDER BY id").fetchall()
    finally:
        con.close()


def _arm(paths, script):
    MB.arm(paths.armed_marker, str(script))


def _digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest() if Path(path).exists() else None


def _tree(path):
    p = Path(path)
    return sorted((str(f.relative_to(p)), _digest(f)) for f in p.rglob("*") if f.is_file()) if p.exists() else []


# ---------------------------------------------------------------------------------------------
# card -> board mapping
# ---------------------------------------------------------------------------------------------
def test_card_to_board_by_repo_line_merge_record_and_missing_board(env):
    paths, _ = env
    _board(paths, "plumerize")
    _card(paths, "factory-301-a", "Plumerize thing")
    _card(paths, "factory-302-b", "Factory thing", repo="")
    _card(paths, "factory-303-c", "Other repo", repo="jaingxyz/nowhere")
    _card(paths, "factory-304-d", "Merged only", repo="")
    _merged(paths, "factory-304-d")
    slugs = MB.discover_boards(paths.boards_root)
    tcfg = ({"plumerize": {"gh": "jaingxyz/plumerize"}}, "local-llm-software-factory")
    board = lambda c: MB.card_board(c, paths.tasks_dir, paths.jobs_dir, slugs, "software-factory", tcfg)
    assert board("factory-301-a") == ("plumerize", None)
    assert board("factory-302-b") == ("software-factory", None)
    assert board("factory-303-c") == (None, "jaingxyz/nowhere")
    assert board("factory-304-d") == ("plumerize", None)  # PR= repo in the merge record


def test_factory_board_cards_excludes_project_and_older_versions(env):
    paths, _ = env
    _board(paths, "plumerize")
    _card(paths, "factory-301-a", "Plumerize thing")
    _card(paths, "factory-302-b", "Factory thing", repo="")
    _card(paths, "factory-302-b-v2", "Factory thing again", repo="")
    assert MB.factory_board_cards(paths, "software-factory") == ["factory-302-b-v2"]


# ---------------------------------------------------------------------------------------------
# state precedence: merged > running > .hold/.failed > queued > no record
# ---------------------------------------------------------------------------------------------
def _state(paths, card, *, merged=False, running=False, hold=False, failed=False, queued=False):
    _card(paths, card, "x")
    if merged:
        _merged(paths, card)
    if running:
        Path(paths.jobs_dir, f"{card}.r1.status").write_text("done verdict=CHANGES REQUESTED\n")
        Path(paths.jobs_dir, f"{card}.r2.status").write_text("running engine=hermes\n")
    if hold:
        Path(paths.tasks_dir, f"{card}.hold").write_text("waiting for owner\n")
    if failed:
        Path(paths.tasks_dir, f"{card}.failed").write_text("old failure r1\n")
    return MB.card_state(card, paths.tasks_dir, paths.jobs_dir, [card] if queued else [])


@pytest.mark.parametrize("flags,key", [
    (dict(merged=True, running=True), "merged"),
    (dict(merged=True, hold=True), "merged"),
    (dict(merged=True, failed=True), "merged"),
    (dict(merged=True, queued=True), "merged"),
    (dict(running=True, hold=True), "running"),
    (dict(running=True, failed=True), "running"),   # a running round with an old .failed
    (dict(running=True, queued=True), "running"),
    (dict(hold=True, queued=True), "blocked"),      # held card still in queue.json
    (dict(failed=True, queued=True), "blocked"),
    (dict(queued=True), "queued"),
    (dict(), "none"),
])
def test_state_precedence(env, flags, key):
    paths, _ = env
    st = _state(paths, "factory-310-p", **flags)
    assert st.key == key
    assert MB.TARGET[key] == {"merged": "done", "running": "ready", "blocked": "blocked",
                              "queued": "ready", "none": "todo"}[key]


def test_merged_reason_has_pr_url_and_time(env):
    paths, _ = env
    st = _state(paths, "factory-311-m", merged=True)
    assert "https://github.com/jaingxyz/plumerize/pull/7" in st.reason and "2026-12-10" in st.reason
    assert "waiting for owner" in _state(paths, "factory-312-h", hold=True).reason


# ---------------------------------------------------------------------------------------------
# versions and supersede detection
# ---------------------------------------------------------------------------------------------
def test_newest_version_only_and_phrase_supersede(env):
    paths, _ = env
    _card(paths, "factory-221-intake", "Intake")
    _card(paths, "factory-223-mirror", "Mirror v1")
    _card(paths, "factory-223-mirror-v2", "Mirror v2")
    _card(paths, "factory-223-mirror-v3", "Mirror v3", extra="Supersedes factory-221-intake.\n")
    cards, skipped = MB.select_cards(MB.list_cards(paths.tasks_dir), paths.tasks_dir)
    assert cards == ["factory-223-mirror-v3"]
    assert skipped["factory-223-mirror"].startswith("superseded by factory-223-mirror-v3")
    assert skipped["factory-221-intake"].startswith("superseded by factory-223-mirror-v3")


def test_inbox_request_id_never_counts_as_supersede(env):
    paths, _ = env
    _card(paths, "factory-223-answer", "Answers")
    _card(paths, "factory-224-other", "Other",
          extra="Note: Resubmit of 20261213-2215-answer-locks-223, rejected by the old processor.\n")
    cards, skipped = MB.select_cards(MB.list_cards(paths.tasks_dir), paths.tasks_dir)
    assert skipped == {}
    assert cards == ["factory-223-answer", "factory-224-other"]


# ---------------------------------------------------------------------------------------------
# full pass on a temp board
# ---------------------------------------------------------------------------------------------
def _scenario(paths):
    _card(paths, "factory-401-typed-config", "Typed config loader")
    _merged(paths, "factory-401-typed-config")
    _card(paths, "factory-402-session-store", "Session store")
    _merged(paths, "factory-402-session-store", "https://github.com/jaingxyz/plumerize/pull/8")
    _card(paths, "factory-403-object-store", "Object store")
    Path(paths.jobs_dir, "factory-403-object-store.r1.status").write_text("running engine=hermes\n")
    _card(paths, "factory-404-mailpit", "Mailpit mail")
    Path(paths.tasks_dir, "factory-404-mailpit.hold").write_text("owner hold\n")
    _card(paths, "factory-405-zeta", "Zeta seed")
    _card(paths, "factory-406-alpha", "Alpha scripts")
    _card(paths, "factory-407-blog", "Blog series")           # no factory record
    _card(paths, "factory-408-old", "Old thing")
    _card(paths, "factory-408-old-v2", "Old thing v2")
    _card(paths, "factory-409-elsewhere", "Not here", repo="jaingxyz/nowhere")
    _queue(paths, ["factory-405-zeta", "factory-406-alpha"])   # queue order != id order
    return _board(paths, "plumerize", [
        # stored card id
        {"id": "t_a", "title": "typed config", "status": "blocked", "key": "factory-card:factory-401-typed-config"},
        # title match (hand-seeded)
        {"id": "t_b", "title": "Session store", "status": "todo"},
        # decomposition sub-task clearly covered by merged work -> archived
        {"id": "t_c", "title": "Typed config loader", "status": "todo"},
        # unrelated hand task -> left, reported
        {"id": "t_d", "title": "Investigate flaky dns", "status": "blocked"},
        # older version task -> left, reported
        {"id": "t_e", "title": "Old thing (factory-408-old)", "status": "blocked"},
    ])


def test_armed_pass_maps_creates_archives_and_backs_up(env):
    paths, script = env
    db = _scenario(paths)
    _arm(paths, script)
    n = MB.run(paths, script_path=str(script))
    assert n > 0
    rows = {r["id"]: r for r in _rows(db)}
    assert len(rows) == 5 + 6  # nothing deleted; six cards created
    assert rows["t_a"]["status"] == "done" and rows["t_a"]["title"] == "Typed config loader (factory-401-typed-config)"
    assert rows["t_b"]["status"] == "done"
    assert rows["t_c"]["status"] == "archived"
    assert rows["t_d"]["status"] == "blocked" and rows["t_d"]["title"] == "Investigate flaky dns"
    assert rows["t_e"]["status"] == "blocked" and rows["t_e"]["title"] == "Old thing (factory-408-old)"
    by_card = {r["idempotency_key"]: r for r in rows.values() if r.get("idempotency_key")}
    # a running round is ready + "Building, round N" (the mirror holds no claim)
    assert by_card["factory-card:factory-403-object-store"]["status"] == "ready"
    assert "Building, round 1" in by_card["factory-card:factory-403-object-store"]["body"]
    assert by_card["factory-card:factory-404-mailpit"]["status"] == "blocked"
    assert "owner hold" in by_card["factory-card:factory-404-mailpit"]["body"]
    assert by_card["factory-card:factory-405-zeta"]["status"] == "ready"
    assert by_card["factory-card:factory-406-alpha"]["status"] == "ready"
    assert by_card["factory-card:factory-407-blog"]["status"] == "todo"
    assert by_card["factory-card:factory-408-old-v2"]["status"] == "todo"
    assert "factory-card:factory-408-old" not in by_card
    assert "factory-card:factory-409-elsewhere" not in by_card
    # created in queue order: zeta before alpha
    created = [r["idempotency_key"] for r in _rows(db) if r["id"] not in {"t_a", "t_b", "t_c", "t_d", "t_e"}]
    assert created.index("factory-card:factory-405-zeta") < created.index("factory-card:factory-406-alpha")
    # existing tasks keep their order
    assert [r["id"] for r in _rows(db)][:5] == ["t_a", "t_b", "t_c", "t_d", "t_e"]
    comments = _comments(db)
    assert any(t == "t_a" and "pull/7" in b and "2026-12-10" in b for t, b in comments)
    assert any(t == "t_c" and "factory-401-typed-config" in b for t, b in comments)
    blog = by_card["factory-card:factory-407-blog"]["id"]
    assert any(t == blog and "no factory record" in b for t, b in comments)
    # one backup per DB per writing pass, named <board>.<timestamp>.db
    backups = os.listdir(paths.backups_dir)
    assert len(backups) == 1 and backups[0].startswith("plumerize.") and backups[0].endswith(".db")
    report = Path(paths.report).read_text()
    assert "## Board plumerize" in report and "archived: 1" in report
    assert "Investigate flaky dns" in report and "factory-408-old" in report
    assert "factory-409-elsewhere: repo jaingxyz/nowhere" in report
    assert "- unresolved: " in report
    assert not (Path(paths.boards_root) / "nowhere").exists()  # boards are never created


def test_second_run_is_a_noop(env):
    paths, script = env
    db = _scenario(paths)
    _arm(paths, script)
    MB.run(paths, script_path=str(script))
    rows, db_hash = _rows(db), _digest(db)
    log_size = os.path.getsize(paths.log)
    report_mtime = os.stat(paths.report).st_mtime_ns
    backups = _tree(paths.backups_dir)
    assert MB.run(paths, script_path=str(script)) == 0
    assert _rows(db) == rows and _digest(db) == db_hash
    assert os.path.getsize(paths.log) == log_size
    assert os.stat(paths.report).st_mtime_ns == report_mtime
    assert _tree(paths.backups_dir) == backups


def test_explicit_dry_run_writes_nothing(env, capsys):
    paths, script = env
    db = _scenario(paths)
    _arm(paths, script)
    before = (_digest(db), _digest(paths.armed_marker))
    MB.run(paths, script_path=str(script), dry_run=True)
    out = capsys.readouterr().out
    assert "dry-run: plumerize: create factory-405-zeta" in out
    assert "archive t_c" in out
    assert (_digest(db), _digest(paths.armed_marker)) == before
    assert not Path(paths.report).exists() and not Path(paths.log).exists()
    assert not Path(paths.backups_dir).exists()


def test_reconciler_requeue_between_passes_is_a_noop(env):
    """Hermes requeues unclaimed running tasks to ready each tick; the next pass must not fight it."""
    paths, script = env
    db = _scenario(paths)
    _arm(paths, script)
    MB.run(paths, script_path=str(script))
    con = sqlite3.connect(db)
    with con:  # what reconcile_orphaned_running does on every dispatcher tick
        con.execute("UPDATE tasks SET status='ready' WHERE status='running' AND "
                    "(claim_lock IS NULL OR claim_expires IS NULL)")
    con.close()
    rows, db_hash = _rows(db), _digest(db)
    log_size, backups = os.path.getsize(paths.log), _tree(paths.backups_dir)
    assert MB.run(paths, script_path=str(script)) == 0
    assert _rows(db) == rows and _digest(db) == db_hash
    assert os.path.getsize(paths.log) == log_size
    assert _tree(paths.backups_dir) == backups


def test_claimed_running_task_is_left_for_a_running_card(env):
    paths, script = env
    _card(paths, "factory-403-object-store", "Object store")
    Path(paths.jobs_dir, "factory-403-object-store.r1.status").write_text("running engine=hermes\n")
    db = _board(paths, "plumerize", [{"id": "t_r", "title": "Object store", "status": "running",
                                      "key": "factory-card:factory-403-object-store"}])
    _arm(paths, script)
    MB.run(paths, script_path=str(script))
    assert {r["id"]: r for r in _rows(db)}["t_r"]["status"] == "running"


def test_backups_are_pruned_per_board(env, monkeypatch):
    paths, _ = env
    db = _board(paths, "plumerize")
    os.makedirs(paths.backups_dir)
    for i in range(4):
        Path(paths.backups_dir, f"plumerize.20261201-00000{i}.db").write_text("old")
    Path(paths.backups_dir, "other.20261201-000000.db").write_text("other board")
    Path(paths.backups_dir, "keep.db").write_text("not ours")
    monkeypatch.setattr(MB, "BACKUP_KEEP", 2)
    MB.prune_backups(paths.backups_dir, "plumerize", keep=2)
    MB.backup_db(str(db), paths.backups_dir, "plumerize", "20261214-000000")
    left = sorted(os.listdir(paths.backups_dir))
    assert left == ["keep.db", "other.20261201-000000.db", "plumerize.20261201-000003.db",
                    "plumerize.20261214-000000.db"]


@pytest.mark.parametrize("marker", [None, "stale-hash\n"])
def test_unarmed_pass_writes_only_report_then_marker(env, marker):
    paths, script = env
    db = _scenario(paths)
    Path(paths.log).write_text("old log line\n")
    Path(paths.backups_dir).mkdir()
    Path(paths.backups_dir, "keep.db").write_text("x")
    if marker is not None:
        Path(paths.armed_marker).write_text(marker)
    log_before, backups_before, db_before = _digest(paths.log), _tree(paths.backups_dir), _digest(db)
    assert MB.run(paths, script_path=str(script)) == 0
    assert _digest(db) == db_before
    assert _digest(paths.log) == log_before
    assert _tree(paths.backups_dir) == backups_before
    assert "dry run (not armed yet)" in Path(paths.report).read_text()
    assert Path(paths.armed_marker).read_text().strip() == hashlib.sha256(script.read_bytes()).hexdigest()
    # the next pass writes
    assert MB.run(paths, script_path=str(script)) > 0
    assert _digest(db) != db_before


def test_changed_script_disarms(env):
    paths, script = env
    _arm(paths, script)
    assert MB.is_armed(paths.armed_marker, str(script))
    script.write_text("#!/bin/bash\necho new version\n")
    assert not MB.is_armed(paths.armed_marker, str(script))
    assert not MB.is_armed(paths.armed_marker, None)


def test_done_task_is_never_reopened(env):
    paths, script = env
    _card(paths, "factory-420-q", "Queued thing")
    _queue(paths, ["factory-420-q"])
    db = _board(paths, "plumerize", [{"id": "t_q", "title": "Queued thing (factory-420-q)", "status": "done",
                                      "key": "factory-card:factory-420-q"}])
    _arm(paths, script)
    MB.run(paths, script_path=str(script))
    assert _rows(db)[0]["status"] == "done"
    assert _rows(db)[0]["body"] == ""  # not rewritten to "Queued." either
    assert "done on the board but factory says queued; not reopened" in Path(paths.report).read_text()


def test_archived_task_is_not_recreated(env):
    paths, script = env
    _card(paths, "factory-421-gone", "Gone thing")
    db = _board(paths, "plumerize", [{"id": "t_g", "title": "Gone thing (factory-421-gone)", "status": "archived",
                                      "key": "factory-card:factory-421-gone"}])
    _arm(paths, script)
    MB.run(paths, script_path=str(script))
    assert [r["id"] for r in _rows(db)] == ["t_g"]
    assert "card factory-421-gone: its task is archived; not recreated" in Path(paths.report).read_text()


def test_uncertain_title_is_left_and_reported(env):
    paths, script = env
    _card(paths, "factory-430-store-a", "Object store adapter")
    _merged(paths, "factory-430-store-a")
    _card(paths, "factory-431-store-b", "Object store migration")
    _merged(paths, "factory-431-store-b")
    db = _board(paths, "plumerize", [{"id": "t_x", "title": "object store", "status": "todo"}])
    _arm(paths, script)
    MB.run(paths, script_path=str(script))
    assert next(r for r in _rows(db) if r["id"] == "t_x")["status"] == "todo"  # two candidates: not guessed
    assert "'object store' [todo]: no factory card maps to it" in Path(paths.report).read_text()


def test_lineage_default_and_factory_boards_are_not_touched(env):
    paths, script = env
    _card(paths, "factory-440-f", "Factory card", repo="")
    dbs = [_board(paths, s) for s in ("software-factory", "default", "lineage-x")]
    before = [_digest(d) for d in dbs]
    _arm(paths, script)
    MB.run(paths, script_path=str(script))
    assert [_digest(d) for d in dbs] == before


# ---------------------------------------------------------------------------------------------
# log rotation
# ---------------------------------------------------------------------------------------------
def test_log_rotation_keeps_numbered_copies(tmp_path):
    log = tmp_path / "kanban-sync.log"
    log.write_text("x" * 20)
    assert not MB.rotate_log(str(log), max_bytes=100, keep=3)
    for i, body in ((1, "one"), (2, "two"), (3, "three")):
        Path(f"{log}.{i}").write_text(body)
    log.write_text("y" * 200)
    assert MB.rotate_log(str(log), max_bytes=100, keep=3)
    assert not log.exists()
    assert Path(f"{log}.1").read_text() == "y" * 200
    assert Path(f"{log}.2").read_text() == "one"
    assert Path(f"{log}.3").read_text() == "two"  # only the oldest numbered copy dropped
    assert not Path(f"{log}.4").exists()
    assert not MB.rotate_log(str(tmp_path / "missing.log"), max_bytes=1)
