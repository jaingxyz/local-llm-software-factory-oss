"""factory-139-weekly-maintenance-b: rotation, dependency audit and status (factory/maintenance/housekeeping.py).

Everything lives under tmp_path: fake jobs/, tasks/ (CARDS_DIR), inbox/ (queue override), factory-backups/,
skills/ and repo/. The report runner, the pip-audit runner and the tool finder are always fakes; no network,
no factory-report.sh, no live ~/.hermes or ~/factory-backups.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from factory.maintenance import housekeeping as hk
from factory.maintenance import weekly

DAY = 86400
NOW = time.time()


def mk(path: Path, size: int = 10, age_days: float = 0.0, text: str = "") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text or "x" * size)
    t = NOW - age_days * DAY
    os.utime(path, (t, t))
    return path


def stamp(age_days: float) -> str:
    return time.strftime("%Y%m%d-%H%M%S", time.localtime(NOW - age_days * DAY))


def old_dir(path: Path, age_days: float, size: int = 10) -> Path:
    mk(path / "payload.txt", size=size, age_days=age_days)
    t = NOW - age_days * DAY
    os.utime(path, (t, t))
    return path


@pytest.fixture
def env(tmp_path, monkeypatch):
    hand = tmp_path / "handoffs"
    for d in ("jobs", "tasks", "inbox/state"):
        (hand / d).mkdir(parents=True)
    (hand / "inbox" / "state" / "queue.json").write_text(json.dumps({"cards": []}))
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "requirements.txt").write_text("pyyaml==6.0.3\n")
    skills = tmp_path / "skills"
    skills.mkdir()
    reports = []
    monkeypatch.setattr(hk, "_send", lambda ev, s, r: reports.append((ev, s)))
    monkeypatch.setattr(hk, "pip_audit_cmd", lambda: None)
    return {"jobs": hand / "jobs", "tasks": hand / "tasks", "inbox": hand / "inbox", "repo": repo,
            "backups": tmp_path / "factory-backups", "skills": skills, "reports": reports}


def house(env, apply=False, **kw):
    rep = weekly.Report(apply=apply)
    st = hk.run_housekeeping(rep, repo=str(env["repo"]), jobs_dir=str(env["jobs"]), tasks_dir=str(env["tasks"]),
                             inbox_dir=str(env["inbox"]), backups_dir=str(env["backups"]),
                             keep_ref_dirs=[str(env["skills"])], apply=apply, now=NOW, **kw)
    return rep, st


def names(d: Path) -> set:
    return {p.name for p in d.iterdir()} if d.exists() else set()


# ---------------------------------------------------------------- rotation: logs

def test_dry_run_moves_nothing(env):
    j = env["jobs"]
    mk(j / "factory-1-a.r1.log", age_days=40)
    mk(j / "factory-1-a.r2.log", age_days=30)
    before = names(j)
    rep, st = house(env, apply=False)
    assert names(j) - {"weekly-maintenance", hk.STATUS_FILE} == before
    assert not (j / hk.LOG_ARCHIVE).exists()
    assert any("would archive logs factory-1-a.r1.log" in ln for ln in rep.lines)
    assert st["mode"] == "dry-run" and st["rotation_plan"]  # plan list still written
    assert env["reports"][0][1].startswith("dry-run:")


def test_apply_logs_groups_keeplist_inflight_and_24h_floor(env):
    j = env["jobs"]
    mk(j / "factory-1-a.r1.log", size=100, age_days=40)       # old, not newest of group -> archive
    mk(j / "factory-1-a.r2.log", size=100, age_days=20)       # newest of group, old -> kept (bytes reported)
    mk(j / "factory-2-b.r1.log", size=7, age_days=3)          # newest of its group, young
    mk(j / "kanban-sync.log", size=5, age_days=0.1)           # other group: newest
    mk(j / "old-thing.log", age_days=60)                      # other group, older -> archive
    mk(j / "factory-smoke-hermes-114.r1.log", age_days=60)    # pinned keep-list
    mk(j / "factory-smoke-hermes-114.r2.log", age_days=59)
    mk(j / "factory-smoke-hermes-114b.detached.log", age_days=60)
    mk(j / "factory-9-cited.r1.log", age_days=60)
    mk(j / "factory-9-cited.r2.log", age_days=50)
    mk(env["skills"] / "lessons-learned.md", text="evidence: factory-9-cited.r1.log shows the bug\n")
    mk(j / "factory-5-run.r1.log", age_days=60)               # in-flight card
    mk(j / "factory-5-run.r2.log", age_days=50)
    mk(j / "factory-5-run.r2.status", text="running\n")
    mk(j / "factory-7-x.r1.log", age_days=0.5)                # <24h -> kept even in cap pass
    mk(j / "factory-7-x.r2.log", age_days=0.4)
    mk(j / "dep-audit.json", text="{}", age_days=60)
    rep, st = house(env, apply=True)
    archived = names(j / hk.LOG_ARCHIVE)
    assert archived == {"factory-1-a.r1.log", "old-thing.log"}
    for kept in ("factory-1-a.r2.log", "kanban-sync.log", "factory-smoke-hermes-114.r1.log",
                 "factory-smoke-hermes-114b.detached.log", "factory-9-cited.r1.log", "factory-5-run.r1.log",
                 "factory-7-x.r1.log", "dep-audit.json", "factory-5-run.r2.status"):
        assert (j / kept).exists(), kept
    logs = st["rotation"][0]
    assert logs["moved"] == 2 and logs["kept_newest_bytes"] >= 100
    assert any("kept" in ln and "newest of their group" in ln for ln in rep.lines)


def test_size_cap_archives_oldest_first_but_keeps_newest_and_recent(env):
    j = env["jobs"]
    mk(j / "factory-1-a.r1.log", size=1000, age_days=5)
    mk(j / "factory-1-a.r2.log", size=1000, age_days=4)
    mk(j / "factory-1-a.r3.log", size=1000, age_days=3)   # newest of group
    mk(j / "factory-1-a.r0.log", size=1000, age_days=0.2)  # actually newest; <24h
    rep, st = house(env, apply=True, log_cap=2500)
    archived = names(j / hk.LOG_ARCHIVE)
    assert archived == {"factory-1-a.r1.log", "factory-1-a.r2.log"}
    assert (j / "factory-1-a.r3.log").exists() and (j / "factory-1-a.r0.log").exists()
    assert st["rotation"][0]["total_after"] <= 2500


def test_size_cap_reports_when_cap_cannot_be_met(env):
    j = env["jobs"]
    mk(j / "factory-1-a.r1.log", size=1000, age_days=0.2)
    rep, st = house(env, apply=True, log_cap=10)
    assert st["rotation"][0]["over_cap"] is True and not (j / hk.LOG_ARCHIVE).exists()


def test_protection_unknown_moves_nothing(env):
    j = env["jobs"]
    mk(j / "factory-1-a.r1.log", age_days=40)
    mk(j / "factory-1-a.r2.log", age_days=30)
    (env["inbox"] / "state" / "queue.json").write_text("{not json")
    rep, st = house(env, apply=True)
    assert not (j / hk.LOG_ARCHIVE).exists()
    assert st["rotation"][0]["status"].startswith("skipped")


def test_symlinked_root_refused_and_symlinks_never_followed(env, tmp_path):
    real = tmp_path / "real-backups"
    old_dir(real / f"x-{stamp(90)}", 90)
    old_dir(real / f"x-{stamp(80)}", 80)
    env["backups"].symlink_to(real)
    rep, st = house(env, apply=True)
    assert st["rotation"][1]["status"] == "skipped: symlinked root refused"
    assert len(names(real)) == 2
    # lsize does not follow a symlink into a big tree
    big = tmp_path / "big"
    mk(big / "f", size=100000)
    d = tmp_path / "d"
    d.mkdir()
    (d / "link").symlink_to(big)
    assert hk.lsize(str(d)) < 100000


# ---------------------------------------------------------------- rotation: backups

def test_apply_backups_keep_newest_per_subject_and_never_touch(env):
    b = env["backups"]
    old_dir(b / f"{stamp(90)}-install", 90)
    old_dir(b / f"{stamp(60)}-install", 60)                  # newest install -> kept
    old_dir(b / f"kanban-lane-{stamp(70)}", 70)              # only one of its subject -> kept
    old_dir(b / f"{stamp(45)}-agy-settings", 45)
    old_dir(b / f"{stamp(40)}-agy-settings", 40)
    old_dir(b / "hold-backups", 100)
    old_dir(b / "models", 100)
    mk(b / "config.yaml", age_days=100)
    # name stamp old, but something inside changed recently -> 24h floor (94-manual is the group's newest)
    d = old_dir(b / f"{stamp(95)}-manual", 95)
    mk(d / "fresh.txt", age_days=0.1)
    old_dir(b / f"{stamp(94)}-manual", 94)
    old_dir(b / f"{stamp(96)}-manual", 96)
    # no stamp: age from newest mtime INSIDE, not the dir's own mtime
    nd = old_dir(b / "kanban-sync", 100)
    mk(nd / "kanban.db.new.bak", age_days=2)
    os.utime(nd, (NOW - 100 * DAY, NOW - 100 * DAY))
    assert abs(hk.newest_mtime(str(nd)) - (NOW - 2 * DAY)) < 5
    rep, st = house(env, apply=True)
    archived = names(b / hk.BACKUP_ARCHIVE)
    assert archived == {f"{stamp(90)}-install", f"{stamp(45)}-agy-settings", f"{stamp(96)}-manual"}
    for kept in (f"{stamp(60)}-install", f"kanban-lane-{stamp(70)}", f"{stamp(40)}-agy-settings",
                 "hold-backups", "models", "config.yaml", f"{stamp(95)}-manual", f"{stamp(94)}-manual",
                 "kanban-sync"):
        assert (b / kept).exists(), kept


def test_overall_newest_backup_never_moved_in_cap_pass(env):
    b = env["backups"]
    old_dir(b / f"{stamp(50)}-a", 50, size=500)
    old_dir(b / f"{stamp(40)}-a", 40, size=500)
    rep, st = house(env, apply=True, backup_cap=1, backup_days=1000)
    assert names(b / hk.BACKUP_ARCHIVE) == {f"{stamp(50)}-a"}
    assert (b / f"{stamp(40)}-a").exists()


def test_backup_helpers():
    assert hk.backup_subject("20261101-120000-install") == "install"
    assert hk.backup_subject("kanban-lane-20261101-120000") == "kanban-lane"
    assert hk.log_group("factory-139-weekly-maintenance-b.r2.log") == "factory-139-weekly-maintenance-b"
    assert hk.log_group("weekly-maintenance.log") == "other"
    assert hk.name_stamp("no-stamp-here") is None


def test_log_group_card_ids_without_digits_and_fj_wrappers():
    assert hk.log_group("factory-agy-escalation-engine.r1.log") == "factory-agy-escalation-engine"
    assert hk.log_group("factory-agy-escalation-engine.r2.detached.log") == "factory-agy-escalation-engine"
    assert hk.log_group("fj-factory-agy-escalation-engine-agy-r1.detached.log") == "factory-agy-escalation-engine"
    assert hk.log_group("fj-factory-139-x-b-hermes-r3.detached.log") == "factory-139-x-b"
    assert hk.log_group("fj-factory-139-x-b-r2.detached.log") == "factory-139-x-b"
    assert hk.log_group("req-abc.detached.log") == "other"


def test_digitless_card_keeps_its_newest_log_despite_newer_other_log(env):
    j = env["jobs"]
    mk(j / "factory-agy-escalation-engine.r1.log", age_days=40)
    mk(j / "factory-agy-escalation-engine.r2.log", age_days=30)   # newest of its card group -> kept
    mk(j / "fj-factory-nodigits-agy-r1.detached.log", age_days=30)  # newest (only) of its card group
    mk(j / "kanban-sync.log", age_days=2)                          # newer unprefixed log
    house(env, apply=True)
    assert names(j / hk.LOG_ARCHIVE) == {"factory-agy-escalation-engine.r1.log"}
    assert (j / "factory-agy-escalation-engine.r2.log").exists()
    assert (j / "fj-factory-nodigits-agy-r1.detached.log").exists()


def test_log_cited_in_lessons_json_is_kept(env, tmp_path):
    j = env["jobs"]
    mk(j / "factory-3-l.r1.log", age_days=60)
    mk(j / "factory-3-l.r2.log", age_days=50)
    learn = tmp_path / "repo" / "state" / "learn"
    mk(learn / "lessons.json", text=json.dumps({"lessons": [{"evidence": "jobs/factory-3-l.r1.log"}]}))
    rep = weekly.Report(apply=True)
    hk.run_housekeeping(rep, repo=str(env["repo"]), jobs_dir=str(j), tasks_dir=str(env["tasks"]),
                        inbox_dir=str(env["inbox"]), backups_dir=str(env["backups"]),
                        keep_ref_dirs=[str(learn), str(env["skills"])], apply=True, now=NOW)
    assert (j / "factory-3-l.r1.log").exists()
    assert not (j / hk.LOG_ARCHIVE / "factory-3-l.r1.log").exists()


# ---------------------------------------------------------------- audit

VULN = {"dependencies": [{"name": "pyyaml", "version": "6.0.3",
                          "vulns": [{"id": "PYSEC-1", "fix_versions": ["6.0.4"]}]}]}


def fake_audit(payload, rc=1, err=""):
    calls = []

    def run(cmd):
        calls.append(cmd)
        return rc, json.dumps(payload) if payload is not None else "", err
    run.calls = calls
    return run


def test_audit_findings_file_card_and_release_at_end_of_queue(env):
    run = fake_audit(VULN)
    rep, st = house(env, apply=True, audit_run=run, audit_tool=["pip-audit"])
    assert "--no-deps" in run.calls[0] and "--disable-pip" in run.calls[0]
    card = st["audit"]["filed_card"]
    assert card and card.startswith(hk.CARD_PREFIX)
    text = (env["tasks"] / f"{card}.md").read_text()
    assert text.startswith(f"# {card}") and "Round cap:" in text and "PYSEC-1" in text
    assert "Engine: hermes (fallback: claude)." in text
    decision = Path(st["audit"]["filed_decision"])
    body = decision.read_text()
    assert decision.parent == env["inbox"] and f"release: [{card}]" in body and "priority" not in body
    from factory.inbox.schema import validate_file
    assert validate_file(str(decision), str(env["tasks"])) is None
    # same findings next week: not refiled
    (env["tasks"] / f"{card}.md").rename(env["tasks"] / "moved.md")
    rep2, st2 = house(env, apply=True, audit_run=fake_audit(VULN), audit_tool=["pip-audit"])
    assert st2["audit"]["filed_card"] is None and "already filed" in st2["audit"]["note"]


def test_audit_dry_run_reports_but_files_nothing(env):
    rep, st = house(env, apply=False, audit_run=fake_audit(VULN), audit_tool=["pip-audit"])
    assert st["audit"]["findings"] == 1 and "would file" in st["audit"]["note"]
    assert names(env["tasks"]) == set()
    assert {p.name for p in env["inbox"].iterdir()} == {"state"}


def test_audit_missing_tool_is_a_skip_not_zero(env):
    rep, st = house(env, apply=True)
    assert st["audit"]["online"].startswith("skipped: pip-audit not installed")
    assert "online=skipped" in env["reports"][0][1]


def test_audit_network_failure_is_a_skip(env):
    rep, st = house(env, apply=True, audit_run=fake_audit(None, rc=1, err="ConnectionError"),
                    audit_tool=["pip-audit"])
    assert st["audit"]["online"].startswith("skipped: pip-audit failed")
    assert st["audit"]["filed_card"] is None


def test_audit_offline_unpinned_finding(env):
    (env["repo"] / "requirements-dev.txt").write_text("-r requirements.txt\npytest>=9\n# c\n")
    res = hk.audit(str(env["repo"]), find_tool=lambda: None)
    assert [f["package"] for f in res["findings"]] == ["pytest"]


def test_status_file_is_not_dep_audit_json(env):
    house(env, apply=False)
    assert (env["jobs"] / hk.STATUS_FILE).exists() and not (env["jobs"] / "dep-audit.json").exists()


# ---------------------------------------------------------------- wiring

def test_housekeeping_exception_keeps_prune_report(env, monkeypatch):
    monkeypatch.setattr(weekly, "_prune", lambda rep, *a: rep.say("pruned: branch x"))

    def boom(rep):
        raise FileNotFoundError("log vanished")
    rep = weekly.run_pass(str(env["repo"]), str(env["jobs"]), str(env["tasks"]), str(env["inbox"]),
                          gh=lambda *a: (0, "", ""), after=boom)
    assert "pruned: branch x" in rep.lines
    assert any("housekeeping failed: log vanished" in e for e in rep.errors) and rep.exit_code == 1


def test_main_runs_housekeeping_under_the_lock_with_overrides(env, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("CARDS_DIR", str(env["tasks"]))
    monkeypatch.setattr(weekly, "_real_gh", lambda a, c: (1, "", "no gh"))
    seen = []
    real = hk.run_housekeeping

    def spy(rep, **kw):
        seen.append(kw)
        assert os.path.isdir(env["jobs"] / weekly.LOCK_DIRNAME)  # same lock held
        return real(rep, **kw)
    monkeypatch.setattr(hk, "run_housekeeping", spy)
    rc = weekly.main(["--repo", str(env["repo"]), "--jobs-dir", str(env["jobs"]), "--tasks-dir",
                      str(tmp_path / "unused"), "--inbox-dir", str(env["inbox"]),
                      "--backups-dir", str(env["backups"])])
    assert seen and seen[0]["tasks_dir"] == str(env["tasks"]) and seen[0]["apply"] is False
    assert os.path.join(str(env["repo"]), "state", "learn") in seen[0]["keep_ref_dirs"]
    assert (env["jobs"] / hk.STATUS_FILE).exists()
    assert rc == 1  # repo is not a git repo: prune errors, housekeeping still ran
