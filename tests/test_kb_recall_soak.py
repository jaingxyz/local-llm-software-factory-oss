"""KB recall shadow soak: flips factory_kb_recall shadow -> on only after three clean cards."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from factory.flags import factory_kb_recall_mode
from factory.memory import kb_recall_soak as soak

FLAGS = (
    "# header comment\n"
    "version: 1\n"
    "memory_provider: builtin\n"
    "personal_memory: off        # S6\n"
    "factory_kb_recall: {mode}  # factory-147 off|shadow|on  Rollback = off.\n"
    "worker_kb: on\n"
)
CLEAN = {"id": "lesson-1", "type": "policy", "name": "policy-tests-first.md", "tokens": 12}


@pytest.fixture
def env(tmp_path):
    jobs, backups = tmp_path / "jobs", tmp_path / "backups"
    jobs.mkdir()
    flags = tmp_path / "factory-flags.yaml"
    flags.write_text(FLAGS.format(mode="shadow"), encoding="utf-8")
    return jobs, flags, backups


def artifact(jobs: Path, card: str, recalled=None, mode="shadow", rnd=1) -> None:
    data = {"mode": mode, "injection_happened": False, "considered": 1,
            "recalled": [CLEAN] if recalled is None else recalled, "dropped": [], "truncated": [],
            "token_count": 12, "timeout": False}
    (jobs / f"{card}.r{rnd}.kb-recall.json").write_text(json.dumps(data), encoding="utf-8")


def merge(jobs, flags, backups, card):
    return soak.run_soak(card, jobs, flags, backups, now=lambda: 0.0)


def test_fewer_than_three_cards_does_not_flip(env):
    jobs, flags, backups = env
    for c in ("card-a", "card-b"):
        artifact(jobs, c)
        res = merge(jobs, flags, backups, c)
    assert res["rc"] == soak.RC_QUIET
    assert factory_kb_recall_mode(str(flags)) == "shadow"
    assert not backups.exists()


def test_three_clean_cards_flip_to_on_with_backup(env):
    jobs, flags, backups = env
    for c in ("card-a", "card-b", "card-c"):
        artifact(jobs, c)
        res = merge(jobs, flags, backups, c)
    assert res["rc"] == soak.RC_FLIPPED
    assert factory_kb_recall_mode(str(flags)) == "on"
    backup = Path(res["backup"])
    assert backup.parent == backups
    assert backup.read_text(encoding="utf-8") == FLAGS.format(mode="shadow")


def test_flip_changes_only_the_recall_key(env):
    jobs, flags, backups = env
    before = flags.read_text(encoding="utf-8").splitlines()
    for c in ("card-a", "card-b", "card-c"):
        artifact(jobs, c)
        merge(jobs, flags, backups, c)
    after = flags.read_text(encoding="utf-8").splitlines()
    changed = [(b, a) for b, a in zip(before, after, strict=True) if b != a]
    assert len(changed) == 1
    old, new = changed[0]
    assert old.startswith("factory_kb_recall: shadow") and new.startswith("factory_kb_recall: on")
    assert old.split("#", 1)[1] == new.split("#", 1)[1]


def test_cards_without_shadow_artifact_do_not_count(env):
    jobs, flags, backups = env
    artifact(jobs, "card-off", mode="off")  # built while the flag was off
    artifact(jobs, "card-a")
    artifact(jobs, "card-b")
    for c in ("card-none", "card-off", "card-a", "card-b"):  # card-none: cloud-built, no artifact
        res = merge(jobs, flags, backups, c)
    assert res["rc"] == soak.RC_QUIET
    assert factory_kb_recall_mode(str(flags)) == "shadow"


@pytest.mark.parametrize("bad", [
    {"id": "pref-1", "type": "preference", "name": "pref.md"},
    {"id": "ep-1", "type": "episodic", "name": "ep.md"},
    {"id": "f-1", "type": "fact", "name": "hermes-note.md"},
    {"id": "p-1", "type": "fact", "name": "f.md", "data_class": "P"},
])
def test_denied_or_personal_recall_keeps_shadow_and_reports(env, bad):
    jobs, flags, backups = env
    artifact(jobs, "card-a")
    artifact(jobs, "card-b", recalled=[CLEAN, bad])
    artifact(jobs, "card-c")
    for c in ("card-a", "card-b", "card-c"):
        res = merge(jobs, flags, backups, c)
    assert res["rc"] == soak.RC_FAILED
    assert bad["id"] in res["message"]
    assert factory_kb_recall_mode(str(flags)) == "shadow"
    assert not backups.exists()


@pytest.mark.parametrize("log_name,line", [
    ("card-b.r2.log", "LEAK: commit 0: recalled KB text appears in text"),
    ("card-b.merge-20261204-120000.log", "PR description gate rc=2: INVALID: body: class-P content appears in text (email)"),
    ("card-b.merge-20261204-120000.log", "INVALID: leak check: KB recall timed out; cannot verify text"),
])
def test_leak_failure_keeps_shadow_and_reports(env, log_name, line):
    jobs, flags, backups = env
    for c in ("card-a", "card-b", "card-c"):
        artifact(jobs, c)
    (jobs / log_name).write_text(f"=== start\n{line}\n", encoding="utf-8")
    for c in ("card-a", "card-b", "card-c"):
        res = merge(jobs, flags, backups, c)
    assert res["rc"] == soak.RC_FAILED
    assert log_name in res["message"]
    assert factory_kb_recall_mode(str(flags)) == "shadow"


@pytest.mark.parametrize("log_name,line", [
    ("card-b.r4.log", "The prepare step logs `LEAK: ...` and exits 2"),
    ("card-b.r1.log", "- Add leak check: recalled text never reaches the PR"),
    ("card-b.r1.log", "  3. run leak check: read PR title/body; recalled KB text appears in text?"),
    ("card-b.r2.tests.log", "LEAK: commit 0: recalled KB text appears in text"),
    ("card-b.r2.docs-drift.log", "LEAK: commit 0: recalled KB text appears in text"),
    ("card-b.merge-20261204-120000.log", "PR description gate rc=2: INVALID: missing card marker"),
    ("card-b.merge-20261204-120000.log", "tests mention leak check: and LEAK: in prose"),
])
def test_leak_prose_in_logs_does_not_fail_soak(env, log_name, line):
    jobs, flags, backups = env
    for c in ("card-a", "card-b", "card-c"):
        artifact(jobs, c)
    (jobs / log_name).write_text(f"=== start\n{line}\n", encoding="utf-8")
    for c in ("card-a", "card-b", "card-c"):
        res = merge(jobs, flags, backups, c)
    assert res["rc"] == soak.RC_FLIPPED, res["message"]
    assert factory_kb_recall_mode(str(flags)) == "on"


def test_unreadable_artifact_fails_closed(env):
    jobs, flags, backups = env
    artifact(jobs, "card-a")
    artifact(jobs, "card-c")
    (jobs / "card-b.r1.kb-recall.json").write_text("{not json", encoding="utf-8")
    for c in ("card-a", "card-b", "card-c"):
        res = merge(jobs, flags, backups, c)
    assert res["rc"] == soak.RC_FAILED
    assert factory_kb_recall_mode(str(flags)) == "shadow"


def test_failed_soak_is_not_rejudged(env):
    jobs, flags, backups = env
    artifact(jobs, "card-a", recalled=[{"id": "x", "type": "trace", "name": "t.md"}])
    for c in ("card-b", "card-c", "card-d"):
        artifact(jobs, c)
    for c in ("card-a", "card-b", "card-c", "card-d"):
        res = merge(jobs, flags, backups, c)
    assert res["rc"] == soak.RC_QUIET
    assert "already decided" in res["message"]
    assert factory_kb_recall_mode(str(flags)) == "shadow"


@pytest.mark.parametrize("mode", ["off", "on"])
def test_flag_not_shadow_never_flips_or_records(env, mode):
    jobs, flags, backups = env
    flags.write_text(FLAGS.format(mode=mode), encoding="utf-8")
    for c in ("card-a", "card-b", "card-c", "card-d"):
        artifact(jobs, c)
        res = merge(jobs, flags, backups, c)
    assert res["rc"] == soak.RC_QUIET
    assert factory_kb_recall_mode(str(flags)) == mode
    assert not (jobs / soak.STATE_FILE).exists()
    assert not backups.exists()


def test_cli_reports_flip_with_rc(env, capsys):
    jobs, flags, backups = env
    for c in ("card-a", "card-b"):
        artifact(jobs, c)
        merge(jobs, flags, backups, c)
    artifact(jobs, "card-c")
    rc = soak.main(["--card", "card-c", "--jobs-dir", str(jobs), "--flags-path", str(flags),
                    "--backup-dir", str(backups)])
    assert rc == soak.RC_FLIPPED
    assert "shadow -> on" in capsys.readouterr().out
