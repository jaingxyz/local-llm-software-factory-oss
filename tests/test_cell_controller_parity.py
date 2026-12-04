"""42d: divergence report, Python/Rust slot-decision parity, Rust RSS benchmark.

Everything runs in tmp scratch roots; the real repo's state/ and
config/factory-flags.yaml are never read or written.  The Rust binary is
built once per session into a target dir outside the repo.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

import pytest

from factory.kanban import divergence_report as dr
from factory.kanban import shadow_hook

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MANIFEST = os.path.join(REPO, "controller", "Cargo.toml")
RSS_LIMIT_BYTES = 50 * 1024 * 1024

needs_cargo = pytest.mark.skipif(shutil.which("cargo") is None, reason="cargo not available")


@pytest.fixture(scope="session")
def controller_bin():
    assert os.path.exists(MANIFEST), "controller/Cargo.toml missing (42c not merged?)"
    from factory.kanban.controller_parity import target_dir
    target = target_dir(REPO)
    env = dict(os.environ, CARGO_TARGET_DIR=target)
    proc = subprocess.run(
        ["cargo", "build", "--release", "--quiet", "--manifest-path", MANIFEST],
        env=env, capture_output=True, text=True, timeout=600,
    )
    assert proc.returncode == 0, proc.stderr
    return os.path.join(target, "release", "factory-cell-controller")


def _scratch(tmp_path, controller="rust-shadow"):
    (tmp_path / "config").mkdir()
    (tmp_path / "state" / "tasks").mkdir(parents=True)
    flags = tmp_path / "config" / "factory-flags.yaml"
    flags.write_text(f"controller: {controller}\nkanban_orchestrator: on\n")
    return str(flags)


def _python_row(monkeypatch, root, flags, case):
    """Write one row through 42b's real hook, redirected to the scratch root."""
    monkeypatch.setattr(shadow_hook, "REPO_ROOT", str(root))
    shadow_hook.write_shadow_record(
        status=case["status"], reason=case["reason"], next_card=case["next_card"],
        active_crons=case["crons"], merged_cards=set(), card_ids=[], card_states={},
        eligible_cards=[], flags_path=flags, agent_running=case["agent"],
    )


def _rust_args(case):
    args = ["--status", case["status"], "--reason", case["reason"],
            "--agent-running", "true" if case["agent"] else "false"]
    if case["crons"] is not None:
        args += ["--active-crons", json.dumps(sorted(case["crons"]))]
    if case["next_card"]:
        args += ["--next-card", case["next_card"]]
    return args


def _run_rust(binary, root, args):
    proc = subprocess.run([binary, "--repo-root", str(root)] + args,
                          capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


# Shared fixtures: each is fed identically to Python and Rust.
CASES = [
    dict(crons=None, agent=False, next_card=None, status="idle", reason="no eligible card"),
    dict(crons=set(), agent=False, next_card="factory-a", status="started", reason="r"),
    dict(crons={"fj-factory-a-r1"}, agent=False, next_card="factory-a", status="started", reason="own cron"),
    dict(crons={"fj-other-r2"}, agent=False, next_card="factory-a", status="running", reason="busy"),
    dict(crons={"fj-x-r1", "fj-y-r3", "weekly-report"}, agent=False, next_card=None, status="idle", reason="r"),
    dict(crons={"fj-factory-a-r1"}, agent=True, next_card="factory-a", status="running", reason="agent"),
    dict(crons=None, agent=True, next_card="factory-b", status="running", reason="agent, no crons"),
    dict(crons={"fj-factory-ab-r1"}, agent=False, next_card="factory-a", status="running", reason="prefix"),
]


# ---------------------------------------------------------------------------
# Pure slot function (no cargo needed)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("crons,next_card,agent,expected", [
    (None, None, False, (1, 0, 1)),
    ({"fj-a-r1"}, "a", False, (1, 0, 1)),
    ({"fj-a-r1", "fj-b-r1", "cron-x"}, "a", False, (1, 1, 0)),
    ({"fj-b-r1", "fj-c-r1"}, None, False, (1, 2, -1)),
    ({"fj-a-r1"}, "a", True, (1, 1, 0)),
])
def test_compute_slots(crons, next_card, agent, expected):
    assert shadow_hook.compute_slots(crons, next_card, agent) == expected


# ---------------------------------------------------------------------------
# Report helper (no cargo needed)
# ---------------------------------------------------------------------------

def _row(tick, writer=None, **kw):
    row = {"tick_id": tick, "slots_total": 1, "slots_used": 0, "slots_free": 1,
           "next_card": "factory-a", "status": "started", "reason": "r",
           "inputs_hash": f"h{tick}"}
    row.update(kw)
    if writer:
        row["writer"] = writer
    return row


def test_report_shared_log_pairs_by_order_and_lists_divergence():
    rows = [
        _row(1), _row(2, "rust"),
        _row(3), _row(4, "rust", slots_used=1, slots_free=0, status="running"),
        _row(5),                     # python with no rust follower
        _row(6), _row(7, "rust", reason="different text only"),
        _row(8, "rust"),             # rust with no pending python
    ]
    pairs, upy, urs = dr.pair_shared(rows)
    rep = dr.build_report(pairs, upy, urs)
    assert (rep["pairs"], rep["agreed"]) == (3, 2)
    assert rep["agreement_rate"] == pytest.approx(2 / 3)
    assert (rep["unpaired_python"], rep["unpaired_rust"]) == (1, 1)
    [d] = rep["divergences"]
    assert d["python_tick_id"] == 3 and d["rust_tick_id"] == 4
    assert d["fields"] == ["slots_used", "slots_free", "status"]
    assert d["python"]["status"] == "started" and d["rust"]["status"] == "running"
    assert (d["python_inputs_hash"], d["rust_inputs_hash"]) == ("h3", "h4")
    text = dr.format_report(rep)
    assert "agreement: 66.7%" in text and "inputs_hash=h3" in text and "inputs_hash=h4" in text


def test_report_empty_log(tmp_path):
    rep = dr.build_report(*dr.pair_shared(dr.read_rows(str(tmp_path / "missing.jsonl"))))
    assert rep["pairs"] == 0 and rep["agreement_rate"] is None
    assert "agreement: n/a" in dr.format_report(rep)


def test_report_cli_separate_logs(tmp_path, capsys):
    py, rs = tmp_path / "py.jsonl", tmp_path / "rs.jsonl"
    py.write_text(json.dumps(_row(1)) + "\nnot json\n" + json.dumps(_row(2)) + "\n")
    rs.write_text(json.dumps(_row(1, "rust")) + "\n" + json.dumps(_row(2, "rust", next_card=None)) + "\n")
    assert dr.main(["--python", str(py), "--rust", str(rs), "--json"]) == 0
    rep = json.loads(capsys.readouterr().out)
    assert rep["pairs"] == 2 and rep["agreement_rate"] == 0.5
    assert rep["divergences"][0]["fields"] == ["next_card"]
    with pytest.raises(SystemExit):
        dr.main(["--python", str(py)])


def test_report_breaker_mismatch_is_shown_but_is_not_a_divergence():
    open_ = {"strands": "open"}
    closed = {"strands": "closed"}
    rows = [
        _row(1, breaker_states=closed), _row(2, "rust", breaker_states=closed),
        _row(3, breaker_states=closed), _row(4, "rust", breaker_states=open_),
    ]
    rep = dr.build_report(*dr.pair_shared(rows))
    assert rep["agreement_rate"] == 1.0 and rep["divergences"] == []
    assert rep["breaker_states"] == open_
    [m] = rep["breaker_mismatches"]
    assert (m["python_tick_id"], m["rust_tick_id"]) == (3, 4)
    assert (m["python"], m["rust"]) == (closed, open_)
    text = dr.format_report(rep)
    assert 'breaker_states: {"strands": "open"}' in text
    assert "breaker_mismatches: 1" in text


def test_report_rows_without_breaker_states_are_not_mismatches():
    rows = [_row(1), _row(2, "rust", breaker_states={"strands": "open"}),
            _row(3), _row(4, "rust")]
    rep = dr.build_report(*dr.pair_shared(rows))
    assert rep["breaker_mismatches"] == [] and rep["breaker_states"] == {}


# ---------------------------------------------------------------------------
# Python <-> Rust parity (needs cargo)
# ---------------------------------------------------------------------------

@needs_cargo
@pytest.mark.parametrize("case", CASES, ids=[f"case{i}" for i in range(len(CASES))])
def test_python_rust_slot_parity(controller_bin, tmp_path, case):
    flags = _scratch(tmp_path)
    py_slots = shadow_hook.compute_slots(case["crons"], case["next_card"], case["agent"])
    out = _run_rust(controller_bin, tmp_path, _rust_args(case) + ["--dry-run"])
    assert (out["slots_total"], out["slots_used"], out["slots_free"]) == py_slots
    assert out["next_card"] == case["next_card"]
    assert out["status"] == case["status"]


@needs_cargo
def test_shared_log_parity_and_forced_divergence(controller_bin, tmp_path, monkeypatch):
    """Both writers append to one shared log; the report pairs them."""
    flags = _scratch(tmp_path)
    for case in CASES:
        _python_row(monkeypatch, tmp_path, flags, case)
        _run_rust(controller_bin, tmp_path, _rust_args(case))
    shadow = tmp_path / "state" / "controller" / "shadow.jsonl"
    rep = dr.build_report(*dr.pair_shared(dr.read_rows(str(shadow))))
    assert rep["pairs"] == len(CASES)
    assert rep["agreement_rate"] == 1.0 and rep["divergences"] == []
    assert rep["unpaired_python"] == rep["unpaired_rust"] == 0

    # Forced divergence: Rust sees an extra busy cron the Python tick did not.
    forced = dict(CASES[1])
    _python_row(monkeypatch, tmp_path, flags, forced)
    _run_rust(controller_bin, tmp_path,
              _rust_args(dict(forced, crons={"fj-intruder-r1"})))
    rep = dr.build_report(*dr.pair_shared(dr.read_rows(str(shadow))))
    assert rep["pairs"] == len(CASES) + 1 and rep["agreed"] == len(CASES)
    [d] = rep["divergences"]
    assert d["fields"] == ["slots_used", "slots_free"]
    assert d["python"]["slots_free"] == 1 and d["rust"]["slots_free"] == 0
    assert len(d["python_inputs_hash"]) == 64 and len(d["rust_inputs_hash"]) == 64
    assert d["python_inputs_hash"] != d["rust_inputs_hash"]
    text = dr.format_report(rep)
    assert d["python_inputs_hash"] in text and d["rust_inputs_hash"] in text


@needs_cargo
def test_breaker_mirror_matches_across_writers(controller_bin, tmp_path, monkeypatch):
    """Both writers read the same store; an open breaker changes no decision."""
    flags = _scratch(tmp_path)
    fixture = os.path.join(REPO, "tests", "fixtures", "engine_health.json")
    shutil.copy(fixture, tmp_path / "state" / "engine_health.json")
    for case in CASES:
        _python_row(monkeypatch, tmp_path, flags, case)
        _run_rust(controller_bin, tmp_path, _rust_args(case))
    shadow = tmp_path / "state" / "controller" / "shadow.jsonl"
    rep = dr.build_report(*dr.pair_shared(dr.read_rows(str(shadow))))
    assert rep["pairs"] == len(CASES) and rep["agreement_rate"] == 1.0
    assert rep["breaker_mismatches"] == []
    assert rep["breaker_states"] == {
        "agy": "closed", "claude": "open", "hermes": "half_open", "strands": "closed",
    }


# ---------------------------------------------------------------------------
# RSS benchmark (needs cargo + BSD /usr/bin/time -l, i.e. macOS)
# ---------------------------------------------------------------------------

@needs_cargo
@pytest.mark.skipif(sys.platform != "darwin" or not os.path.exists("/usr/bin/time"),
                    reason="needs macOS /usr/bin/time -l")
def test_rust_controller_rss_under_50mb(controller_bin, tmp_path):
    _scratch(tmp_path)
    # Real queue.json format: "card" key, no "state" field.
    cards = [{"card": f"factory-{i}", "after": None, "order": "listed", "rebase_to": "main",
              "source": f"{i}.yaml", "ts": "2026-01-01 00:00:00"} for i in range(5000)]
    (tmp_path / "state" / "queue.json").write_text(json.dumps({"cards": cards}))
    # Real waiting.json format: map form.
    waiting = {f"factory-{i}": {"after": f"factory-{i+1}", "after_state": "queued"} for i in range(0, 500, 2)}
    (tmp_path / "state" / "waiting.json").write_text(json.dumps(waiting))
    for i in range(0, 1000, 2):
        (tmp_path / "state" / "tasks" / f"factory-{i}.hold").write_text("")
    crons = json.dumps([f"fj-factory-{i}-r1" for i in range(200)])
    proc = subprocess.run(
        ["/usr/bin/time", "-l", controller_bin, "--repo-root", str(tmp_path),
         "--active-crons", crons, "--dry-run"],
        capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    m = re.search(r"(\d+)\s+maximum resident set size", proc.stderr)
    assert m, proc.stderr
    rss = int(m.group(1))  # bytes on macOS
    assert 0 < rss < RSS_LIMIT_BYTES, f"max RSS {rss} bytes >= 50 MB"
    assert not (tmp_path / "state" / "controller").exists()  # --dry-run wrote nothing
