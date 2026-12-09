"""factory-53a: the Card 23 learning-loop hooks wired into ops/hermes/factory-job.sh.

The real learn_* helpers are extracted from factory-job.sh and run in bash, first against a fake $PY (argument
contract, once-only record-outcome) and then against the real hooks CLI in tmp dirs (prompt section contract,
proposed-only lessons). Nothing touches ~/.hermes, the repo state dir or the network.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
JOB_SH = REPO_ROOT / "ops" / "hermes" / "factory-job.sh"


def _helpers():
    code = JOB_SH.read_text(encoding="utf-8")
    start = code.index('LEARN_SD="${FACTORY_LEARN_STATE_DIR:-$R/state/learn}"')
    end = code.index("# learn-end")
    return code[start:end]


def _bash(tmp_path, body, py, env_extra=None):
    root = tmp_path / "R"
    wt = tmp_path / "wt"
    jobs = tmp_path / "jobs"
    tasks = tmp_path / "tasks"
    for d in (root, wt / "config", jobs, tasks):
        d.mkdir(parents=True, exist_ok=True)
    script = tmp_path / "run.sh"
    script.write_text(
        f'set -u\nPY="{py}"; R="{root}"; WT="{wt}"; J="{jobs}"; T="{tasks}"; card=c1; round=2; S="$J/c1.r2"\n'
        f"{_helpers()}\n{body}\n"
    )
    env = {k: v for k, v in os.environ.items() if k != "FACTORY_LEARN_STATE_DIR"}
    env.update(env_extra or {})
    return subprocess.run(["bash", str(script)], capture_output=True, text=True, env=env, check=True)


def _fake_py(tmp_path, memory="", advise=""):
    calls = tmp_path / "calls"
    fake = tmp_path / "fakepy"
    fake.write_text(
        "#!/bin/bash\n"
        f'if [ "$1" = -m ]; then echo "$*" >> "{calls}"; case "$3" in\n'
        f"  card-memory) printf %s {json.dumps(memory)};;\n"
        f"  advise) printf %s {json.dumps(advise)};;\n"
        "esac; exit 0; fi\n"
        f'exec "{sys.executable}" "$@"\n'
    )
    fake.chmod(0o755)
    return fake, calls


def test_hook_argument_contract_and_prompt_sections(tmp_path):
    adv = {"recommended_engine": "strands", "expected_rounds": 2.0, "fallback": True,
           "lessons": ["Use tmp_path."], "prompt_addition": "## Lessons from past cards\n- Use tmp_path."}
    fake, calls = _fake_py(tmp_path, memory="# Card Memory: c1", advise=json.dumps(adv))
    out = _bash(tmp_path, 'echo "MEM<$(learn_memory)>"; echo "LES<$(learn_lessons)>"', fake)
    assert "MEM<# Card Memory: c1\n\n(card memory: regenerated cache" in out.stdout
    assert "LES<## Lessons from past cards\n- Use tmp_path.>" in out.stdout
    assert "LEARN ADVISE engine=strands expected_rounds=2.0 fallback=True lessons=1 (advisory; routing unchanged)" in out.stderr
    lines = calls.read_text().splitlines()
    assert [ln.split()[2] for ln in lines] == ["card-memory", "advise"]
    for ln in lines:
        assert "--card c1 --round 2" in ln
        assert f"--flags-path {tmp_path}/R/config/factory-flags.yaml" in ln  # factory settings from $R, never the card worktree
        assert f"--jobs-dir {tmp_path}/jobs --tasks-dir {tmp_path}/tasks" in ln
        assert f"--state-dir {tmp_path}/R/state/learn" in ln  # shared learn dir, never the worktree


def test_flag_off_output_is_empty_and_record_runs_once_only_when_terminal(tmp_path):
    fake, calls = _fake_py(tmp_path)
    out = _bash(tmp_path, 'echo "MEM<$(learn_memory)>LES<$(learn_lessons)>"; learn_record\n'
                'LEARN_OUTCOME=approved; learn_record; learn_record', fake,
                {"FACTORY_LEARN_STATE_DIR": str(tmp_path / "learn")})
    assert "MEM<>LES<>" in out.stdout
    phases = [ln.split()[2] for ln in calls.read_text().splitlines()]
    assert phases == ["card-memory", "advise", "record-outcome"]
    assert f"--state-dir {tmp_path}/learn" in calls.read_text()
    assert out.stdout.count("LEARN record-outcome outcome=approved") == 1


def _real_env(tmp_path, flag):
    (tmp_path / "wt").mkdir(parents=True, exist_ok=True)  # card worktree: no config/ (like a target repo)
    (tmp_path / "R" / "config").mkdir(parents=True, exist_ok=True)
    (tmp_path / "R" / "config" / "factory-flags.yaml").write_text(f"learning_loop: {flag}\n")
    return {"PYTHONPATH": str(REPO_ROOT), "PYTHONSAFEPATH": "1", "FACTORY_DATA_ROOT": str(tmp_path / "wt"),
            "FACTORY_LEARN_STATE_DIR": str(tmp_path / "learn"), "PATH": "/usr/bin:/bin"}  # no gh => offline memory


def test_real_hooks_inject_only_approved_lessons(tmp_path):
    learn = tmp_path / "learn"
    learn.mkdir()
    (learn / "lessons.json").write_text(json.dumps({"by_kind": {}, "lessons": [
        {"id": "a", "text": "APPROVED-LESSON", "status": "approved"},
        {"id": "p", "text": "PROPOSED-LESSON", "status": "proposed"},
    ]}))
    out = _bash(tmp_path, 'echo "LES<$(learn_lessons)>"', sys.executable, _real_env(tmp_path, "on"))
    assert "LES<## Lessons from past cards\n- APPROVED-LESSON>" in out.stdout
    assert "PROPOSED-LESSON" not in out.stdout
    off = _bash(tmp_path, 'echo "MEM<$(learn_memory)>LES<$(learn_lessons)>"', sys.executable, _real_env(tmp_path, "off"))
    assert "MEM<>LES<>" in off.stdout


def test_real_record_outcome_writes_proposed_lessons_only(tmp_path):
    env = _real_env(tmp_path, "on")
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    for c in ("x1", "x2"):
        (jobs / f"{c}.r1.status").write_text("done engine=claude tests=0 verdict=CHANGES REQUESTED\n")
        (jobs / f"{c}.r1.review.md").write_text(
            "1. **MAJOR** — tests writing into real state instead of tmp_path\nVERDICT: CHANGES REQUESTED\n")
    _bash(tmp_path, "LEARN_OUTCOME=stuck; learn_record", sys.executable, env)
    data = json.loads((tmp_path / "learn" / "lessons.json").read_text())
    assert data["lessons"], data
    assert {lesson["status"] for lesson in data["lessons"]} == {"proposed"}


def test_job_script_wires_helpers_at_the_right_points():
    code = JOB_SH.read_text(encoding="utf-8")
    build = code[code.index('P="$J/$card.r$round.prompt"'):code.index('> "$P"')]
    assert build.index('echo "$LMEM"') < build.index('cat "$T/$card.md"') < build.index("--- REVIEW ---") < build.index('echo "$LLES"')
    assert code.index("RMEM=$(learn_memory)") < code.index('PROMPT="${RMEM}READ-ONLY code review')
    assert code.index('gh pr comment "$PRURL"') < code.index('learn card-memory --pr-url "$PRURL" --post-pr')
    fin = code[code.index("fin(){"):code.index("telemetry_write(){")]
    assert "learn_record" in fin
    assert '"aborted stalled"|"aborted watchdog-timeout") LEARN_OUTCOME=${LEARN_OUTCOME:-stuck}' in _helpers()
    assert 'merge (factory-merge-pr.sh $card)"; LEARN_OUTCOME=approved' in code
    assert code.count("LEARN_OUTCOME=stuck") == 3  # guest blocked, round cap, no more rounds


def test_stalled_status_records_as_stuck(tmp_path):
    fake, calls = _fake_py(tmp_path)
    (tmp_path / "jobs").mkdir()
    (tmp_path / "jobs" / "c1.r2.status").write_text("aborted stalled\n")
    out = _bash(tmp_path, "learn_record", fake)
    assert "LEARN record-outcome outcome=stuck" in out.stdout
    assert calls.read_text().split()[2] == "record-outcome"
