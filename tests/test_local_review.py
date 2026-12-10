"""factory-121: local-advisory review for local-only installs.

Fake HTTP endpoint on loopback (no real model, no network): the request carries no tools,
loops are cut, the verdict is parsed or ``none``, the job wires it in only when no frontier CLI
is configured or installed, and the merge gate holds on ``review_route=local-advisory``.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from factory.runner import frontier_cli as fc
from factory.runner import local_review as lr

REPO = Path(__file__).resolve().parents[1]
JOB_SH = REPO / "ops" / "hermes" / "factory-job.sh"
JOB_VERDICT_GREP = r"^[*_ #]*VERDICT[*_ ]*:?[*_ ]*(APPROVE|CHANGES REQUESTED)"


# --- fake OpenAI-style endpoint ----------------------------------------------------------------
class FakeServer:
    def __init__(self, answer: str = "Looks fine.\nVERDICT: APPROVE\n", status: int = 200):
        self.answer, self.status, self.requests = answer, status, []
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):  # quiet
                pass

            def do_GET(self):
                self.send_response(404)
                self.end_headers()

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                outer.requests.append({"path": self.path, "body": json.loads(self.rfile.read(n) or b"{}")})
                data = json.dumps({"choices": [{"message": {"role": "assistant", "content": outer.answer}}]})
                self.send_response(outer.status)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(data.encode())

        self.httpd = HTTPServer(("127.0.0.1", 0), H)
        self.base_url = f"http://127.0.0.1:{self.httpd.server_address[1]}/v1"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def server():
    s = FakeServer()
    yield s
    s.close()


# --- request: no tools, temperature 0, bounded --------------------------------------------------
def test_request_has_no_tools_and_is_bounded(server):
    r = lr.review("spec text", "diff --git a/x b/x\n", base_url=server.base_url, model="m", max_tokens=321)
    assert r.error == "" and r.advisory_verdict == "APPROVE"
    (req,) = server.requests
    assert req["path"] == "/v1/chat/completions"
    body = req["body"]
    for k in lr.TOOL_KEYS:
        assert k not in body
    assert body["temperature"] == 0 and body["max_tokens"] == 321 and body["stream"] is False
    assert [m["role"] for m in body["messages"]] == ["system", "user"]
    assert "spec text" in body["messages"][1]["content"] and "diff --git" in body["messages"][1]["content"]


def test_build_request_never_carries_tools():
    body = lr.build_request("m", "s", "d")
    assert not set(lr.TOOL_KEYS) & set(body)


def test_post_refuses_tools_and_non_loopback(server):
    with pytest.raises(ValueError):
        lr.post_completion(server.base_url, {**lr.build_request("m", "s", "d"), "tools": []})
    with pytest.raises(ValueError):
        lr.post_completion("https://api.example.com/v1", lr.build_request("m", "s", "d"))
    assert server.requests == []
    r = lr.review("s", "d", base_url="http://10.0.0.5:8000/v1", model="m")
    assert r.error and r.advisory_verdict == "none"


def test_model_id_from_env_when_not_given(server, monkeypatch):
    monkeypatch.setenv("FACTORY_MODEL_ID", "small-4b")
    lr.review("s", "d", base_url=server.base_url)
    assert server.requests[-1]["body"]["model"] == "small-4b"


def test_think_block_is_dropped(server):
    server.answer = "<think>VERDICT: APPROVE</think>\nreal review\nVERDICT: CHANGES REQUESTED\n"
    r = lr.review("s", "d", base_url=server.base_url, model="m")
    assert r.advisory_verdict == "CHANGES_REQUESTED" and "<think>" not in r.text


def test_endpoint_down_is_an_error_not_a_crash():
    s = FakeServer()
    url = s.base_url
    s.close()
    r = lr.review("s", "d", base_url=url, model="m")
    assert r.error and r.text == "" and r.advisory_verdict == "none"


# --- repetition guard --------------------------------------------------------------------------
def test_loop_of_one_line_is_cut():
    text = "Summary\n1. MAJOR null check missing x.py:3\n" + "- the value can be None\n" * 50 + "VERDICT: APPROVE\n"
    out, cut = lr.repetition_guard(text)
    assert cut and out.count("the value can be None") == 1 and "VERDICT" not in out
    assert lr.parse_verdict(out) == "none"


def test_loop_of_a_block_is_cut():
    block = "1. MAJOR foo.py:1 bug\n2. MINOR bar.py:2 nit\n\n"
    out, cut = lr.repetition_guard("Summary\n" + block * 20)
    assert cut and out.count("foo.py:1") == 1


def test_no_loop_is_untouched():
    text = "Summary\n\n1. MAJOR a.py:1\n2. MINOR b.py:2\n\nVERDICT: CHANGES REQUESTED\n"
    assert lr.repetition_guard(text) == (text, False)


def test_looping_model_end_to_end(server):
    server.answer = "Found a bug in x.py:3 (None not handled).\n" + "I need to check the null case.\n" * 200
    r = lr.review("s", "d", base_url=server.base_url, model="m")
    assert r.truncated and r.advisory_verdict == "none" and r.text.count("null case") == 1


# --- verdict ----------------------------------------------------------------------------------
@pytest.mark.parametrize("text,want", [
    ("x\nVERDICT: APPROVE", "APPROVE"),
    ("x\n**VERDICT:** CHANGES REQUESTED\n", "CHANGES_REQUESTED"),
    ("## Verdict: approve\n", "APPROVE"),
    ("VERDICT: APPROVE\nmore\nVERDICT: CHANGES REQUESTED\n", "CHANGES_REQUESTED"),
    ("I would approve this.\n", "none"),
    ("The final line should say VERDICT: APPROVE\n", "none"),  # not at line start (same as the job's grep)
    ("", "none"),
])
def test_parse_verdict(text, want):
    assert lr.parse_verdict(text) == want


def test_saved_review_has_no_job_readable_verdict():
    r = lr.Review(text="ok\nVERDICT: APPROVE\n", advisory_verdict="APPROVE", model="m")
    md = lr.render(r, "c", 1)
    assert not re.search(JOB_VERDICT_GREP, md, re.I | re.M)
    assert "ADVISORY VERDICT (local, not merge-authorizing): APPROVE" in md
    assert "review_route=local-advisory" in md and "not merge-authorizing" in md


# --- CLI --------------------------------------------------------------------------------------
def _cli(args, env_extra=None, cwd=None):
    env = {**os.environ, "PYTHONPATH": str(REPO), **(env_extra or {})}
    return subprocess.run([sys.executable, "-m", "factory.runner.local_review", *args], env=env,
                          capture_output=True, text=True, timeout=60, cwd=cwd or str(REPO))


def test_cli_review_writes_file_and_prints_token(server, tmp_path):
    spec = tmp_path / "c.md"
    spec.write_text("# c\nDo the thing.\n")
    diff = tmp_path / "d.diff"
    diff.write_text("diff --git a/x b/x\n+print(1)\n")
    out = tmp_path / "c.r1.review.md"
    p = _cli(["review", "--card", "c", "--round", "1", "--spec-file", str(spec), "--diff-file", str(diff),
              "--out", str(out), "--model", "m"], {lr.ENV_BASE_URL: server.base_url})
    assert p.returncode == 0, p.stderr
    assert p.stdout.strip().startswith("advisory_verdict=APPROVE truncated=0")
    assert "ADVISORY VERDICT" in out.read_text()
    assert "Do the thing." in server.requests[0]["body"]["messages"][1]["content"]


def test_cli_review_endpoint_down_rc1_and_file_says_why(tmp_path):
    s = FakeServer()
    url = s.base_url
    s.close()
    spec = tmp_path / "c.md"
    spec.write_text("x")
    out = tmp_path / "o.md"
    p = _cli(["review", "--card", "c", "--round", "2", "--spec-file", str(spec), "--out", str(out),
              "--model", "m", "--base-url", url])
    assert p.returncode == 1
    assert "advisory_verdict=none" in p.stdout
    assert "No advisory review:" in out.read_text()


def test_branch_diff_reads_git(tmp_path):
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t"}
    g = lambda *a: subprocess.run(["git", "-C", str(tmp_path), *a], env=env, check=True,  # noqa: E731
                                  capture_output=True, text=True).stdout.strip()
    g("init", "-q", "-b", "main")
    (tmp_path / "a.txt").write_text("one\n")
    g("add", ".")
    g("commit", "-qm", "base")
    base = g("rev-parse", "HEAD")
    (tmp_path / "a.txt").write_text("two\n")
    g("commit", "-qam", "change")
    d = lr.branch_diff(str(tmp_path), base)
    assert "-one" in d and "+two" in d
    assert lr.branch_diff(str(tmp_path), "no-such-ref") == ""


# --- when it runs ------------------------------------------------------------------------------
def _no_cli_env(monkeypatch, tmp_path):
    empty = tmp_path / "emptybin"
    empty.mkdir(exist_ok=True)
    monkeypatch.setenv("PATH", str(empty))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


def test_local_only_when_nothing_configured_or_installed(monkeypatch, tmp_path):
    _no_cli_env(monkeypatch, tmp_path)
    ok, why = lr.is_local_only(fc.Selection(), home=str(tmp_path / "home"))
    assert ok, why


def test_not_local_only_when_cli_configured(monkeypatch, tmp_path):
    _no_cli_env(monkeypatch, tmp_path)
    ok, why = lr.is_local_only(fc.Selection(review=["claude"]), home=str(tmp_path / "home"))
    assert not ok and "configured" in why


def test_not_local_only_when_claude_installed_without_config(monkeypatch, tmp_path):
    # e.g. the reference host: Claude reviews today without a frontier-cli.local.yaml
    _no_cli_env(monkeypatch, tmp_path)
    b = tmp_path / "emptybin" / "claude"
    b.write_text("#!/bin/sh\nexit 0\n")
    b.chmod(0o755)
    ok, why = lr.is_local_only(fc.Selection(), home=str(tmp_path / "home"))
    assert not ok and "claude" in why


def test_cli_is_local_only_reads_config(tmp_path):
    cfg = tmp_path / "f.yaml"
    cfg.write_text("coding: none\nreview: none\n")
    empty = tmp_path / "bin"
    empty.mkdir()
    env = {fc.CONFIG_ENV: str(cfg), "PATH": str(empty), "HOME": str(tmp_path)}
    assert _cli(["is-local-only"], env).returncode == 0
    cfg.write_text("coding: none\nreview: [claude]\n")
    assert _cli(["is-local-only"], env).returncode == 1


# --- factory-job.sh wiring ---------------------------------------------------------------------
def _review_block() -> str:
    s = JOB_SH.read_text()
    return s[s.index("log_reviewer_fallback() {"):s.index('echo "REVIEW route=$route')]


def _run_job_review(tmp_path, server, cfg_text="coding: none\nreview: none\n", with_claude=False, py=None):
    home = tmp_path / "home"
    jobs = home / ".hermes" / "handoffs" / "jobs"
    tasks = home / ".hermes" / "handoffs" / "tasks"
    jobs.mkdir(parents=True)
    tasks.mkdir(parents=True)
    (tasks / "c.md").write_text("# c\nData class: O\nAdd a function.\n")
    fake_bin = tmp_path / "fbin"
    fake_bin.mkdir()
    calls = tmp_path / "calls.log"
    if with_claude:
        (fake_bin / "claude").write_text(f'#!/bin/bash\necho claude >> "{calls}"\necho "VERDICT: APPROVE"\n')
        (fake_bin / "claude").chmod(0o755)
    hermes = fake_bin / "hermes"
    hermes.write_text(f'#!/bin/bash\necho "hermes $*" >> "{calls}"\n')
    hermes.chmod(0o755)
    cfg = tmp_path / "frontier.yaml"
    cfg.write_text(cfg_text)
    runner = tmp_path / "run.sh"
    runner.write_text(f"""#!/bin/bash
set -u
T="{tasks}"; J="{jobs}"; S="$J/c.r1"; out="$S.review.md"; card=c; round=1; PROMPT="READ-ONLY review"
ALLOW=""; DENY=""; PY="{py or sys.executable}"; WT="{tmp_path / 'no-wt'}"; base=deadbeef
rep() {{ echo "REP: $*"; }}
{_review_block()}
echo "FINAL_REVIEWER=$REVIEWER"; echo "FINAL_VERDICT=${{v:-none}}"; echo "FINAL_ROUTE=$route"; echo "LOCAL_ADV=$LOCAL_ADV"
""")
    env = {"HOME": str(home), "PATH": f"{fake_bin}:/usr/bin:/bin", "PYTHONPATH": str(REPO),
           fc.CONFIG_ENV: str(cfg), lr.ENV_BASE_URL: server.base_url, "FACTORY_MODEL_ID": "small-4b",
           "FACTORY_LEARN_STATE_DIR": str(tmp_path / "learn")}
    res = subprocess.run(["bash", str(runner)], env=env, capture_output=True, text=True, timeout=120)
    return res, jobs / "c.r1.review.md", (calls.read_text() if calls.exists() else "")


def test_job_runs_local_advisory_when_local_only(tmp_path, server):
    server.answer = "Summary.\n1. MAJOR x.py:1 no null check\nVERDICT: CHANGES REQUESTED\n"
    res, rev, calls = _run_job_review(tmp_path, server)
    assert res.returncode == 0, res.stderr
    assert "FINAL_ROUTE=local-advisory" in res.stdout
    assert "FINAL_VERDICT=none" in res.stdout          # never a real verdict
    assert "LOCAL_ADV=CHANGES_REQUESTED" in res.stdout
    assert "FINAL_REVIEWER=local-advisory" in res.stdout
    assert calls == ""                                  # no claude, agy or hermes call
    assert len(server.requests) == 1 and "tools" not in server.requests[0]["body"]
    assert "ADVISORY VERDICT (local, not merge-authorizing): CHANGES REQUESTED" in rev.read_text()


def test_job_local_advisory_without_verdict_or_endpoint(tmp_path, server):
    server.answer = "I keep going\n" * 30
    res, _, _ = _run_job_review(tmp_path, server)
    assert "LOCAL_ADV=none" in res.stdout and "FINAL_ROUTE=local-advisory" in res.stdout


def test_job_keeps_claude_path_when_claude_installed(tmp_path, server):
    res, _, calls = _run_job_review(tmp_path, server, with_claude=True)
    assert "FINAL_ROUTE=hermes-cron-claude-native" in res.stdout
    assert "LOCAL_ADV=\n" in res.stdout and server.requests == [] and "claude" in calls


def test_job_keeps_claude_path_when_cli_configured(tmp_path, server):
    res, _, _ = _run_job_review(tmp_path, server, cfg_text="coding: none\nreview: [claude]\n")
    assert "FINAL_ROUTE=local-advisory" not in res.stdout and server.requests == []


def test_job_status_and_outcome_branch():
    s = JOB_SH.read_text()
    assert "${LOCAL_ADV:+ local_advisory=$LOCAL_ADV hold=merge-reviewer-required}\" > \"$S.status\"" in s
    # the local-advisory hold comes before (so instead of) queueing a fix round
    assert s.index('elif [ -n "$LOCAL_ADV" ]; then rep needs-action') < \
        s.index('elif [ "$mode" = build ] && [ $round -lt 4 ] && {')


def test_reviews_never_use_hermes_chat():
    block = "\n".join(ln for ln in _review_block().splitlines() if not ln.lstrip().startswith("#"))
    assert not re.search(r"\bhermes\s+(chat|-z)\b", block)
    src = Path(lr.__file__).read_text()
    code = src.split('"""', 2)[2]  # skip the module docstring, which explains why
    assert "hermes" not in code.replace("ops/hermes", "")


# --- merge gate holds on local-advisory --------------------------------------------------------
@pytest.mark.parametrize("line", [
    # exactly what factory-job.sh writes
    "done engine=hermes tests=0 guest=skip review_route=local-advisory verdict=none "
    + "local_advisory=APPROVE hold=merge-reviewer-required",
    # even if a verdict=APPROVE ever got recorded with this route
    "done engine=hermes tests=0 guest=skip review_route=local-advisory verdict=APPROVE",
])
def test_review_merge_gate_holds_on_local_advisory(tmp_path, line):
    from tests.test_factory_71_merge_gate import _home, _run_gate, _status
    home = _home(tmp_path)
    _status(home, 1, line)
    r = _run_gate(home)
    assert r.returncode == 10, r.stdout
    assert not (home / "merge-pr-calls.log").exists()


def test_merge_pr_refuses_local_advisory(tmp_path):
    from tests.test_factory_71_merge_gate import _gh_calls, _home, _jobs, _repo, _run_merge
    home = _home(tmp_path)
    _repo(home, "def test_pr():\n    assert True\n")
    (_jobs(home) / "factory-71-test.r1.status").write_text(
        "done engine=hermes tests=0 guest=skip review_route=local-advisory verdict=APPROVE\n")
    (_jobs(home) / "factory-71-test.r1.review.md").write_text("VERDICT: APPROVE\n")
    r = _run_merge(home)
    assert r.returncode != 0
    assert "pr merge" not in _gh_calls(home)


# --- r3-f1: status readers never take the advisory token for the round's verdict ----------------
LOCAL_STATUS = ("done engine=hermes tests=0 guest=skip review_route=local-advisory verdict=none "
                "local_advisory={adv} hold=merge-reviewer-required")


def test_job_status_token_does_not_end_in_verdict():
    s = JOB_SH.read_text()
    status_line = next(ln for ln in s.splitlines() if ln.startswith('echo "done engine=') and '$S.status' in ln)
    assert "_verdict=" not in status_line and "local_advisory=$LOCAL_ADV" in status_line


@pytest.mark.parametrize("adv", ["APPROVE", "CHANGES_REQUESTED", "none"])
@pytest.mark.parametrize("token", ["local_advisory", "advisory_verdict"])  # old token too: anchored parsers
def test_kanban_card_state_local_advisory_is_blocked(tmp_path, adv, token):
    from factory.kanban.cards import derive_card_state
    tasks, jobs = tmp_path / "tasks", tmp_path / "jobs"
    tasks.mkdir()
    jobs.mkdir()
    (jobs / "c.r1.status").write_text(LOCAL_STATUS.format(adv=adv).replace("local_advisory=", f"{token}="))
    st, desc, rn, _ = derive_card_state("c", str(tasks), str(jobs), set())
    assert st == "blocked" and rn == 1
    assert "approved" not in desc and "fix round" not in desc.replace("no fix round", "")


@pytest.mark.parametrize("line,want", [
    ("done engine=hermes tests=0 review_route=x verdict=none advisory_verdict=APPROVE", ""),
    ("done engine=hermes tests=0 review_route=x verdict=none agy_advisory=APPROVE", ""),
    ("done engine=hermes tests=0 review_route=x verdict=CHANGES_REQUESTED", "CHANGES_REQUESTED"),
    ("done engine=hermes tests=0 review_route=x verdict=APPROVE", "APPROVE"),
])
def test_kanban_verdict_parse_is_token_anchored(tmp_path, line, want):
    from factory.kanban.cards import derive_card_state
    tasks, jobs = tmp_path / "tasks", tmp_path / "jobs"
    tasks.mkdir()
    jobs.mkdir()
    (jobs / "c.r1.status").write_text(line)
    st, desc, _, _ = derive_card_state("c", str(tasks), str(jobs), set())
    if want == "APPROVE":
        assert st == "approved"
    else:
        assert st != "approved" and f"verdict={want or 'none'} " in desc


def test_card_memory_and_history_ignore_advisory_token(tmp_path):
    from factory.learn import card_memory
    (tmp_path / "c.r1.status").write_text(LOCAL_STATUS.format(adv="APPROVE").replace(
        "local_advisory=", "advisory_verdict="))
    (tmp_path / "c.r1.review.md").write_text(lr.render(lr.Review(
        text="ok\nVERDICT: APPROVE\n", advisory_verdict="APPROVE", model="m"), "c", 1))
    rounds, _ = card_memory._parse_offline_jobs(str(tmp_path), "c")
    assert rounds[0].verdict != "APPROVE" and rounds[0].reviewer == "local-advisory"
    import re as _re
    from factory.learn import history
    src = Path(history.__file__).read_text()
    assert r'(?<!\w)verdict=([A-Z_ ]+)' in src
    assert not _re.search(r"(?<!\w)verdict=([A-Z_ ]+)", "verdict=none advisory_verdict=APPROVE")


def test_factory_requests_round_kind_ignores_advisory_token(tmp_path, monkeypatch):
    import importlib.util
    monkeypatch.setenv("FACTORY_HERMES_HOME", str(tmp_path / "hermes"))  # the import creates dirs: keep them in tmp
    monkeypatch.setenv("FACTORY_REPO", str(tmp_path / "repo"))
    spec = importlib.util.spec_from_file_location("factory_requests_t121", REPO / "ops" / "hermes" / "factory-requests.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    assert m.round_kind("done tests=0 verdict=none advisory_verdict=APPROVE") == "broken"
    assert m.round_kind("done tests=0 verdict=none advisory_verdict=CHANGES_REQUESTED") == "broken"
    assert m.round_kind(LOCAL_STATUS.format(adv="APPROVE")) == "other"
    assert m.round_kind("done tests=0 review_route=x verdict=APPROVE") == "approve"
    assert m.round_kind("done tests=0 review_route=x verdict=CHANGES_REQUESTED") == "changes"


# --- r3-f2: a crashed local_review still leaves a review file --------------------------------------
def test_job_writes_review_file_when_local_review_crashes(tmp_path, server):
    # $PY wrapper: `-m factory.runner.local_review review` crashes before writing --out; is-local-only works
    py = tmp_path / "py"
    py.write_text(f'#!/bin/bash\nif [ "$3" = review ]; then echo "ImportError: boom" >&2; exit 1; fi\n'
                  f'exec "{sys.executable}" "$@"\n')
    py.chmod(0o755)
    res, rev, calls = _run_job_review(tmp_path, server, py=str(py))
    assert "FINAL_ROUTE=local-advisory" in res.stdout and "LOCAL_ADV=none" in res.stdout, res.stdout + res.stderr
    assert rev.exists() and "local advisory review failed" in rev.read_text()
    assert calls == "" and server.requests == []
