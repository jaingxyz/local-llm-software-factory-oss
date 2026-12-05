"""Fresh-install e2e gate for the OSS export (factory/fresh_install.py).

Default tests are fixtures only: temp dirs, a fake chat/reviewer instead of the model server, stub
hermes/brew/launchctl, a local stand-in skills repo. Nothing here talks to :8000. The real check is
opt-in: FACTORY_LIVE_E2E=1 runs scripts/factory-fresh-install-check.sh against the already-running server.
"""
from __future__ import annotations

import os
import re
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import factory.export_pipeline as ep
from factory import fresh_install as fi
from tests.test_export_pipeline import _small_repo, _stub_scanners
from tests.test_factory_skills import _skills_repo, _write_lock

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "factory-fresh-install-check.sh"
NOW = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)

GOOD_APP = '''import argparse
import json
from http.server import BaseHTTPRequestHandler, HTTPServer

TODOS = []


def handle(method, path, body=b""):
    if method == "GET" and path == "/":
        return 200, "text/html", "<h1>To-do</h1><ul>" + "".join(f"<li>{t['title']}</li>" for t in TODOS) + "</ul>"
    if method == "GET" and path == "/about":
        return 200, "text/html", "<h1>About</h1>"
    if method == "GET" and path == "/api/todos":
        return 200, "application/json", json.dumps(TODOS)
    if method == "POST" and path == "/api/todos":
        item = {"title": json.loads(body or b"{}").get("title", "")}
        TODOS.append(item)
        return 201, "application/json", json.dumps(item)
    return 404, "text/plain", "not found"


class H(BaseHTTPRequestHandler):
    def _go(self, method):
        n = int(self.headers.get("Content-Length") or 0)
        status, ctype, text = handle(method, self.path, self.rfile.read(n) if n else b"")
        data = text.encode()
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self._go("GET")

    def do_POST(self):
        self._go("POST")

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--port", type=int, required=True)
    HTTPServer(("127.0.0.1", p.parse_args().port), H).serve_forever()
'''
GOOD_TESTS = '''import app


def test_home():
    assert app.handle("GET", "/")[0] == 200 and "To-do" in app.handle("GET", "/")[2]


def test_about():
    assert app.handle("GET", "/about")[0] == 200


def test_add_and_list():
    assert app.handle("POST", "/api/todos", b'{"title": "x"}')[0] == 201
    assert "x" in app.handle("GET", "/api/todos")[2]


def test_404():
    assert app.handle("GET", "/nope")[0] == 404
'''


def _blocks(files: dict) -> str:
    return "".join(f"=== FILE: {p} ===\n{b}=== END ===\n" for p, b in files.items())


def _fake_chat(build_answers):
    answers = list(build_answers)
    calls = []

    def chat(system, user, max_tokens=4096):
        calls.append(system)
        if system == fi.PLAN_SYSTEM:
            return "1. write app.py\n2. write test_app.py"
        return answers.pop(0) if len(answers) > 1 else answers[0]
    chat.calls = calls
    return chat


def _approve(spec, diff):
    return "APPROVE", "looks fine\nVERDICT: APPROVE"


# --- gate record ------------------------------------------------------------------------------------------
def test_gate_pass_only_for_the_exact_tree_within_seven_days(tmp_path):
    rec = tmp_path / "r.json"
    fi.record_result(rec, "aaa", "pass", NOW - timedelta(days=6, hours=23))
    assert fi.gate_status(rec, "aaa", NOW) == "pass"
    assert fi.gate_status(rec, "bbb", NOW) == "unknown"
    assert fi.gate_status(rec, "aaa", NOW + timedelta(days=1)) == "unknown"  # now older than 7 days


def test_gate_latest_result_wins_and_fail_is_reported(tmp_path):
    rec = tmp_path / "r.json"
    fi.record_result(rec, "aaa", "pass", NOW - timedelta(days=2))
    fi.record_result(rec, "aaa", "fail", NOW - timedelta(days=1))
    assert fi.gate_status(rec, "aaa", NOW) == "fail"
    fi.record_result(rec, "aaa", "pass", NOW)
    assert fi.gate_status(rec, "aaa", NOW) == "pass"


def test_gate_unreadable_record_is_unknown_and_bad_result_refused(tmp_path):
    rec = tmp_path / "r.json"
    rec.write_text("not json")
    assert fi.gate_status(rec, "aaa", NOW) == "unknown"
    with pytest.raises(ValueError):
        fi.record_result(rec, "aaa", "maybe", NOW)


# --- the export pipeline honours the gate -------------------------------------------------------------------
@pytest.fixture
def record(tmp_path, monkeypatch):
    path = tmp_path / "record.json"
    monkeypatch.setenv(fi.RECORD_ENV, str(path))
    return path


def _export(src, out, *extra):
    return ep.main(["export", "--repo", str(src), "--out", str(out), *extra])


def test_tree_hash_is_stable_across_exports(tmp_path, monkeypatch, record):
    src = _small_repo(tmp_path)
    _stub_scanners(monkeypatch)
    assert _export(src, tmp_path / "a") == 0 and _export(src, tmp_path / "b") == 0
    assert fi.tree_hash(tmp_path / "a" / "repo") == fi.tree_hash(tmp_path / "b" / "repo")


def test_recorded_failure_makes_the_export_unsuccessful(tmp_path, monkeypatch, record, capsys):
    src = _small_repo(tmp_path)
    _stub_scanners(monkeypatch)
    assert _export(src, tmp_path / "out") == 0
    fi.record_result(record, fi.tree_hash(tmp_path / "out" / "repo"), "fail", datetime.now(timezone.utc))
    assert _export(src, tmp_path / "out") == 1
    assert "export UNSUCCESSFUL" in capsys.readouterr().err
    assert "fresh-install result: fail (FAILED" in (tmp_path / "out" / "leak-report.md").read_text()


def test_explicit_fail_refuses_the_export(tmp_path, monkeypatch, record):
    src = _small_repo(tmp_path)
    _stub_scanners(monkeypatch)
    assert _export(src, tmp_path / "out", "--fresh-install-result", "fail") == 1
    assert not (tmp_path / "out" / "repo").exists()


def test_only_a_recorded_recent_pass_is_publication_ready(tmp_path, monkeypatch, record, capsys):
    src = _small_repo(tmp_path)
    _stub_scanners(monkeypatch)
    assert _export(src, tmp_path / "out") == 0
    assert "NOT publication-ready" in capsys.readouterr().err
    tree = fi.tree_hash(tmp_path / "out" / "repo")
    fi.record_result(record, tree, "pass", datetime.now(timezone.utc) - timedelta(days=8))  # stale
    assert _export(src, tmp_path / "out") == 0
    assert "NOT publication-ready" in capsys.readouterr().err
    fi.record_result(record, tree, "pass", datetime.now(timezone.utc))
    assert _export(src, tmp_path / "out") == 0
    assert "NOT publication-ready" not in capsys.readouterr().err
    report = (tmp_path / "out" / "leak-report.md").read_text()
    assert f"exported tree hash: {tree}" in report and "fresh-install result: pass" in report


def test_manual_pass_flag_no_longer_exists():
    with pytest.raises(SystemExit):
        ep.build_parser().parse_args(["export", "--fresh-install-result", "pass"])


def test_push_path_requires_a_recorded_pass(tmp_path, monkeypatch, record, capsys):
    src = _small_repo(tmp_path)
    _stub_scanners(monkeypatch)
    pushed = []
    monkeypatch.setattr(ep, "_push", lambda: pushed.append(1) or 2)
    assert _export(src, tmp_path / "none", "--push") == 1  # no artifact at all
    assert _export(src, tmp_path / "out") == 0
    fi.record_result(record, fi.tree_hash(tmp_path / "out" / "repo"), "fail", datetime.now(timezone.utc))
    assert _export(src, tmp_path / "out", "--push") == 1
    assert "push refused: the fresh-install e2e gate is 'fail'" in capsys.readouterr().err
    assert pushed == []
    fi.record_result(record, fi.tree_hash(tmp_path / "out" / "repo"), "pass", datetime.now(timezone.utc))
    assert _export(src, tmp_path / "out", "--push") == 2  # gate passed; the sign-off refusal still applies
    assert pushed == [1]


# --- isolated install ---------------------------------------------------------------------------------------
def test_clean_tree_has_no_private_config(tmp_path):
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "repos.yaml").write_text("class_p:\n  repos: []\n  paths: []\nvisibility:\n  x: 1\n")
    (tmp_path / "README.md").write_text("hi\n")
    assert fi.check_isolated(tmp_path) == []


@pytest.mark.parametrize("plant,expect", [
    (lambda t: (t / ".env").write_text("TOKEN=x\n"), "env file"),
    (lambda t: (t / "ops" / ".env.local").write_text("x\n"), "env file"),
    (lambda t: (t / "config" / "frontier-cli.local.yaml").write_text("x: 1\n"), "local (host) config"),
    (lambda t: (t / ".hermes").mkdir(), "Hermes home directory"),
    (lambda t: (t / "link").symlink_to("/etc"), "symlink out of the tree"),
    (lambda t: (t / "config" / "repos.yaml").write_text("class_p:\n  repos:\n    - me/private\nvisibility:\n"),
     "class-P"),
])
def test_private_config_in_the_isolated_install_is_refused(tmp_path, plant, expect):
    (tmp_path / "config").mkdir()
    (tmp_path / "ops").mkdir()
    plant(tmp_path)
    assert any(expect in p for p in fi.check_isolated(tmp_path))


def test_clean_env_carries_no_host_secrets(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "secret")
    monkeypatch.setenv("GH_TOKEN", "secret")
    env = fi.clean_env(tmp_path)
    assert "secret" not in env.values() and env["HOME"] == str(tmp_path)


def _install(tmp_path, lock):
    home = tmp_path / "isohome"
    res = fi.install_isolated(REPO, home, skills_lock=lock, timeout=300)
    return home, res


def test_isolated_install_installs_skills_from_a_local_stand_in(tmp_path):
    repo, sha = _skills_repo(tmp_path)
    home, res = _install(tmp_path, _write_lock(tmp_path / "lock", f"file://{repo}", sha))
    assert res.returncode == 0, res.stdout + res.stderr
    assert "factory skills: installed" in res.stdout
    assert (home / ".hermes" / "skills-factory" / "factory-hub" / "SKILL.md").is_file()


def test_isolated_install_survives_an_unreachable_skills_repo(tmp_path):
    lock = _write_lock(tmp_path / "lock", f"file://{tmp_path / 'missing-repo'}", "0" * 40)
    home, res = _install(tmp_path, lock)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "factory skills: NOT installed" in res.stdout
    assert not (home / ".hermes" / "skills-factory").exists()


@pytest.mark.skipif(os.environ.get("FACTORY_NETWORK_TESTS") != "1", reason="network: FACTORY_NETWORK_TESTS=1")
def test_isolated_install_fetches_the_real_pinned_skills(tmp_path):
    _, res = _install(tmp_path, REPO / "config" / "factory-skills.lock")
    assert res.returncode == 0 and "factory skills: installed" in res.stdout


# --- the to-do app job ----------------------------------------------------------------------------------------
def test_parse_files_accepts_only_the_app_files():
    text = _blocks({"app.py": "```python\nx = 1\n```\n", "../evil.py": "boom\n", "setup.py": "no\n"})
    assert fi.parse_files(text) == {"app.py": "x = 1\n"}


def test_app_job_plans_builds_reviews_merges_and_passes(tmp_path):
    chat = _fake_chat([_blocks({"app.py": GOOD_APP, "test_app.py": GOOD_TESTS})])
    ok, detail = fi.app_job(tmp_path, chat, _approve, log=lambda m: None)
    assert ok, detail
    assert "app tests passed" in detail and "GET / and /about answered 200" in detail
    app = tmp_path / "app"
    log = subprocess.run(["git", "log", "--format=%s", "main"], cwd=app, capture_output=True, text=True).stdout
    assert "merge card/todo-app" in log
    assert (tmp_path / "plan.md").read_text().startswith("1.")
    assert chat.calls[0] == fi.PLAN_SYSTEM


def test_app_job_fixes_failing_tests_in_a_later_round(tmp_path):
    bad = _blocks({"app.py": GOOD_APP, "test_app.py": "def test_x():\n    assert False\n"})
    chat = _fake_chat([bad, _blocks({"app.py": GOOD_APP, "test_app.py": GOOD_TESTS})])
    ok, detail = fi.app_job(tmp_path, chat, _approve, log=lambda m: None)
    assert ok, detail


def test_app_job_fails_when_tests_never_pass(tmp_path):
    bad = _blocks({"app.py": GOOD_APP, "test_app.py": "def test_x():\n    assert False\n"})
    ok, detail = fi.app_job(tmp_path, _fake_chat([bad]), _approve, rounds=2, log=lambda m: None)
    assert not ok and "not merged after 2 round(s)" in detail


def test_app_job_does_not_merge_without_review_approval(tmp_path):
    chat = _fake_chat([_blocks({"app.py": GOOD_APP, "test_app.py": GOOD_TESTS})])
    ok, detail = fi.app_job(tmp_path, chat, lambda s, d: ("CHANGES_REQUESTED", "VERDICT: CHANGES REQUESTED"),
                            rounds=2, log=lambda m: None)
    assert not ok and "reviewer asked for changes" in detail
    log = subprocess.run(["git", "log", "--format=%s", "main"], cwd=tmp_path / "app", capture_output=True, text=True)
    assert "merge" not in log.stdout


def test_app_job_merges_when_review_has_no_verdict(tmp_path):
    """A missing VERDICT line is inconclusive, not a change request (OSS sync 4 Dec 2026)."""
    chat = _fake_chat([_blocks({"app.py": GOOD_APP, "test_app.py": GOOD_TESTS})])
    logs = []
    ramble = (
        "12. Server: no graceful handling of other methods — do_GET/do_POST only; other methods g"
    )
    ok, detail = fi.app_job(tmp_path, chat, lambda s, d: ("none", ramble), log=logs.append)
    assert ok, detail
    assert "app tests passed" in detail and "GET / and /about answered 200" in detail
    log = subprocess.run(["git", "log", "--format=%s", "main"], cwd=tmp_path / "app",
                         capture_output=True, text=True).stdout
    assert "merge card/todo-app" in log
    assert any("inconclusive" in m for m in logs)


def test_app_job_retries_when_the_reviewer_errors(tmp_path):
    chat = _fake_chat([_blocks({"app.py": GOOD_APP, "test_app.py": GOOD_TESTS})])
    ok, detail = fi.app_job(
        tmp_path, chat, lambda s, d: ("ERROR", "HTTPError: HTTP Error 503: Service Unavailable"),
        rounds=2, log=lambda m: None,
    )
    assert not ok and "reviewer failed" in detail
    log = subprocess.run(["git", "log", "--format=%s", "main"], cwd=tmp_path / "app",
                         capture_output=True, text=True)
    assert "merge" not in log.stdout


def test_app_job_fails_when_the_smoke_check_fails(tmp_path):
    no_server = GOOD_APP.split('if __name__ == "__main__":')[0] + 'if __name__ == "__main__":\n    raise SystemExit(3)\n'
    chat = _fake_chat([_blocks({"app.py": no_server, "test_app.py": GOOD_TESTS})])
    ok, detail = fi.app_job(tmp_path, chat, _approve, log=lambda m: None)
    assert not ok and "app exited with 3" in detail


# --- model server invariant and opt-in live run -----------------------------------------------------------------
def test_check_never_controls_the_model_server_or_launchd():
    """The check only reads /v1/models and POSTs chat completions. No process killing, no launchctl."""
    for path in (REPO / "factory" / "fresh_install.py", SCRIPT):
        code = "\n".join(ln for ln in path.read_text().splitlines() if not ln.lstrip().startswith("#"))
        code = re.sub(r'(?s)""".*?"""', "", code)
        for word in ("pkill", "killall", "lsof", "launchctl bootout", "launchctl bootstrap", "launchctl kickstart",
                     "kill -", "os.kill", "rapid-mlx", "mlx_lm"):
            assert word not in code, f"{path.name} mentions {word!r}"


def test_run_refuses_a_non_loopback_model_endpoint(tmp_path):
    work = tmp_path / "work"
    assert fi.run(REPO, "main", work, "http://example.com:8000/v1", "m", log=lambda m: None) == 2
    assert not work.exists()


def test_script_dry_run_creates_nothing_and_contacts_no_server(tmp_path):
    env = dict(os.environ, FACTORY_MODEL_BASE="http://127.0.0.1:9/v1")
    r = subprocess.run(["bash", str(SCRIPT), "--dry-run", "--work", str(tmp_path / "w")], env=env,
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    assert "nothing was created and the model server was not contacted" in r.stdout
    assert not (tmp_path / "w").exists()


def test_script_rejects_unknown_arguments():
    r = subprocess.run(["bash", str(SCRIPT), "--bogus"], capture_output=True, text=True, timeout=60)
    assert r.returncode == 2 and "unknown argument" in r.stderr


@pytest.mark.skipif(os.environ.get("FACTORY_LIVE_E2E") != "1",
                    reason="live: FACTORY_LIVE_E2E=1 uses the already-running model server on :8000")
def test_live_fresh_install_e2e(tmp_path):
    r = subprocess.run(["bash", str(SCRIPT), "--work", str(tmp_path / "w")], capture_output=True, text=True,
                       timeout=4 * 3600)
    assert r.returncode == 0, r.stdout[-4000:] + r.stderr[-2000:]
    assert "PASS: fresh-install e2e" in r.stdout
