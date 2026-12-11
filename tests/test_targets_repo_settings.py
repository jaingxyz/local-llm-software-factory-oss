import json
import os
from pathlib import Path

from factory import targets_repo_settings as tr

PATCH_CMD = ["api", "-X", "PATCH", "repos/jaingxyz/plumerize", "-f", "delete_branch_on_merge=true"]


def recording_run(info, after=True):
    """Fake gh runner: answers the first read with ``info`` and the read-back with ``after``."""
    calls = []

    def run(args, cwd=None):
        calls.append(list(args))
        if args[:2] == ["api", "-X"]:
            return 0, "{}", ""
        jq = args[args.index("--jq") + 1]
        if "owner" in jq:
            return 0, json.dumps(info), ""
        return 0, json.dumps(after), ""

    return run, calls


def write_config(tmp_path, targets=None):
    cfg = tmp_path / "targets.yaml"
    cfg.write_text(
        "default: local-llm-software-factory\n"
        "worktree_root: ~/code/factory-wt\n"
        "targets:\n"
        "  local-llm-software-factory:\n"
        "    gh: jaingxyz/local-llm-software-factory\n"
        "    path: ~/code/local-llm-software-factory\n"
        "    base: main\n"
        "    test_command: pytest -q tests\n"
        "  plumerize:\n"
        "    gh: jaingxyz/plumerize\n"
        "    path: ~/code/plumerize\n"
        "    base: main\n"
        "    test_command: npm test\n"
    )
    return cfg


def test_setting_off_admin_owner_patches_and_logs(tmp_path):
    log = tmp_path / "jobs" / "target-repo-settings.jsonl"
    run, calls = recording_run({"delete_branch_on_merge": False, "admin": True, "owner": "jaingxyz"})

    rec = tr.ensure_slug("jaingxyz/plumerize", apply=True, run=run, log_path=str(log))
    assert rec["decision"] == "changed"
    assert rec["before"] is False and rec["after"] is True
    patches = [c for c in calls if c[:2] == ["api", "-X"]]
    assert patches == [PATCH_CMD]
    lines = [json.loads(l) for l in log.read_text().splitlines()]
    assert len(lines) == 1
    assert set(lines[0]) == {"ts", "slug", "before", "after", "decision", "reason"}
    assert lines[0]["decision"] == "changed" and lines[0]["slug"] == "jaingxyz/plumerize"


def test_owner_match_is_case_insensitive(tmp_path):
    run, calls = recording_run({"delete_branch_on_merge": False, "admin": True, "owner": "JaingXYZ"})
    rec = tr.ensure_slug("jaingxyz/plumerize", apply=True, run=run, log_path=str(tmp_path / "l.jsonl"))
    assert rec["decision"] == "changed"


def test_invalid_slug_never_calls_gh(tmp_path):
    run, calls = recording_run({})
    for bad in ["", "noslash", "a/b/c", "-x/y", "a/..", "a/b;rm"]:
        rec = tr.ensure_slug(bad, apply=True, run=run, log_path=str(tmp_path / "l.jsonl"))
        assert rec["decision"] == "skipped" and "invalid slug" in rec["reason"]
    assert calls == []


def test_already_on_no_patch(tmp_path):
    log = tmp_path / "jobs" / "log.jsonl"
    state = {"info": {"delete_branch_on_merge": True, "admin": True, "owner": "jaingxyz"}}

    def run(args, cwd=None):
        if args[:2] == ["api", "-X"]:
            raise AssertionError("PATCH should not be sent")
        if "--jq" in args:
            return 0, json.dumps(state["info"]), ""
        return 0, "", ""

    rec = tr.ensure_slug("jaingxyz/plumerize", apply=True, run=run, log_path=str(log))
    assert rec["decision"] == "already_on"


def test_upstream_owner_skipped(tmp_path):
    log = tmp_path / "jobs" / "log.jsonl"

    def run(args, cwd=None):
        if args[:2] == ["api", "-X"]:
            raise AssertionError("PATCH should not be sent")
        if "--jq" in args:
            return 0, json.dumps({"delete_branch_on_merge": False, "admin": True, "owner": "mkspwr12"}), ""
        return 0, "", ""

    rec = tr.ensure_slug("mkspwr12/plumerize", apply=True, run=run, log_path=str(log))
    assert rec["decision"] == "skipped"
    assert "owner" in rec["reason"]


def test_admin_false_skipped(tmp_path):
    log = tmp_path / "jobs" / "log.jsonl"

    def run(args, cwd=None):
        if args[:2] == ["api", "-X"]:
            raise AssertionError("PATCH should not be sent")
        if "--jq" in args:
            return 0, json.dumps({"delete_branch_on_merge": False, "admin": False, "owner": "jaingxyz"}), ""
        return 0, "", ""

    rec = tr.ensure_slug("jaingxyz/plumerize", apply=True, run=run, log_path=str(log))
    assert rec["decision"] == "skipped"
    assert "admin" in rec["reason"]


def test_gh_error_skips(tmp_path):
    log = tmp_path / "jobs" / "log.jsonl"

    def run(args, cwd=None):
        return 1, "", "not authenticated"

    rec = tr.ensure_slug("jaingxyz/plumerize", apply=True, run=run, log_path=str(log))
    assert rec["decision"] == "skipped"
    assert "rc=1" in rec["reason"]


def test_bad_json_skips(tmp_path):
    log = tmp_path / "jobs" / "log.jsonl"

    def run(args, cwd=None):
        return 0, "not json", ""

    rec = tr.ensure_slug("jaingxyz/plumerize", apply=True, run=run, log_path=str(log))
    assert rec["decision"] == "skipped"


def test_dry_run_no_patch(tmp_path):
    log = tmp_path / "jobs" / "log.jsonl"

    def run(args, cwd=None):
        if args[:2] == ["api", "-X"]:
            raise AssertionError("PATCH must not be sent in dry-run")
        if "--jq" in args:
            return 0, json.dumps({"delete_branch_on_merge": False, "admin": True, "owner": "jaingxyz"}), ""
        return 0, "", ""

    rec = tr.ensure_slug("jaingxyz/plumerize", apply=False, run=run, log_path=str(log))
    assert rec["decision"] == "would_change"


def test_no_gh_call_mentions_visibility_or_private(tmp_path):
    cfg = write_config(tmp_path)
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    (tasks / "c1.md").write_text("Repo: plumerize.\n")
    run, calls = recording_run({"delete_branch_on_merge": False, "admin": True, "owner": "jaingxyz"})

    tr.ensure_target_repo_settings(str(tmp_path / "jobs"), str(tasks), cfg, run=run)
    tr.main(["ensure", "--config", str(cfg), "--jobs-dir", str(tmp_path / "jobs"), "--apply"], run=run)
    assert any(c[:2] == ["api", "-X"] for c in calls)
    for args in calls:
        joined = " ".join(args).lower()
        assert "visibility" not in joined
        assert "private" not in joined


def test_cli_exits_zero_on_gh_error(tmp_path, capsys):
    cfg = write_config(tmp_path)

    def run(args, cwd=None):
        return 4, "", "gh: not authenticated"

    rc = tr.main(["ensure", "--config", str(cfg), "--jobs-dir", str(tmp_path / "jobs"), "--apply"], run=run)
    assert rc == 0
    recs = [json.loads(l) for l in (tmp_path / "jobs" / "target-repo-settings.jsonl").read_text().splitlines()]
    assert recs and all(r["decision"] == "skipped" for r in recs)


def test_cli_exits_zero_on_bad_json_and_missing_gh(tmp_path):
    cfg = write_config(tmp_path)

    def bad_json(args, cwd=None):
        return 0, "<html>", ""

    def missing(args, cwd=None):
        raise FileNotFoundError("gh")

    assert tr.main(["ensure", "--default", "--config", str(cfg), "--jobs-dir", str(tmp_path / "j")],
                   run=bad_json) == 0
    assert tr.main(["ensure", "--slug", "jaingxyz/plumerize", "--apply", "--config", str(cfg),
                    "--jobs-dir", str(tmp_path / "j")], run=missing) == 0
    assert tr.default_run(["/nonexistent-gh-binary-for-test"])[0] == 127


def test_cli_slug_and_default_are_exclusive(tmp_path):
    import pytest
    with pytest.raises(SystemExit):
        tr.main(["ensure", "--slug", "jaingxyz/plumerize", "--default"], run=recording_run({})[0])


def test_weekly_collects_and_dedupes(tmp_path):
    cfg = write_config(tmp_path)
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    (tasks / "c1.md").write_text("Repo: plumerize.\n")
    (tasks / "c2.md").write_text("Repo: jaingxyz/plumerize.\n")
    (tasks / "c3.md").write_text("Repo: not-a-target.\n")
    (tasks / "c4.md").write_text("Repo: mkspwr12/plumerize.\n")
    log = tmp_path / "jobs" / "log.jsonl"
    slugs = tr.collect_slugs(cfg, str(tasks), log_path=str(log))
    assert "jaingxyz/plumerize" in slugs
    assert slugs.count("jaingxyz/plumerize") == 1
    assert "jaingxyz/local-llm-software-factory" in slugs
    assert sorted(slugs) == ["jaingxyz/local-llm-software-factory", "jaingxyz/plumerize"]
    recs = [json.loads(l) for l in log.read_text().splitlines()]
    skipped = [r for r in recs if r["decision"] == "skipped" and "unresolvable" in r["reason"]]
    assert len(skipped) == 2


def test_weekly_entry_applies_and_never_raises(tmp_path):
    cfg = write_config(tmp_path)
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    (tasks / "c1.md").write_text("Repo: plumerize.\n")
    log = tmp_path / "jobs" / "target-repo-settings.jsonl"

    def run(args, cwd=None):
        if args[:2] == ["api", "-X"]:
            return 0, "{}", ""
        if "--jq" in args:
            jq = args[args.index("--jq") + 1]
            if "owner" in jq:
                return 0, json.dumps({"delete_branch_on_merge": False, "admin": True, "owner": "jaingxyz"}), ""
            return 0, json.dumps(True), ""
        return 0, "", ""

    recs = tr.ensure_target_repo_settings(str(tmp_path / "jobs"), str(tasks), cfg, run=run)
    assert recs
    assert any(r["decision"] == "changed" for r in recs)


def test_default_slug_helper(tmp_path):
    cfg = write_config(tmp_path)
    assert tr.default_slug(cfg) == "jaingxyz/local-llm-software-factory"


def test_job_shell_hook_is_best_effort_and_guarded():
    """The factory-job.sh hook calls the module with --apply, guarded by || true, output to /dev/null."""
    from pathlib import Path

    repo = Path(__file__).resolve().parents[1]
    s = (repo / "ops" / "hermes" / "factory-job.sh").read_text()
    i = s.index("# factory-192: per-job target-repo-settings check")
    hook = s[i:s.index("factory_install_git", i)]
    assert "--apply" in hook and "--jobs-dir" in hook and "|| true" in hook
    assert ">/dev/null 2>&1" in hook


def test_job_hook_does_not_change_job_exit_path(tmp_path):
    """A failing settings call must not change the job's exit path (job half of parent test case 7)."""
    import subprocess
    from pathlib import Path

    repo = Path(__file__).resolve().parents[1]
    s = (repo / "ops" / "hermes" / "factory-job.sh").read_text()
    i = s.index("# factory-192: per-job target-repo-settings check")
    hook = s[i:s.index("factory_install_git", i)]
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    fake_py = fake_bin / "python"
    fake_py.write_text("#!/bin/bash\nexit 1\n")
    fake_py.chmod(0o755)
    env = {
        "HOME": str(tmp_path),
        "PATH": f"{fake_bin}:/usr/bin:/bin",
        "R": str(repo),
        "J": str(jobs),
        "PY": str(fake_py),
        "GH_REPO": "jaingxyz/plumerize",
    }
    r = subprocess.run(["bash", "-c", hook + "echo JOB-CONTINUED"], env=env, capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    assert "JOB-CONTINUED" in r.stdout


def _extract_helper(script_path):
    text = open(script_path).read()
    start = text.index("_ensure_settings(){")
    end = text.index("\n}\n", start) + len("\n}\n")
    return text[start:end]


def test_helper_fragment_stub_python_nonzero_result_unchanged(tmp_path):
    """The _ensure_settings fragment in the merge scripts must swallow a non-zero exit."""
    import subprocess
    stub = tmp_path / "py"
    stub.write_text("#!/bin/bash\nexit 3\n")
    stub.chmod(0o755)
    checked = 0
    root = Path(__file__).resolve().parents[1]
    for rel in ("ops/hermes/factory-merge-pr.sh", "ops/hermes/factory-review-merge-gate.sh"):
        script = root / rel
        if not script.exists():
            continue
        if "_ensure_settings(){" not in open(script).read():
            continue
        frag = _extract_helper(script)
        if "targets_repo_settings" not in frag:
            continue
        checked += 1
        snippet = (
            '_fr="."\nR="."\nTGT=""\nJ="' + str(tmp_path) + '"\n'
            'PY="$STUB"\n_PY="$STUB"\n'
            + frag
            + '\n_ensure_settings\n'
            + 'echo "result-ok"\n'
        )
        env = dict(os.environ, STUB=str(stub))
        out = subprocess.run(["bash", "-c", snippet], env=env, capture_output=True, text=True)
        assert out.returncode == 0, (script, out.stdout, out.stderr)
        assert "result-ok" in out.stdout
    assert checked >= 1


def test_weekly_pass_reports_each_slug(tmp_path, monkeypatch):
    import factory.maintenance.weekly as weekly
    cfg = write_config(tmp_path)
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    (tasks / "c1.md").write_text("Repo: plumerize.\n")
    jobs = tmp_path / "jobs"
    jobs.mkdir()

    import factory.targets_repo_settings as tr_mod
    monkeypatch.setattr(tr_mod, "CONFIG_PATH", cfg)

    def run(args, cwd=None):
        if args[:2] == ["api", "-X"]:
            return 0, "{}", ""
        if "--jq" in args:
            jq = args[args.index("--jq") + 1]
            if "owner" in jq:
                return 0, json.dumps({"delete_branch_on_merge": False, "admin": True, "owner": "jaingxyz"}), ""
            return 0, json.dumps(True), ""
        return 0, "", ""

    class FakeGh:
        def __call__(self, args, cwd):
            return 0, "[]", ""

    # use weekly.run_pass with a stubbed ensure to avoid real repo state
    import factory.targets_repo_settings
    monkeypatch.setattr(factory.targets_repo_settings, "ensure_target_repo_settings",
                        lambda jobs_dir, tasks_dir=None, run=None: [
                            {"slug": "jaingxyz/plumerize", "decision": "changed", "reason": "ok"},
                            {"slug": "jaingxyz/local-llm-software-factory", "decision": "already_on", "reason": "on"},
                        ])
    rep = weekly.run_pass(str(tmp_path), str(jobs), str(tasks), str(tmp_path / "inbox"),
                          apply=False, gh=FakeGh(), run=lambda cmd, cwd=None: (0, "", ""))
    lines = [l for l in rep.lines if l.startswith("target-repo-settings:")]
    assert len(lines) == 2
    assert "jaingxyz/plumerize changed" in lines[0]


def test_weekly_pass_survives_raising_runner(tmp_path, monkeypatch):
    import factory.maintenance.weekly as weekly

    import factory.targets_repo_settings
    def boom(jobs_dir, tasks_dir=None, run=None):
        raise RuntimeError("kaboom")
    monkeypatch.setattr(factory.targets_repo_settings, "ensure_target_repo_settings", boom)

    class FakeGh:
        def __call__(self, args, cwd):
            return 0, "[]", ""

    rep = weekly.run_pass(str(tmp_path), str(tmp_path / "jobs"), str(tmp_path / "tasks"),
                          str(tmp_path / "inbox"), apply=False, gh=FakeGh(),
                          run=lambda cmd, cwd=None: (0, "", ""))
    assert any("target-repo-settings failed" in e for e in rep.errors)
