"""Card 29: the 5-min orchestrator tick processes the inbox and honours its queue (offline)."""
import os
import subprocess
import sys
from pathlib import Path

from factory.inbox.processor import load_queue
from factory.kanban.orchestrator import tick

REPO = Path(__file__).resolve().parents[1]


def _env(tmp_path: Path, cards):
    dirs = {k: str(tmp_path / k) for k in ("tasks", "jobs", "scripts", "learn", "inbox")}
    for d in dirs.values():
        os.makedirs(d, exist_ok=True)
    flags = str(tmp_path / "flags.yaml")
    Path(flags).write_text("kanban_orchestrator: on\n")
    for c, order in cards.items():
        Path(dirs["tasks"], f"{c}.md").write_text(f"# {c}\nOrder: {order}\n")
    return dirs, flags


def _runner(pgrep_rc=1, cron_out=""):
    calls = []

    def run(cmd):
        calls.append(cmd)
        if "boards" in cmd and "list" in cmd:
            return type("P", (), {"stdout": "software-factory\n", "returncode": 0})()
        if "cron" in cmd and "list" in cmd:
            return type("P", (), {"stdout": cron_out, "returncode": 0})()
        if "list" in cmd:
            return type("P", (), {"stdout": "[]", "returncode": 0})()
        if "pgrep" in cmd:
            return type("P", (), {"stdout": "4242\n" if pgrep_rc == 0 else "", "returncode": pgrep_rc})()
        if "ps" in cmd:
            return type("P", (), {"stdout": "4242 1 factory-job.sh other\n", "returncode": 0})()
        return type("P", (), {"stdout": "ok", "returncode": 0})()

    run.calls = calls
    return run


def _tick(dirs, flags, runner, reports, merged=()):
    return tick(tasks_dir=dirs["tasks"], jobs_dir=dirs["jobs"], scripts_dir=dirs["scripts"], flags_path=flags,
                state_dir=dirs["learn"], runner=runner, report_runner=lambda c: reports.append(c),
                merged_cards_override=set(merged) | {"factory-22"})


def test_tick_releases_hold_and_starts_queued_card_in_order(tmp_path):
    dirs, flags = _env(tmp_path, {"factory-05": 5, "factory-40": 40, "factory-41": 41})
    for c in ("factory-40", "factory-41"):
        Path(dirs["tasks"], f"{c}.hold").write_text("held\n")
    Path(dirs["inbox"], "go.yaml").write_text("release: [factory-41, factory-40]\norder: sequential\nrebase_to: main\n")
    reports = []

    res = _tick(dirs, flags, _runner(), reports)

    # queue beats Order: metadata (factory-05 would otherwise go first)
    assert res["status"] == "started" and res["card"] == "factory-41"
    assert os.listdir(Path(dirs["inbox"], "processed")) == ["go.yaml"]
    assert not Path(dirs["tasks"], "factory-41.hold").exists()
    assert len(os.listdir(Path(dirs["tasks"], "hold-backup"))) == 2
    acks = [r for r in reports if r[1:3] == ["factory-inbox", "inbox"]]
    assert len(acks) == 1 and acks[0][3].startswith("accepted go.yaml")


def test_tick_one_local_agent_at_a_time(tmp_path):
    dirs, flags = _env(tmp_path, {"factory-40": 40, "factory-41": 41})
    Path(dirs["inbox"], "go.yaml").write_text("release: [factory-40, factory-41]\n")
    reports = []

    res = _tick(dirs, flags, _runner(pgrep_rc=0), reports)

    assert res["status"] == "running" and res["action"] == "deferred"
    assert not any(n.startswith("fj-") for n in os.listdir(dirs["scripts"]))
    # processed anyway (acknowledged), cards wait in the queue
    assert [e["card"] for e in load_queue(dirs["inbox"])] == ["factory-40", "factory-41"]

    # next tick, agent free: exactly one card starts
    res = _tick(dirs, flags, _runner(), reports)
    assert res["card"] == "factory-40"
    assert [n for n in os.listdir(dirs["scripts"]) if n.startswith("fj-")] == ["fj-factory-40-hermes-r1.sh"]


def test_tick_sequential_waits_for_previous_merge(tmp_path):
    dirs, flags = _env(tmp_path, {"factory-40": 40, "factory-41": 41})
    Path(dirs["inbox"], "go.yaml").write_text("release: [factory-41, factory-40]\norder: sequential\n")
    reports = []
    # factory-41 already started and now in review (not a local agent): factory-40 must still wait
    _tick(dirs, flags, _runner(), reports)
    Path(dirs["jobs"], "factory-41.r1.status").write_text("done engine=strands tests=0 verdict=CHANGES\n")
    res = _tick(dirs, flags, _runner(), reports)
    assert res["status"] == "idle"
    assert not any(n.startswith("fj-factory-40-") for n in os.listdir(dirs["scripts"]))

    res = _tick(dirs, flags, _runner(), reports, merged={"factory-41"})
    assert res["card"] == "factory-40"
    assert [e["card"] for e in load_queue(dirs["inbox"])] == ["factory-40"]


def test_tick_rejects_bad_file_and_acks(tmp_path):
    dirs, flags = _env(tmp_path, {"factory-40": 40})
    Path(dirs["inbox"], "evil.yaml").write_text("shell: 'rm -rf ~'\n")
    reports = []
    _tick(dirs, flags, _runner(), reports)
    assert Path(dirs["inbox"], "rejected", "evil.yaml").exists()
    assert "unknown key(s): shell" in Path(dirs["inbox"], "rejected", "evil.yaml.reason").read_text()
    acks = [r for r in reports if r[1:3] == ["factory-inbox", "inbox"]]
    assert len(acks) == 1 and acks[0][3].startswith("rejected evil.yaml")


def test_tick_disabled_leaves_inbox_alone(tmp_path):
    dirs, flags = _env(tmp_path, {"factory-40": 40})
    Path(flags).write_text("kanban_orchestrator: off\n")
    Path(dirs["inbox"], "go.yaml").write_text("release: factory-40\n")
    assert _tick(dirs, flags, _runner(), [])["status"] == "disabled"
    assert Path(dirs["inbox"], "go.yaml").exists()


def test_factory_inbox_sh_validate_submit_status(tmp_path):
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    (tasks / "factory-40.md").write_text("# factory-40\n")
    good = tmp_path / "good.yaml"
    good.write_text("release: factory-40\n")
    bad = tmp_path / "bad.yaml"
    bad.write_text("release: factory-99\n")
    sh = str(REPO / "ops" / "hermes" / "factory-inbox.sh")
    env = {**os.environ, "PY": sys.executable}

    def run(*args):
        return subprocess.run([sh, "--tasks-dir", str(tasks), *args], capture_output=True, text=True, env=env)

    r = run("validate", str(bad))
    assert r.returncode == 1 and "unknown card factory-99" in r.stdout
    assert run("validate", str(good)).stdout.strip() == "valid"
    r = run("submit", str(good))
    assert r.returncode == 0
    waiting = [n for n in os.listdir(tmp_path / "inbox") if n.endswith("-good.yaml")]
    assert len(waiting) == 1
    assert "waiting: " + waiting[0] in run("status").stdout
