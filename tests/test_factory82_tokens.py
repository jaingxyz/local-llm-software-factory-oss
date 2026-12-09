"""factory-82: Claude/agy usage rows, tokens view aggregation + backfill, installers.

Fixtures only: tmp dirs, a fake launchctl/hermes, no network, no launchd.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from factory.metrics import cloud_usage as cu
from factory.metrics import token_ledger as tl
from factory.metrics import tokens_view as tv

REPO = Path(__file__).resolve().parent.parent
PROXY_INSTALL = REPO / "ops" / "hermes" / "install-token-proxy.sh"
PLUGIN_INSTALL = REPO / "ops" / "hermes" / "install-factory-metrics-plugin.sh"
CARD = "factory-82-metrics-live-tokens"

CLAUDE_JSON = {
    "type": "result", "subtype": "success", "is_error": False, "duration_ms": 61234,
    "num_turns": 12, "result": "Summary...\nSECRET-COMPLETION-TEXT\nVERDICT: APPROVE",
    "session_id": "abc", "total_cost_usd": 1.2345,
    "usage": {"input_tokens": 812, "output_tokens": 9031, "cache_read_input_tokens": 1203311,
              "cache_creation_input_tokens": 40211},
    "modelUsage": {"claude-haiku-x": {"outputTokens": 10}, "claude-opus-x": {"outputTokens": 9021}},
}


def _ledger_rows(state: Path) -> list[dict]:
    p = state / tl.LEDGER_FILENAME
    return [json.loads(l) for l in p.read_text().splitlines() if l.strip()] if p.exists() else []


# --------------------------------------------------------------------------- ledger writer: claude / agy

def test_claude_entry_from_cli_json():
    e = cu.claude_entry(json.dumps(CLAUDE_JSON), CARD, 3, "reviewer")
    assert (e.engine, e.card, e.round, e.role, e.model_host) == ("claude", CARD, 3, "reviewer", "cloud")
    assert (e.prompt_tokens, e.completion_tokens) == (812, 9031)
    assert (e.cache_read_tokens, e.cache_creation_tokens) == (1203311, 40211)
    assert e.tokens_source == "claude_json" and e.cost_usd == 1.2345 and e.wall_s == 61.234
    assert e.model == "claude-opus-x"
    assert not e.is_local


def test_claude_entry_never_estimates_on_garbage():
    for raw in ("", "You've hit your monthly spend limit", '{"type": "result", "result": "x"}'):
        e = cu.claude_entry(raw, CARD, 1, "builder", wall_s=3.0)
        assert e.tokens_source == "missing"
        assert e.prompt_tokens is None and e.completion_tokens is None and e.cache_read_tokens is None
        assert e.wall_s == 3.0


def test_claude_json_with_log_noise_and_stream_array():
    noisy = "warning: something\n" + json.dumps(CLAUDE_JSON) + "\n"
    assert cu.claude_entry(noisy, CARD, 1, "builder").prompt_tokens == 812
    arr = json.dumps([{"type": "system"}, CLAUDE_JSON])
    assert cu.claude_entry(arr, CARD, 1, "builder").completion_tokens == 9031


def test_claude_cli_writes_text_and_row_without_completion_text(tmp_path: Path):
    state = Path(os.environ["FACTORY_METRICS_STATE_DIR"])
    j, err, txt = tmp_path / "r.json", tmp_path / "r.err", tmp_path / "r.txt"
    j.write_text(json.dumps(CLAUDE_JSON))
    err.write_text("")
    rc = cu.main(["claude", "--json", str(j), "--stderr", str(err), "--text-out", str(txt),
                  "--card", CARD, "--round", "4", "--role", "reviewer", "--wall-s", "70"])
    assert rc == 0
    assert txt.read_text().endswith("VERDICT: APPROVE\n")
    rows = _ledger_rows(state)
    assert len(rows) == 1
    r = rows[0]
    assert (r["engine"], r["card"], r["round"], r["role"]) == ("claude", CARD, 4, "reviewer")
    assert r["prompt_tokens"] == 812 and r["wall_s"] == 70.0 and r["model_host"] == "cloud"
    raw = (state / tl.LEDGER_FILENAME).read_text()
    assert "SECRET-COMPLETION-TEXT" not in raw and "VERDICT" not in raw


def test_claude_cli_non_json_copies_raw_text(tmp_path: Path):
    state = Path(os.environ["FACTORY_METRICS_STATE_DIR"])
    j, err, txt = tmp_path / "r.json", tmp_path / "r.err", tmp_path / "r.txt"
    j.write_text("Error: invalid api key\n")
    err.write_text("Rate limit exceeded: quota 429\n")
    assert cu.main(["claude", "--json", str(j), "--stderr", str(err), "--text-out", str(txt),
                    "--card", CARD, "--round", "1", "--role", "reviewer"]) == 0
    assert "invalid api key" in txt.read_text() and "quota 429" in txt.read_text()
    assert _ledger_rows(state)[0]["tokens_source"] == "missing"


def test_agy_rows_missing_unless_usage_reported(tmp_path: Path):
    e = cu.agy_entry("plain review text\nVERDICT: APPROVE\n", CARD, 2, "reviewer", 12.0)
    assert e.engine == "agy" and e.tokens_source == "missing" and e.prompt_tokens is None and e.wall_s == 12.0
    out = "\n".join([json.dumps({"type": "message", "text": "hi"}),
                     json.dumps({"type": "result", "usageMetadata": {"promptTokenCount": 100,
                                                                     "candidatesTokenCount": 20,
                                                                     "cachedContentTokenCount": 5}}),
                     json.dumps({"usage": {"input_tokens": 1, "output_tokens": 2}})])
    e = cu.agy_entry(out, CARD, 2, "builder")
    assert (e.prompt_tokens, e.completion_tokens, e.cache_read_tokens) == (101, 22, 5)
    assert e.tokens_source == "agy_json" and e.model_host == "cloud"


def test_record_never_raises(tmp_path: Path):
    bad = tmp_path / "file-not-dir"
    bad.write_text("x")
    assert cu.record(cu.agy_entry("", CARD, 1, "builder"), str(bad / "ledger.jsonl")) is False


def test_ledger_roundtrip_keeps_new_fields_and_old_rows_still_read(tmp_path: Path):
    p = tmp_path / "l.jsonl"
    led = tl.TokenLedger(str(p))
    led.append(cu.claude_entry(json.dumps(CLAUDE_JSON), CARD, 1, "builder"))
    with open(p, "a") as f:  # a factory-59 proxy row (no factory-82 fields)
        f.write(json.dumps({"schema": 1, "engine": "strands", "card": CARD, "round": 1,
                            "prompt_tokens": 10, "completion_tokens": 2, "tokens_source": "usage"}) + "\n")
    rows = list(tl.iter_rows(str(p)))
    assert rows[0].cache_read_tokens == 1203311 and rows[0].role == "builder" and not rows[0].is_local
    assert rows[1].is_local and rows[1].role is None and rows[1].cache_read_tokens is None
    s = tl.summarize(rows)
    assert s.totals.calls_missing_tokens == 0  # claude_json is a real usage source


def test_scope_records_claude_builder_usage(capsys):
    from factory.runner.scope import record_claude_usage
    state = Path(os.environ["FACTORY_METRICS_STATE_DIR"])
    record_claude_usage(SimpleNamespace(card=CARD, round=2), json.dumps(CLAUDE_JSON), 99.5, out=sys.stdout)
    r = _ledger_rows(state)[0]
    assert (r["engine"], r["role"], r["round"], r["wall_s"]) == ("claude", "builder", 2, 99.5)
    assert "TOKENS engine=claude role=builder" in capsys.readouterr().out
    # a broken spec is swallowed, never raised
    record_claude_usage(None, "{}", 1.0, out=sys.stdout)


# --------------------------------------------------------------------------- tokens view

STRANDS_LOG = """=== Sat Nov 21 20:22:53 PST 2026 card={card} engine=strands round={n} mode=build
ENGINE START engine=strands
Session complete: {{"kind": "session", "tool_calls": 62, "error": null, "input_tokens": 1000, "output_tokens": 50}}
Session complete: {{'kind': 'session', 'tool_calls': 3, 'error': None, 'input_tokens': 200, 'output_tokens': 7}}
E         Session complete: {{"input_tokens": 999999, "output_tokens": 1}}
ENGINE EXIT 0
"""


def _write_jobs(jobs: Path) -> None:
    jobs.mkdir(parents=True, exist_ok=True)
    (jobs / f"{CARD}.r1.log").write_text(STRANDS_LOG.format(card=CARD, n=1))
    (jobs / f"{CARD}.r2.log").write_text(STRANDS_LOG.format(card=CARD, n=2))
    (jobs / f"{CARD}.r3.claude.json").write_text(json.dumps(CLAUDE_JSON))
    (jobs / "other-card.r1.log").write_text("=== x card=other-card engine=claude round=1 mode=build\n")
    (jobs / f"{CARD}.r1.tests.log").write_text('Session complete: {"input_tokens": 5}\n')


def test_parse_round_log_sums_sessions_and_ignores_indented_lines():
    p = tv.parse_round_log(STRANDS_LOG.format(card=CARD, n=1))
    assert p == {"engine": "strands", "input": 1200, "output": 57, "sessions": 2}
    assert tv.parse_round_log("=== x engine=claude round=1 mode=build\nSession complete: {}\n") is None


def test_backfill_entries_are_labelled_and_cached(tmp_path: Path):
    jobs = tmp_path / "jobs"
    _write_jobs(jobs)
    cache: dict = {}
    rows = tv.backfill_entries(str(jobs), cache)
    assert all(e.backfilled for e in rows)
    keys = sorted((e.round, e.engine, e.tokens_source) for e in rows)
    assert keys == [(1, "strands", "strands_log"), (2, "strands", "strands_log"), (3, "claude", "claude_json")]
    assert len(cache["files"]) == 4  # .tests.log is never a round log
    (jobs / f"{CARD}.r2.log").unlink()
    assert len(tv.backfill_entries(str(jobs), cache)) == 2 and len(cache["files"]) == 3


def test_live_rows_win_over_backfill_for_same_round(tmp_path: Path):
    jobs = tmp_path / "jobs"
    _write_jobs(jobs)
    live = [tl.LedgerEntry(engine="strands", card=CARD, round=1, prompt_tokens=10, completion_tokens=1)]
    merged = tv.merge_rows(live, tv.backfill_entries(str(jobs)))
    r1 = [e for e in merged if e.round == 1]
    assert len(r1) == 1 and not r1[0].backfilled and r1[0].prompt_tokens == 10
    assert any(e.round == 2 and e.backfilled for e in merged)


def test_tokens_view_aggregation_and_efficiency():
    other = "factory-99-other"
    rows = [
        tl.LedgerEntry(engine="strands", card=CARD, round=1, prompt_tokens=1000, completion_tokens=100),
        tl.LedgerEntry(engine="strands", card=CARD, round=1, prompt_tokens=500, completion_tokens=0),
        tl.LedgerEntry(engine="claude", card=CARD, round=1, role="reviewer", model_host="cloud",
                       prompt_tokens=10, completion_tokens=90, cache_read_tokens=300, tokens_source="claude_json"),
        tl.LedgerEntry(engine="claude", card=CARD, round=2, role="builder", model_host="cloud",
                       prompt_tokens=100, completion_tokens=400, cache_creation_tokens=500),
        tl.LedgerEntry(engine="agy", card=CARD, round=2, role="reviewer", model_host="cloud"),  # missing
        tl.LedgerEntry(engine="strands", card=other, round=1, prompt_tokens=2000, completion_tokens=0,
                       backfilled=True, tokens_source="strands_log"),
        tl.LedgerEntry(engine="hermes", prompt_tokens=7, completion_tokens=3),  # untagged chat
    ]
    rounds = [{"card": CARD, "round": 1, "verdict": "CHANGES REQUESTED", "engine": "strands"},
              {"card": CARD, "round": 2, "verdict": "APPROVE", "engine": "claude"},
              {"card": other, "round": 1, "verdict": "APPROVE", "engine": "strands"},
              {"card": other, "round": 2, "verdict": None, "engine": "strands"}]
    cards = [{"card": CARD, "state": "merged", "time_to_merge_h": 2.0},
             {"card": other, "state": "merged", "time_to_merge_h": 5.0}]
    v = tv.build(rows, rounds, cards, serve_tokens=1234)

    assert v["by_class"]["local"]["total"] == 1600 + 2000 + 10
    assert v["by_class"]["claude"]["total"] == 400 + 1000
    assert v["by_class"]["agy"]["missing_calls"] == 1 and v["by_class"]["agy"]["total"] == 0
    assert v["by_role"]["reviewer"]["calls"] == 2 and v["by_role"]["builder"]["total"] == 1600 + 1000 + 2000
    assert v["by_role"]["hermes"]["total"] == 10

    r1 = next(r for r in v["rounds"] if r["card"] == CARD and r["round"] == 1)
    assert (r1["local_tokens"], r1["claude_tokens"], r1["agy_tokens"]) == (1600, 400, 0)
    assert (r1["builder_tokens"], r1["reviewer_tokens"], r1["total"]) == (1600, 400, 2000)
    assert r1["verdict"] == "CHANGES REQUESTED" and r1["backfilled"] is False and r1["local_share"] == 0.8
    assert r1["coverage"] == "full"
    r2 = next(r for r in v["rounds"] if r["card"] == CARD and r["round"] == 2)
    assert r2["claude_tokens"] == 1000 and r2["missing_calls"] == 1 and r2["builder_engine"] == "claude"
    # factory-92: agy ran with no usage => unknown (None), not 0; the round is partial and has no local share
    assert r2["agy_tokens"] is None and r2["coverage"] == "partial" and r2["unknown_classes"] == ["agy"]
    assert r2["local_share"] is None
    o2 = next(r for r in v["rounds"] if r["card"] == other and r["round"] == 2)
    assert o2["coverage"] == "unknown" and o2["total"] is None and o2["local_tokens"] is None

    c = next(c for c in v["cards"] if c["card"] == CARD)
    assert (c["total"], c["local_tokens"], c["claude_tokens"], c["rounds_with_tokens"]) == (3000, 1600, 1400, 2)
    assert c["approved_rounds"] == 1 and c["state"] == "merged"
    assert (c["partial_rounds"], c["unknown_rounds"], c["complete"], c["local_share"]) == (1, 0, False, 0.8)
    o = next(c for c in v["cards"] if c["card"] == other)
    assert o["backfilled"] is True and o["unknown_rounds"] == 1 and o["complete"] is False

    ef = v["efficiency"]
    # both merged cards have a partial/unknown round => excluded from per-card/round efficiency
    assert ef["tokens_per_merged_card"] is None and ef["merged_cards_incomplete"] == 2
    assert ef["tokens_per_approved_round"] is None
    assert ef["approval_rate"] == round(2 / 3, 4) and ef["reviewed_rounds"] == 3
    assert ef["median_hours_to_merge"] == 3.5
    # local share over full rounds only (CARD r1 + other r1), not over unknown/partial ones
    assert ef["local_share_of_tokens"] == round(3600 / 4000, 4) and ef["local_share_rounds"] == 2
    assert v["coverage"] == {"rounds": 4, "full": 2, "partial": 1, "unknown": 1, "with_data": 3, "not_run": 0}
    assert v["untagged"]["calls"] == 1
    assert v["rounds_without_tokens"] == 1
    details = " ".join(g["detail"] for g in v["gaps"])
    assert "without a card" in details and "not estimated" in details and "serve.log" in details
    assert "no token data" in details


def test_tokens_view_empty_is_labelled_not_zero():
    v = tv.build([], [], [])
    assert v["efficiency"]["tokens_per_merged_card"] is None
    assert v["efficiency"]["local_share_of_tokens"] is None
    assert {g["detail"] for g in v["gaps"]} >= {f"no {c} token rows yet (ledger or backfill)" for c in tv.CLASSES}


def test_collector_snapshot_includes_tokens_view(tmp_path: Path):
    from factory.metrics import collector as col
    jobs, state = tmp_path / "jobs", tmp_path / "state"
    _write_jobs(jobs)
    (jobs / f"{CARD}.r1.prompt").write_text("p")
    (jobs / f"{CARD}.r1.status").write_text(
        "done engine=strands tests=0 review_route=hermes-cron-claude-native verdict=APPROVE\n")
    state.mkdir()
    tl.TokenLedger(str(state / tl.LEDGER_FILENAME)).append(cu.claude_entry(json.dumps(CLAUDE_JSON), CARD, 1, "reviewer"))
    src = col.Sources(jobs_dir=str(jobs), tasks_dir=str(tmp_path / "tasks"), kanban_db=str(tmp_path / "k.db"),
                      repo_dir=str(tmp_path), serve_log=str(tmp_path / "serve.log"),
                      bench_glob=str(tmp_path / "none-*.jsonl"), health_log=None, state_dir=str(state))
    snap = col.refresh(src, runner=lambda cmd: SimpleNamespace(returncode=1, stdout="", stderr=""), now=1.8e9)
    v = snap["tokens"]["view"]
    assert v["ledger_rows"] == 1 and v["backfilled_rows"] == 3
    r1 = next(r for r in v["rounds"] if r["round"] == 1)
    assert r1["local_tokens"] == 1257 and r1["claude_tokens"] > 0 and r1["verdict"] == "APPROVE"
    assert json.loads((state / "metrics" / "factory-metrics.json").read_text())["tokens"]["view"]["rounds"]
    assert any(g["source"] == "tokens" for g in snap["gaps"])


def test_dashboard_bundle_renders_tokens_view():
    js = (REPO / "ops" / "hermes" / "plugins" / "factory-metrics" / "dashboard" / "dist" / "index.js").read_text()
    for needle in ("function TokensView", "(data.tokens || {}).view", "Tokens / merged card",
                   "Local share of tokens", "(backfilled)"):
        assert needle in js


# --------------------------------------------------------------------------- installers

def _md5_tree(root: Path) -> dict[str, str]:
    return {str(p.relative_to(root)): hashlib.md5(p.read_bytes()).hexdigest()
            for p in sorted(root.rglob("*")) if p.is_file() and p.name != ".factory-metrics-installed"}


def test_plugin_installer_is_idempotent(tmp_path: Path):
    log = tmp_path / "hermes.log"
    fake = tmp_path / "hermes"
    fake.write_text(f'#!/bin/bash\necho "$@" >> "{log}"\n')
    fake.chmod(0o755)
    env = {"PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path / "home"), "HERMES_HOME": str(tmp_path / "hh"),
           "FACTORY_PYTHON": sys.executable, "FACTORY_METRICS_STATE_DIR": str(tmp_path / "state"),
           "HERMES_BIN": str(fake)}
    run = lambda: subprocess.run(["bash", str(PLUGIN_INSTALL), "install", "--no-refresh"], capture_output=True,
                                 text=True, env=env, timeout=60)
    r1 = run()
    assert r1.returncode == 0, r1.stderr
    dest = tmp_path / "hh" / "plugins" / "factory-metrics"
    first = _md5_tree(dest)
    (dest / "dashboard" / "stale.js").write_text("old")  # left over from an older version
    r2 = run()
    assert r2.returncode == 0, r2.stderr
    assert _md5_tree(dest) == first
    assert log.read_text().splitlines() == ["plugins enable factory-metrics"] * 2


def _proxy_env(tmp_path: Path, **extra: str) -> dict[str, str]:
    calls = tmp_path / "launchctl.log"
    state_file = tmp_path / "launchctl.loaded"
    fake = tmp_path / "bin" / "launchctl"
    fake.parent.mkdir(exist_ok=True)
    fake.write_text(f"""#!/bin/bash
echo "$@" >> "{calls}"
case "$1" in
  print) [ -f "{state_file}" ] ;;
  bootstrap) touch "{state_file}" ;;
  bootout) rm -f "{state_file}" ;;
esac
""")
    fake.chmod(0o755)
    env = {"PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path / "home"), "HERMES_HOME": str(tmp_path / "hh"),
           "LAUNCH_AGENTS_DIR": str(tmp_path / "LaunchAgents"), "LAUNCHCTL": str(fake),
           "FACTORY_PYTHON": sys.executable, "FACTORY_METRICS_STATE_DIR": str(tmp_path / "state"),
           "FACTORY_PROXY_PORT": "18999"}
    env.update(extra)
    return env


def _proxy(env: dict[str, str], *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", str(PROXY_INSTALL), *args], capture_output=True, text=True, env=env, timeout=60)


def test_proxy_launchagent_install_is_idempotent_and_backs_up(tmp_path: Path):
    import plistlib
    env = _proxy_env(tmp_path)
    calls = tmp_path / "launchctl.log"
    r = _proxy(env, "install")
    assert r.returncode == 0, r.stderr
    plist = tmp_path / "LaunchAgents" / "com.example.factory-token-proxy.plist"
    doc = plistlib.loads(plist.read_bytes())
    args = doc["ProgramArguments"]
    assert args[:3] == [sys.executable, "-m", "factory.metrics.proxy"]
    assert args[args.index("--host") + 1] == "127.0.0.1" and args[args.index("--port") + 1] == "18999"
    assert args[args.index("--upstream") + 1] == "http://127.0.0.1:8000"
    assert doc["KeepAlive"] is True and doc["RunAtLoad"] is True
    assert doc["StandardErrorPath"] == str(tmp_path / "hh" / "logs" / "factory-token-proxy.err.log")
    assert doc["EnvironmentVariables"]["FACTORY_METRICS_STATE_DIR"] == str(tmp_path / "state")
    verbs = [l.split()[0] for l in calls.read_text().splitlines()]
    assert verbs.count("bootstrap") == 1 and "bootout" not in verbs

    before = plist.read_bytes()
    r = _proxy(env, "install")
    assert r.returncode == 0 and "unchanged" in r.stdout and "already loaded" in r.stdout
    assert plist.read_bytes() == before
    assert "bootout" not in calls.read_text() and calls.read_text().count("bootstrap") == 1
    assert not (tmp_path / "hh" / "backups").exists()

    r = _proxy(_proxy_env(tmp_path, FACTORY_PROXY_PORT="18998"), "install")
    assert r.returncode == 0, r.stderr
    backups = list((tmp_path / "hh" / "backups").glob("com.example.factory-token-proxy.plist.bak-*"))
    assert len(backups) == 1 and backups[0].read_bytes() == before
    assert calls.read_text().count("bootout") == 1 and calls.read_text().count("bootstrap") == 2

    r = _proxy(env, "uninstall")
    assert r.returncode == 0 and not plist.exists()
    assert list((tmp_path / "hh" / "backups").glob("*.removed-*"))


def test_proxy_installer_refuses_non_loopback_upstream(tmp_path: Path):
    r = _proxy(_proxy_env(tmp_path, FACTORY_PROXY_UPSTREAM="http://10.0.0.5:8000"), "install", "--no-load")
    assert r.returncode != 0 and "not loopback" in r.stderr
    assert not (tmp_path / "LaunchAgents").exists()


def test_proxy_status_reports_down(tmp_path: Path):
    r = _proxy(_proxy_env(tmp_path), "status")
    assert r.returncode == 0
    assert "not installed" in r.stdout and "NOT listening" in r.stdout


# --------------------------------------------------------------------------- job wiring

def test_job_script_wires_ledger_and_cloud_usage():
    s = (REPO / "ops" / "hermes" / "factory-job.sh").read_text()
    assert 'FACTORY_METRICS_STATE_DIR="${FACTORY_METRICS_STATE_DIR:-$R/state}"' in s
    assert 'FACTORY_TOKEN_PROXY_URL="${FACTORY_TOKEN_PROXY_URL-http://127.0.0.1:18000/v1}"' in s
    # token-file-first (#274): preferred path + fallback, for both auth orders (4 sites).
    assert s.count("--output-format json > \"$rev_out.json\"") == 4
    assert s.count("factory.metrics.cloud_usage agy") == 2
    assert "cu_text(){ local rc=$?" in s


# --------------------------------------------------------------------------- skill + docs

def test_skill_update_backs_up_first_and_is_idempotent(tmp_path: Path):
    script = REPO / "ops" / "hermes" / "apply-skill-token-ledger.py"
    base = tmp_path / "skills" / "software-factory" / "software-factory-ops"
    (base / "references").mkdir(parents=True)
    (base / "SKILL.md").write_text("# ops\nrules\n")
    (base / "references" / "lessons-learned.md").write_text("- old lesson\n")
    env = dict(os.environ, HERMES_HOME=str(tmp_path))
    r = subprocess.run([sys.executable, str(script), "--dry-run"], env=env, capture_output=True, text=True)
    assert r.returncode == 0 and "dry-run" in r.stdout and (base / "SKILL.md").read_text() == "# ops\nrules\n"
    r = subprocess.run([sys.executable, str(script)], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    backups = sorted(p.name for p in (tmp_path / "backups").iterdir())
    assert len(backups) == 2 and all("bak-before-factory82-token-ledger" in b for b in backups)
    skill = (base / "SKILL.md").read_text()
    assert skill.startswith("# ops\nrules\n") and "## Token ledger and metrics tab (factory-82)" in skill
    assert "TOKEN PROXY DOWN" in skill
    assert (base / "references" / "lessons-learned.md").read_text().startswith("- old lesson\n- [2026-11-22]")
    r = subprocess.run([sys.executable, str(script)], env=env, capture_output=True, text=True)
    assert "already has" in r.stdout and (base / "SKILL.md").read_text() == skill


def test_docs_cover_factory82():
    tok = (REPO / "docs" / "token-ledger.md").read_text()
    for needle in ("install-token-proxy.sh install", "TOKEN PROXY DOWN", "/tag/hermes/-/-/v1",
                   "tokens_source", "cache_read_tokens", "backfilled", "never estimated"):
        assert needle in tok, needle
    dash = (REPO / "docs" / "factory-metrics-dashboard.md").read_text()
    for needle in ("factory-82", "install-token-proxy.sh", "(backfilled)", "tokens_view.py"):
        assert needle in dash, needle
