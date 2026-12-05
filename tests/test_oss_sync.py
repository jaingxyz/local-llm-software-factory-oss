"""Tests for the daily OSS export sync (no live e2e, no network push)."""
from __future__ import annotations

import json
import subprocess
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

import factory.oss_sync as oss
from factory import export_pipeline as ep

PT = ZoneInfo("America/Los_Angeles")


def _git(cwd, *args, check=True, env=None):
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=check, env=env,
    )


def _init_repo(path: Path, message="init", tree_text="hello\n"):
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.name", "t")
    _git(path, "config", "user.email", "t@example.com")
    (path / "README.md").write_text(tree_text)
    (path / "LICENSE").write_text("MIT License\nCopyright (c) 2026 jaingxyz\n")
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", message)
    return path


def _leak_report(out: Path, gitleaks_rc=0, trufflehog_rc=0, hits=None, exceptions=False):
    hits = hits or []
    lines = [
        "# OSS export leak report",
        "",
        "## Forbid-list leak hits",
    ]
    if hits:
        for h in hits:
            lines.append(f"- {h}")
        if exceptions:
            lines += ["", "Documented exceptions (synthetic, not real addresses):", "- tests/x.py:1 [email] fake@example.com"]
    elif exceptions:
        lines += ["(none beyond documented exceptions)", "", "Documented exceptions (synthetic, not real addresses):", "- tests/x.py:1 [email] fake@example.com"]
    else:
        lines.append("(none)")
    lines += [
        "",
        "## Scanner results",
        f"- gitleaks: 0 findings (rc={gitleaks_rc})",
        f"- trufflehog: 0 findings after test-fixture allowlist (0 raw) (rc={trufflehog_rc})",
        "",
    ]
    out.mkdir(parents=True, exist_ok=True)
    (out / "leak-report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _export_artifact(path: Path, **report_kw):
    repo = _init_repo(path / "repo", message="Squashed OSS export of local-llm-software-factory (dry-run artifact)")
    tree = path / "tree"
    tree.mkdir(parents=True, exist_ok=True)
    for item in repo.iterdir():
        if item.name == ".git":
            continue
        dest = tree / item.name
        if item.is_file():
            dest.write_text(item.read_text())
    _leak_report(path, **report_kw)
    return path


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("FACTORY_FRESH_INSTALL_RECORD", str(home / "fresh-install-record.json"))
    # Never touch the host sign-off path.
    return home


def test_sign_off_absent_and_empty(tmp_path):
    missing = tmp_path / "nope"
    assert oss.sign_off_present(missing) is False
    empty = tmp_path / "empty"
    empty.write_text("")
    assert oss.sign_off_present(empty) is False
    ok = tmp_path / "ok"
    ok.write_text("approved\n")
    assert oss.sign_off_present(ok) is True
    # The default path constant is the documented file; this test never creates it.
    assert oss.DEFAULT_SIGN_OFF.endswith("oss-publish-approved")


def test_push_if_approved_without_flag_does_not_push(tmp_path, monkeypatch):
    repo = _init_repo(tmp_path / "oss")
    called = []

    def boom(*a, **k):
        called.append(a)
        raise AssertionError("git must not be called for a push when sign-off is missing")

    monkeypatch.setattr(oss, "_run", boom)
    result = oss.push_if_approved(repo, tmp_path / "missing-sign-off")
    assert result["status"] == "awaiting sign-off"
    assert called == []


def test_push_if_approved_no_push_flag_even_with_sign_off(tmp_path, monkeypatch):
    repo = _init_repo(tmp_path / "oss")
    flag = tmp_path / "approved"
    flag.write_text("yes\n")
    called = []

    def track(cmd, **k):
        called.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="abc\n", stderr="")

    monkeypatch.setattr(oss, "_run", track)
    result = oss.push_if_approved(repo, flag, no_push=True)
    assert result["status"].startswith("push skipped")
    assert called == []


def test_push_if_approved_never_force_pushes(tmp_path, monkeypatch):
    repo = _init_repo(tmp_path / "oss")
    flag = tmp_path / "approved"
    flag.write_text("yes\n")
    pushes = []

    def fake_run(cmd, **k):
        if cmd[:2] == ["git", "rev-parse"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="deadbeef\n", stderr="")
        if cmd[:2] == ["git", "remote"] and len(cmd) == 2:
            return subprocess.CompletedProcess(cmd, 0, stdout="origin\n", stderr="")
        if "push" in cmd:
            pushes.append(cmd)
            assert oss._is_force_push(cmd) is False
            assert "--force" not in cmd and "-f" not in cmd and "--force-with-lease" not in cmd
            return subprocess.CompletedProcess(cmd, 0, stdout="ok\n", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(oss, "_run", fake_run)
    result = oss.push_if_approved(repo, flag, remote_url="https://example.invalid/repo.git")
    assert result["status"] == "pushed"
    assert pushes == [["git", "push", "--follow-tags", "origin", "main"]]


def test_is_force_push_detects_flags():
    assert oss._is_force_push(["git", "push", "--force", "origin", "main"]) is True
    assert oss._is_force_push(["git", "push", "--force-with-lease", "origin", "main"]) is True
    assert oss._is_force_push(["git", "push", "-f", "origin", "main"]) is True
    assert oss._is_force_push(["git", "push", "--follow-tags", "origin", "main"]) is False
    assert oss._is_force_push(["git", "push", "-u", "origin", "main"]) is False


def test_commit_new_tree_adds_one_commit_and_does_not_amend(tmp_path):
    seed = _init_repo(tmp_path / "seed", tree_text="v1\n")
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", "-q", str(seed), str(clone))
    first = _git(clone, "rev-parse", "HEAD").stdout.strip()
    new_tree = tmp_path / "tree"
    new_tree.mkdir()
    (new_tree / "README.md").write_text("v2\n")
    (new_tree / "LICENSE").write_text("MIT License\nCopyright (c) 2026 jaingxyz\n")
    sha = oss.commit_new_tree(clone, new_tree, "Update the public factory export\n\n- README tweak\n")
    assert sha is not None
    assert sha != first
    log = _git(clone, "log", "--format=%P %s").stdout.strip().splitlines()
    assert len(log) == 2
    # Newest commit has the seed as its only parent (no amend, no orphan).
    assert log[0].startswith(first[:8]) or first in log[0]
    assert "Update the public factory export" in log[0]
    # Second run with the same tree makes no new commit.
    again = oss.commit_new_tree(clone, new_tree, "should not commit")
    assert again is None
    assert _git(clone, "rev-parse", "HEAD").stdout.strip() == sha


def test_commit_new_tree_refuses_dirty_clone(tmp_path):
    repo = _init_repo(tmp_path / "oss")
    (repo / "README.md").write_text("dirty\n")
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "README.md").write_text("x\n")
    with pytest.raises(RuntimeError, match="uncommitted"):
        oss.commit_new_tree(repo, tree, "nope")


def test_seed_local_oss_drops_remotes(tmp_path):
    seed = _init_repo(tmp_path / "seed")
    dest = tmp_path / "code" / "local-llm-software-factory-oss"
    sha = oss.seed_local_oss(dest, seed)
    assert sha
    remotes = _git(dest, "remote").stdout.strip()
    assert remotes == ""
    assert (dest / "README.md").is_file()


def test_prune_moves_to_archive_and_never_deletes(tmp_path):
    daily = tmp_path / "daily"
    archive = tmp_path / "archive"
    keep = None
    for i, name in enumerate([
        "oss-export-20261201-010000",
        "oss-export-20261202-010000",
        "oss-export-20261203-010000",
        "oss-export-20261204-010000",
    ]):
        d = daily / name
        d.mkdir(parents=True)
        (d / "marker").write_text(name)
        if i == 3:
            keep = d
    # also a protected seed-like dir name that we will protect
    protected = daily / "oss-export-keep-me"
    protected.mkdir()
    (protected / "marker").write_text("protected")
    moved = oss.prune_old_exports(daily, archive, keep=2, protect=[keep, protected])
    # Newest two non-protected would be 1204 and 1203; 1201 and 1202 move.
    # protect 1204 and keep-me; keep=2 means the two newest *unprotected* stay: 1203 and... wait.
    # dirs sorted by name desc: 1204, 1203, 1202, 1201, keep-me (keep-me is protected so excluded).
    # After dropping protected (1204 and keep-me): 1203, 1202, 1201. keep=2 => move 1201 only? 
    # 1204 is protected so not in the list. List: 1203, 1202, 1201. keep 2 => move 1201.
    # Hmm I wanted to test moving several. Let me just assert moved dirs exist in archive and not deleted.
    assert moved
    for row in moved:
        src, dest = row.split(" -> ")
        assert not Path(src).exists()
        assert Path(dest).exists()
        assert Path(dest).joinpath("marker").is_file()
    assert (keep / "marker").is_file()
    assert (protected / "marker").is_file()
    # Nothing was deleted: every marker lives under daily or archive.
    markers = list(tmp_path.rglob("marker"))
    assert len(markers) == 5


def test_export_ok_ignores_documented_exceptions(tmp_path):
    # A clean export still lists synthetic exceptions; those are not failures.
    good = _export_artifact(tmp_path / "good", exceptions=True)
    ok, info = oss.export_ok(good)
    assert ok is True
    assert info["forbid_list_hits"] == 0


def test_export_ok_fails_closed_on_hits_and_scanners(tmp_path):
    good = _export_artifact(tmp_path / "good")
    ok, info = oss.export_ok(good)
    assert ok is True
    assert info["exported_tree"]
    assert info["forbid_list_hits"] == 0

    bad_hits = _export_artifact(tmp_path / "hits", hits=["ops/foo.py:3 [home] /Users" "/someone"])
    ok, info = oss.export_ok(bad_hits)
    assert ok is False
    assert info["forbid_list_hits"] == 1

    bad_scan = _export_artifact(tmp_path / "scan", gitleaks_rc=1)
    ok, _ = oss.export_ok(bad_scan)
    assert ok is False


def test_in_lora_defer_window_sunday_morning_only():
    sunday_2am = datetime(2026, 12, 6, 2, 0, tzinfo=PT)
    monday_1am = datetime(2026, 12, 7, 1, 0, tzinfo=PT)
    sunday_1am = datetime(2026, 12, 6, 1, 0, tzinfo=PT)
    sunday_130 = datetime(2026, 12, 6, 1, 30, tzinfo=PT)
    assert oss.in_lora_defer_window(sunday_2am) is True
    assert oss.in_lora_defer_window(sunday_130) is True
    assert oss.in_lora_defer_window(sunday_1am) is False
    assert oss.in_lora_defer_window(monday_1am) is False


def test_changelog_lists_subjects_and_redacts_email(tmp_path):
    repo = _init_repo(tmp_path / "src")
    (repo / "README.md").write_text("two\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "Merge pull request #229 from example\n")
    (repo / "README.md").write_text("three\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "Notify jane@example.com about the README\n")
    old, new = _git(repo, "rev-parse", "HEAD~2").stdout.strip(), _git(repo, "rev-parse", "HEAD").stdout.strip()
    text = oss.changelog(repo, old, new, env={"HOME": str(tmp_path)})
    assert "Merge pull request #229" in text
    assert "jane@example.com" not in text
    assert "<redacted-email>" in text


def test_cmd_sync_skip_e2e_exports_and_does_not_push(isolated, tmp_path, monkeypatch):
    home = isolated
    private = _init_repo(tmp_path / "private", message="private main")
    # A second private commit so there is a changelog once we have state, and
    # so the export pipeline has a real tree. We stub run_export instead.
    seed = _init_repo(tmp_path / "seed", tree_text="seed\n")

    created = {}

    def fake_fetch(repo, remote="origin", branch="main"):
        return 0

    def fake_export(repo, base, out, report=None):
        created["out"] = out
        _export_artifact(out)
        return 0

    pushes = []

    def capture_push(*a, **k):
        pushes.append((a, k))
        raise AssertionError("push must not run on --skip-e2e of an untested tree")

    monkeypatch.setattr(oss, "fetch_private_main", fake_fetch)
    monkeypatch.setattr(oss, "run_export", fake_export)
    monkeypatch.setattr(oss, "push_if_approved", capture_push)
    monkeypatch.setattr(oss, "should_defer_e2e", lambda **k: (_ for _ in ()).throw(AssertionError("e2e should not be considered under --skip-e2e before gate check")))
    monkeypatch.setattr(oss.fresh_install, "gate_status", lambda *a, **k: "unknown")
    monkeypatch.setattr(oss.fresh_install, "tree_hash", lambda repo_dir: "treehash")

    state = home / ".hermes/state/oss-sync.json"
    report = home / ".hermes/state/oss-sync-report.md"
    local = home / "code/local-llm-software-factory-oss"
    # Do not create a sign-off file.
    sign_off = home / ".hermes/state/oss-publish-approved"
    assert not sign_off.exists()

    rc = oss.main([
        "--repo", str(private),
        "--base", "main",
        "--local-oss", str(local),
        "--export-root", str(home / "oss-export/daily"),
        "--archive-root", str(home / "oss-export/archive"),
        "--state", str(state),
        "--report", str(report),
        "--sign-off", str(sign_off),
        "--seed", str(seed),
        "--jobs-dir", str(home / ".hermes/handoffs/jobs"),
        "--skip-e2e",
        "--no-push",
    ])
    assert rc == 0
    assert state.is_file() and report.is_file()
    data = json.loads(state.read_text())
    assert data["fresh_install"] == "deferred"
    assert data["push"] in {"awaiting sign-off", "held"}
    assert local.is_dir()  # seeded from last good export
    # Seeded SHA equals the seed HEAD; no extra commit on top.
    assert _git(local, "rev-parse", "HEAD").stdout.strip() == _git(seed, "rev-parse", "HEAD").stdout.strip()
    assert _git(local, "rev-list", "--count", "HEAD").stdout.strip() == "1"
    assert not sign_off.exists()
    assert pushes == []
    assert "awaiting sign-off" in report.read_text() or "e2e was skipped" in report.read_text()


def test_cmd_sync_scan_failure_does_not_commit_or_push(isolated, tmp_path, monkeypatch):
    home = isolated
    private = _init_repo(tmp_path / "private")
    seed = _init_repo(tmp_path / "seed")
    local = home / "code/oss"
    # Pre-seed so we can assert it did not gain a commit.
    oss.seed_local_oss(local, seed)
    before = _git(local, "rev-parse", "HEAD").stdout.strip()

    def fake_export(repo, base, out, report=None):
        _export_artifact(out, hits=["secret.py:1 [token] AKIAEXAMPLE"])
        return 1

    monkeypatch.setattr(oss, "fetch_private_main", lambda *a, **k: 0)
    monkeypatch.setattr(oss, "run_export", fake_export)
    monkeypatch.setattr(oss, "push_if_approved", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no push")))
    monkeypatch.setattr(oss, "run_fresh_install", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no e2e")))

    sign_off = home / "not-created"
    rc = oss.main([
        "--repo", str(private),
        "--base", "main",
        "--local-oss", str(local),
        "--export-root", str(home / "daily"),
        "--archive-root", str(home / "archive"),
        "--state", str(home / "state.json"),
        "--report", str(home / "report.md"),
        "--sign-off", str(sign_off),
        "--seed", str(seed),
        "--jobs-dir", str(home / "jobs"),
    ])
    assert rc == 1
    assert _git(local, "rev-parse", "HEAD").stdout.strip() == before
    assert not sign_off.exists()
    data = json.loads((home / "state.json").read_text())
    assert data["forbid_list_hits"] == 1
    assert data["push"] == "not attempted"


def test_cmd_sync_passing_gate_commits_once_and_awaits_sign_off(isolated, tmp_path, monkeypatch):
    home = isolated
    private = _init_repo(tmp_path / "private", message="base")
    (private / "README.md").write_text("feature\n")
    _git(private, "add", "-A")
    _git(private, "commit", "-q", "-m", "Add a public README note")
    seed = _init_repo(tmp_path / "seed", tree_text="hello\n")

    def fake_export(repo, base, out, report=None):
        art = _export_artifact(out)
        # Make the exported tree differ from the seed so a new commit is needed.
        (art / "tree" / "README.md").write_text("feature\n")
        (art / "repo" / "README.md").write_text("feature\n")
        _git(art / "repo", "add", "-A")
        _git(art / "repo", "commit", "-q", "-m", "exported")
        return 0

    monkeypatch.setattr(oss, "fetch_private_main", lambda *a, **k: 0)
    monkeypatch.setattr(oss, "run_export", fake_export)
    monkeypatch.setattr(oss.fresh_install, "gate_status", lambda *a, **k: "pass")
    monkeypatch.setattr(oss, "run_fresh_install", lambda *a, **k: (_ for _ in ()).throw(AssertionError("e2e already recorded")))
    # sign-off file must not be created; push should report awaiting.
    sign_off = home / ".hermes/state/oss-publish-approved"
    local = home / "code/local-llm-software-factory-oss"

    rc = oss.main([
        "--repo", str(private),
        "--base", "main",
        "--local-oss", str(local),
        "--export-root", str(home / "oss-export/daily"),
        "--archive-root", str(home / "oss-export/archive"),
        "--state", str(home / "state.json"),
        "--report", str(home / "report.md"),
        "--sign-off", str(sign_off),
        "--seed", str(seed),
        "--jobs-dir", str(home / "jobs"),
        "--no-push",
    ])
    assert rc == 0
    assert not sign_off.exists()
    data = json.loads((home / "state.json").read_text())
    assert data["fresh_install"] == "pass"
    assert data["local_commit"]
    assert data["push"] in {"push skipped (--no-push)", "awaiting sign-off"}
    # History: seed commit + one new commit, no rewrite.
    assert _git(local, "rev-list", "--count", "HEAD").stdout.strip() == "2"
    assert "Update the public factory export" in _git(local, "log", "-1", "--format=%s").stdout
    assert "Add a public README note" in data["changelog"]
    # Running again with the same private tip should not add another commit.
    rc = oss.main([
        "--repo", str(private),
        "--base", "main",
        "--local-oss", str(local),
        "--export-root", str(home / "oss-export/daily"),
        "--archive-root", str(home / "oss-export/archive"),
        "--state", str(home / "state.json"),
        "--report", str(home / "report.md"),
        "--sign-off", str(sign_off),
        "--seed", str(seed),
        "--jobs-dir", str(home / "jobs"),
        "--no-push",
    ])
    assert rc == 0
    assert _git(local, "rev-list", "--count", "HEAD").stdout.strip() == "2"
    assert not sign_off.exists()


def test_should_defer_when_factory_busy(monkeypatch):
    monkeypatch.setattr(oss, "factory_busy_detail", lambda **k: "factory-job.sh is running")
    defer, reason = oss.should_defer_e2e()
    assert defer is True
    assert "factory-job.sh" in reason


def test_default_sign_off_path_is_documented_location(isolated):
    path = oss.default_sign_off_path(env={"HOME": str(isolated)})
    assert path == isolated / ".hermes/state/oss-publish-approved"
    assert not path.exists()


FAKE_IDS = {
    "name": "Alice",
    "surname": "Smithers",
    "full_name": "Alice Smithers",
    "username": "aliceex",
    "hostname": "alice-host",
    "launchd_prefix": "com.aliceex",
}


def test_sanitize_uses_export_pipeline_name_rules():
    raw = "flags: qwen_lora on (Alice approved 2026-11-01 on alice-host)"
    cleaned = oss.sanitize_text(raw, identifiers=FAKE_IDS, env={"HOME": "/tmp/x"})
    assert "Alice" not in cleaned
    assert "alice-host" not in cleaned
    assert "the maintainer" in cleaned
    assert "localhost" in cleaned


def test_sanitize_and_leak_scan_catch_residual_home_path():
    # After transforms, a leftover personal path is still a forbid-list hit.
    text = "notes at /Users" "/someone/secret"
    # even with empty identifiers, the generic home-path rule applies
    cleaned = oss.sanitize_text(text, identifiers={}, env={"HOME": "/tmp/x"})
    assert "/Users/" not in cleaned
    # A path that sneaks into a finished message is refused.
    hits = oss.leak_hits_in_text("touch /Users" "/someone/secret", identifiers={})
    assert hits and any(h["kind"].startswith("personal home path") for h in hits)


def test_cmd_sync_refuses_commit_when_message_still_leaks(isolated, tmp_path, monkeypatch):
    home = isolated
    private = _init_repo(tmp_path / "private", message="base")
    (private / "README.md").write_text("feature\n")
    _git(private, "add", "-A")
    _git(private, "commit", "-q", "-m", "Add a public README note")
    seed = _init_repo(tmp_path / "seed", tree_text="hello\n")

    def fake_export(repo, base, out, report=None):
        art = _export_artifact(out)
        (art / "tree" / "README.md").write_text("feature\n")
        (art / "repo" / "README.md").write_text("feature\n")
        _git(art / "repo", "add", "-A")
        _git(art / "repo", "commit", "-q", "-m", "exported")
        return 0

    monkeypatch.setattr(oss, "fetch_private_main", lambda *a, **k: 0)
    monkeypatch.setattr(oss, "run_export", fake_export)
    monkeypatch.setattr(oss.fresh_install, "gate_status", lambda *a, **k: "pass")
    monkeypatch.setattr(
        oss, "leak_hits_in_text",
        lambda *a, **k: [{"kind": "personal home path", "match": "/Users" "/someone"}],
    )
    local = home / "code/oss"
    oss.seed_local_oss(local, seed)
    before = _git(local, "rev-parse", "HEAD").stdout.strip()
    sign_off = home / "not-created"
    rc = oss.main([
        "--repo", str(private), "--base", "main",
        "--local-oss", str(local),
        "--export-root", str(home / "daily"),
        "--archive-root", str(home / "archive"),
        "--state", str(home / "state.json"),
        "--report", str(home / "report.md"),
        "--sign-off", str(sign_off),
        "--seed", str(seed),
        "--jobs-dir", str(home / "jobs"),
        "--no-push",
    ])
    assert rc == 1
    assert _git(local, "rev-parse", "HEAD").stdout.strip() == before
    assert not sign_off.exists()
    data = json.loads((home / "state.json").read_text())
    assert data["push"] == "not attempted"
    assert data.get("last_committed_private_sha") in (None, "")


def test_deferred_run_does_not_advance_changelog_baseline(isolated, tmp_path, monkeypatch):
    home = isolated
    private = _init_repo(tmp_path / "private", message="base")
    seed = _init_repo(tmp_path / "seed")
    monkeypatch.setattr(oss, "fetch_private_main", lambda *a, **k: 0)
    def _exp(repo, base, out, report=None):
        _export_artifact(out)
        return 0
    monkeypatch.setattr(oss, "run_export", _exp)
    monkeypatch.setattr(oss.fresh_install, "gate_status", lambda *a, **k: "unknown")
    monkeypatch.setattr(oss, "should_defer_e2e", lambda **k: (_ for _ in ()).throw(AssertionError("skipped")))
    sign_off = home / "not-created"
    common = [
        "--repo", str(private), "--base", "main",
        "--local-oss", str(home / "code/oss"),
        "--export-root", str(home / "daily"),
        "--archive-root", str(home / "archive"),
        "--state", str(home / "state.json"),
        "--report", str(home / "report.md"),
        "--sign-off", str(sign_off),
        "--seed", str(seed),
        "--jobs-dir", str(home / "jobs"),
        "--skip-e2e", "--no-push",
    ]
    assert oss.main(common) == 0
    data = json.loads((home / "state.json").read_text())
    assert data.get("last_committed_private_sha") in (None, "")
    private_sha = data["private_sha"]
    # A later passing run must changelog from the beginning (not from the deferred tip).
    monkeypatch.setattr(oss.fresh_install, "gate_status", lambda *a, **k: "pass")
    # Make the exported tree differ so a new commit happens.
    def fake_export(repo, base, out, report=None):
        art = _export_artifact(out)
        (art / "tree" / "README.md").write_text("later\n")
        (art / "repo" / "README.md").write_text("later\n")
        _git(art / "repo", "add", "-A")
        _git(art / "repo", "commit", "-q", "-m", "exported")
        return 0
    monkeypatch.setattr(oss, "run_export", fake_export)
    assert oss.main([
        "--repo", str(private), "--base", "main",
        "--local-oss", str(home / "code/oss"),
        "--export-root", str(home / "daily"),
        "--archive-root", str(home / "archive"),
        "--state", str(home / "state.json"),
        "--report", str(home / "report.md"),
        "--sign-off", str(sign_off),
        "--seed", str(seed),
        "--jobs-dir", str(home / "jobs"),
        "--no-push",
    ]) == 0
    data = json.loads((home / "state.json").read_text())
    assert data["last_committed_private_sha"] == private_sha
    assert data["fresh_install"] == "pass"


def test_public_username_comes_from_identifiers():
    assert oss.public_username(identifiers={"username": "aliceex"}) == "aliceex"
    assert oss.public_username(identifiers={}) == "jaingxyz"
