"""Scope reminder in every coding prompt, and one local retry after a scope-denied empty round."""
import importlib.util
import re
from pathlib import Path

from factory.runner import coder_fallback, scope_reminder
from factory.runner.agy_probe import ProbeResult

REPO = Path(__file__).resolve().parents[1]
EMPTY = "failed empty round engine=hermes rc=0"


def _env(tmp_path, data_class="O", denials=205, allow="hermes, claude, agy", engine_line="Engine: hermes (fallback: claude)."):
    d = {n: tmp_path / n for n in ("tasks", "jobs", "scripts", "learn", "flags")}
    for p in d.values():
        p.mkdir()
    (d["tasks"] / "factory-demo.md").write_text(
        f"# factory-demo\nData class: {data_class}. Engine allowlist: {allow}. "
        f"Reviewer: claude. Base: main. Round cap: 3.\n{engine_line}\nDepends: none.\n")
    (d["flags"] / "factory-flags.yaml").write_text("hermes_timeout_split: on\nengine: hermes\n")
    (d["jobs"] / "factory-demo.r1.status").write_text(EMPTY + "\n")
    (d["jobs"] / "factory-demo.r1.log").write_text(
        "ENGINE START engine=hermes\n"
        f"SCOPE DONE factory-scope:factory-demo:r1 engine=hermes rc=0 denials={denials} alerts=1\n"
        "ENGINE EXIT 0\nEMPTY ROUND: no new commits\n")
    return d


def _decide(d, status=EMPTY, rnd=1):
    return coder_fallback.decide(
        card="factory-demo", round=rnd, engine="hermes", status=status,
        jobs_dir=str(d["jobs"]), tasks_dir=str(d["tasks"]), scripts_dir=str(d["scripts"]),
        active_crons=set(), agent_running=lambda: False, probe=lambda: ProbeResult(True),
        state_dir=str(d["learn"]), flags_path=str(d["flags"] / "factory-flags.yaml"))


def test_reminder_names_worktree_and_forbidden_places():
    t = scope_reminder.reminder("/wt/x")
    assert "/wt/x" in t
    for s in ("~/Library", "~/.hermes outside the repo", "other repositories", "~/.bashrc"):
        assert s in t
    assert "WARNING" not in t
    strong = scope_reminder.reminder("/wt/x", strong=True, prev_round=1, denials=205)
    assert "WARNING" in strong and "205" in strong and "r1" in strong


def test_round_denials_parses_log_and_defaults_to_zero(tmp_path):
    d = _env(tmp_path, denials=120)
    assert scope_reminder.round_denials(str(d["jobs"]), "factory-demo", 1) == 120
    assert scope_reminder.round_denials(str(d["jobs"]), "factory-demo", 2) == 0
    assert scope_reminder.round_denials(None, "factory-demo", 1) == 0


def test_cli_is_strong_only_after_a_denied_round(tmp_path, capsys, monkeypatch):
    d = _env(tmp_path, denials=50)
    monkeypatch.delenv(scope_reminder.THRESHOLD_ENV, raising=False)
    scope_reminder.main(["--worktree", "/wt", "--card", "factory-demo", "--round", "2", "--jobs-dir", str(d["jobs"])])
    assert "WARNING" in capsys.readouterr().out
    scope_reminder.main(["--worktree", "/wt", "--card", "factory-demo", "--round", "1", "--jobs-dir", str(d["jobs"])])
    out = capsys.readouterr().out
    assert "SCOPE" in out and "WARNING" not in out


def test_threshold_env_override(monkeypatch):
    monkeypatch.setenv(scope_reminder.THRESHOLD_ENV, "5")
    assert scope_reminder.threshold() == 5
    monkeypatch.setenv(scope_reminder.THRESHOLD_ENV, "junk")
    assert scope_reminder.threshold() == scope_reminder.DEFAULT_THRESHOLD


def test_scope_denied_empty_round_retries_locally_even_for_class_p(tmp_path):
    d = _env(tmp_path, data_class="P")
    dec = _decide(d)
    assert (dec.action, dec.to_engine) == ("queue", "hermes")
    assert dec.scope_retry and dec.scope_denials == 205
    assert "scope denials" in dec.reason


def test_few_denials_keep_the_old_cloud_fallback(tmp_path):
    d = _env(tmp_path, denials=3)
    dec = _decide(d)
    assert not dec.scope_retry
    assert dec.to_engine in ("agy", "claude")


def test_scope_retry_is_once_per_card(tmp_path):
    d = _env(tmp_path)
    (d["jobs"] / "factory-demo.r2.note").write_text(f"{scope_reminder.RETRY_MARK}: r1 had 205 refused reads\n")
    dec = _decide(d)
    assert not dec.scope_retry


def test_non_empty_failure_does_not_trigger_scope_retry(tmp_path):
    d = _env(tmp_path)
    dec = _decide(d, status="aborted stalled engine=hermes")
    assert not dec.scope_retry


def test_scope_retry_respects_engine_allowlist(tmp_path):
    d = _env(tmp_path, allow="claude, agy")
    dec = _decide(d)
    assert dec.action != "queue" or dec.to_engine != "hermes"


def test_queue_note_carries_the_retry_mark(tmp_path):
    d = _env(tmp_path)
    dec = _decide(d)
    calls = []
    ok = coder_fallback.queue(dec, str(d["jobs"]), str(d["scripts"]),
                              runner=lambda cmd: calls.append(cmd) or type("R", (), {"returncode": 0})())
    assert ok and calls
    note = (d["jobs"] / "factory-demo.r2.note").read_text()
    assert scope_reminder.RETRY_MARK in note and "205" in note
    assert scope_reminder.scope_retry_used(str(d["jobs"]), "factory-demo")


def test_factory_job_puts_reminder_in_the_prompt():
    sh = (REPO / "ops/hermes/factory-job.sh").read_text()
    assert "factory.runner.scope_reminder" in sh
    assert re.search(r'\{ \[ -n "\$SREM" \] && \{ echo "\$SREM"; echo; \};', sh)
    assert '[ -n "$SREM" ] && { echo; echo "$SREM"; }; } > "$P"' in sh


def _requests_module():
    spec = importlib.util.spec_from_file_location("factory_requests_t", REPO / "ops/hermes/factory-requests.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_interactive_agy_does_not_make_the_factory_busy(monkeypatch, tmp_path):
    # Import after pointing path init at a temp tree. Import-time makedirs on the
    # live ~/.hermes/handoffs/requests/processed dir fails under the job sandbox
    # (exist_ok cannot confirm the path is a directory).
    monkeypatch.setenv("FACTORY_HERMES_HOME", str(tmp_path / "hermes"))
    monkeypatch.setenv("FACTORY_REPO", str(tmp_path / "repo"))
    (tmp_path / "hermes").mkdir()
    (tmp_path / "repo").mkdir()
    mod = _requests_module()
    monkeypatch.setattr(mod, "J", str(tmp_path), raising=False)
    monkeypatch.setattr(mod, "H", str(tmp_path), raising=False)
    (tmp_path / "cron").mkdir()
    (tmp_path / "cron" / "jobs.json").write_text('{"jobs": []}')
    monkeypatch.setattr(mod, "ps", lambda: ["agy", "/usr/bin/login -pf me"])
    assert mod.busy_reason() == ""
    monkeypatch.setattr(mod, "ps", lambda: ["agy -p do-something --mode accept-edits"])
    assert mod.busy_reason() == "local engine running"
    monkeypatch.setattr(mod, "ps", lambda: ["$HOME/.local/bin/agy -p x"])
    assert mod.busy_reason() == "local engine running"


def test_reminder_carries_the_naming_rule_without_the_name():
    t = scope_reminder.reminder("/wt/x")
    assert "factory-56b" in t and "factory/external_names.py" in t
    assert "test_no_personal_agent_names.py" in t
    assert ("gar" + "vis") not in t.lower()
