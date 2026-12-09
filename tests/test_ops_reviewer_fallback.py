"""Tests for automated reviewer fallback in factory-job.sh (Addendum 3)."""
import json
import os
import subprocess
import sys
from pathlib import Path
import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
JOB_SH = os.path.join(REPO_ROOT, "ops", "hermes", "factory-job.sh")


def _factory_python() -> str:
    """The factory venv's python on the Mac; elsewhere (CI) the interpreter running the tests."""
    venv_py = os.path.expanduser("~/.venvs/factory/bin/python")
    return venv_py if os.path.exists(venv_py) else sys.executable


def _extract_job_review_logic() -> str:
    """Extract real review and fallback code directly from ops/hermes/factory-job.sh."""
    with open(JOB_SH, "r", encoding="utf-8") as f:
        code = f.read()
    start_marker = "log_reviewer_fallback() {"
    end_marker = 'echo "REVIEW route=$route'
    assert start_marker in code, f"Could not find {start_marker} in {JOB_SH}"
    assert end_marker in code, f"Could not find {end_marker} in {JOB_SH}"
    review = code[code.index(start_marker) : code.index(end_marker)]
    fn_start = code.index("CLAUDE_TOKEN_FILE=")
    fn_end = code.index("\n", code.index("claude_tokenfile_run(){")) + 1
    return code[fn_start:fn_end] + "\n" + review


def _run_review_fallback_bash(
    tmp_path,
    initial_reviewer,
    agy_script,
    claude_script,
    card_data_class="O",
    worktree_dirty=False,
    secrets_files=None,
    opt_in_agy=False,
    claude_auth=None,
):
    """Run real review logic extracted from factory-job.sh with mocks for agy/claude/git."""
    tag = f"{initial_reviewer}_{card_data_class}_{tmp_path.name}"
    fake_home = tmp_path / f"home_{tag}"
    fake_home.mkdir(exist_ok=True)
    fake_bin = tmp_path / f"bin_{tag}"
    fake_bin.mkdir(exist_ok=True)

    # Mock agy binary
    agy_bin = fake_bin / "agy"
    agy_bin.write_text(f"#!/bin/bash\n{agy_script}\n")
    agy_bin.chmod(0o755)

    # Mock claude binary
    claude_bin = fake_bin / "claude"
    claude_bin.write_text(f"#!/bin/bash\n{claude_script}\n")
    claude_bin.chmod(0o755)

    # Mock git binary that responds to git status --porcelain
    git_bin = fake_bin / "git"
    git_status_output = " M dirty_file.py" if worktree_dirty else ""
    git_bin.write_text(f"""#!/bin/bash
if [ "$1" = "status" ]; then
  echo "{git_status_output}"
  exit 0
fi
exit 0
""")
    git_bin.chmod(0o755)

    # Handoffs dirs
    tasks_dir = fake_home / ".hermes" / "handoffs" / "tasks"
    tasks_dir.mkdir(parents=True, exist_ok=True)
    card_file = tasks_dir / "test-card.md"
    card_file.write_text(f"# test-card\nData class: {card_data_class}\nCard content.\n")

    jobs_dir = fake_home / ".hermes" / "handoffs" / "jobs"
    jobs_dir.mkdir(parents=True, exist_ok=True)
    review_out = jobs_dir / "test-card.r1.review.md"

    # Secrets
    secrets_dir = fake_home / ".hermes" / "secrets"
    secrets_dir.mkdir(parents=True, exist_ok=True)
    if secrets_files:
        for fname, content in secrets_files.items():
            (secrets_dir / fname).write_text(content)

    # Decisions log dir
    state_dir = fake_home / "state" / "learn"
    state_dir.mkdir(parents=True, exist_ok=True)
    decisions_log = state_dir / "decisions.jsonl"

    env = dict(os.environ)
    env.pop("CLAUDE_CODE_OAUTH_TOKEN", None)
    env.pop("FACTORY_CLAUDE_TOKEN_FILE", None)
    env.pop("FACTORY_CLAUDE_AUTH", None)
    env["HOME"] = str(fake_home)
    env["PATH"] = f"{fake_bin}:{env.get('PATH', '')}"
    env["FACTORY_LEARN_STATE_DIR"] = str(state_dir)
    env["PYTHONPATH"] = f"{REPO_ROOT}:{env.get('PYTHONPATH', '')}"
    if claude_auth:
        env["FACTORY_CLAUDE_AUTH"] = claude_auth
    if opt_in_agy:
        flagroot = tmp_path / "flagroot"
        (flagroot / "config").mkdir(parents=True, exist_ok=True)
        (flagroot / "config" / "factory-flags.yaml").write_text("escalation_engine: agy\n")
        env["FACTORY_DATA_ROOT"] = str(flagroot)

    extracted_logic = _extract_job_review_logic()

    runner_sh = tmp_path / f"runner_{tag}.sh"
    runner_sh.write_text(f"""#!/bin/bash
set -u
export PATH="{fake_bin}:$PATH"
T="{tasks_dir}"
J="{jobs_dir}"
S="{jobs_dir}/test-card.r1"
out="$S.review.md"
card="test-card"
round="1"
PROMPT="READ-ONLY review"
ALLOW=""
DENY=""
PY="{_factory_python()}"
FACTORY_REVIEWER="{initial_reviewer}"
FACTORY_BASE="main"
BASE=""
WT="{fake_home}/wt"

rep() {{ echo "REP: $@"; }}

# --- EXTRACTED FROM ops/hermes/factory-job.sh ---
{extracted_logic}

echo "FINAL_REVIEWER=$REVIEWER"
echo "FINAL_VERDICT=${{v:-none}}"
echo "FINAL_ROUTE=$route"
""")
    runner_sh.chmod(0o755)

    res = subprocess.run(["bash", str(runner_sh)], env=env, capture_output=True, text=True)
    return res, decisions_log, review_out


def test_reviewer_fallback_agy_to_claude(tmp_path):
    """When agy produces empty output or permission error, it reruns with claude and logs fallback."""
    agy_script = "echo 'Error: permission error or quota' >&2; exit 1"
    claude_script = "echo 'Claude review summary: All good.\nVERDICT: APPROVE'; exit 0"

    res, dec_log, rev_out = _run_review_fallback_bash(
        tmp_path, initial_reviewer="agy",
        agy_script=agy_script, claude_script=claude_script
    )
    assert res.returncode == 0
    assert "REVIEWER FALLBACK: agy -> claude" in res.stdout
    assert "FINAL_REVIEWER=claude" in res.stdout
    assert "FINAL_VERDICT=APPROVE" in res.stdout

    # Decision log must contain the fallback record
    assert dec_log.exists()
    rows = [json.loads(line) for line in dec_log.read_text().splitlines() if line.strip()]
    assert len(rows) == 1
    assert rows[0]["row_type"] == "reviewer_fallback"
    assert rows[0]["card"] == "test-card"
    assert rows[0]["from_reviewer"] == "agy"
    assert rows[0]["to_reviewer"] == "claude"

    # Preserved reviewer output files check (Finding 5)
    agy_out = rev_out.parent / f"{rev_out.name}.agy"
    claude_out = rev_out.parent / f"{rev_out.name}.claude"
    assert agy_out.exists()
    assert "permission error or quota" in agy_out.read_text()
    assert claude_out.exists()
    assert "VERDICT: APPROVE" in claude_out.read_text()
    assert "VERDICT: APPROVE" in rev_out.read_text()


def test_reviewer_fallback_claude_to_agy_class_o(tmp_path):
    """When claude hits quota error on class O card, it reruns with agy and logs fallback."""
    claude_script = "echo 'Rate limit exceeded: quota 429' >&2; exit 1"
    agy_script = "echo 'AgY review: clean code.\nVERDICT: APPROVE'; exit 0"

    res, dec_log, rev_out = _run_review_fallback_bash(
        tmp_path, initial_reviewer="claude",
        agy_script=agy_script, claude_script=claude_script, card_data_class="O",
        opt_in_agy=True,
    )
    assert res.returncode == 0
    assert "REVIEWER FALLBACK: claude -> agy" in res.stdout
    assert "FINAL_REVIEWER=agy" in res.stdout
    # factory-71: when the final reviewer is agy, the verdict is set to none
    # (agy APPROVE is advisory only, never mergeable).
    assert "FINAL_VERDICT=none" in res.stdout

    assert dec_log.exists()
    rows = [json.loads(line) for line in dec_log.read_text().splitlines() if line.strip()]
    assert len(rows) == 1
    assert rows[0]["row_type"] == "reviewer_fallback"
    assert rows[0]["from_reviewer"] == "claude"
    assert rows[0]["to_reviewer"] == "agy"

    # Both review outputs preserved (Finding 5)
    claude_out = rev_out.parent / f"{rev_out.name}.claude"
    agy_out = rev_out.parent / f"{rev_out.name}.agy"
    assert claude_out.exists()
    assert "quota 429" in claude_out.read_text()
    assert agy_out.exists()
    assert "VERDICT: APPROVE" in agy_out.read_text()


def test_reviewer_fallback_claude_holds_without_agy_opt_in(tmp_path):
    """Default routing: Claude quota/no-verdict does not drive agy."""
    claude_script = "echo 'Rate limit exceeded: quota 429' >&2; exit 1"
    agy_script = "echo 'Should not be called'; exit 0"

    res, dec_log, _ = _run_review_fallback_bash(
        tmp_path, initial_reviewer="claude",
        agy_script=agy_script, claude_script=claude_script, card_data_class="O",
    )
    assert res.returncode == 0
    assert "REVIEWER FALLBACK" not in res.stdout
    assert "FINAL_REVIEWER=claude" in res.stdout
    assert "FINAL_VERDICT=none" in res.stdout
    assert not dec_log.exists()


def test_reviewer_fallback_claude_blocked_on_class_p(tmp_path):
    """Claude quota error on class-P card does NOT fall back to non-local engine agy."""
    claude_script = "echo 'Quota exceeded' >&2; exit 1"
    agy_script = "echo 'Should not be called'; exit 0"

    res, dec_log, rev_out = _run_review_fallback_bash(
        tmp_path, initial_reviewer="claude",
        agy_script=agy_script, claude_script=claude_script, card_data_class="P"
    )
    assert res.returncode == 0
    assert "REVIEWER FALLBACK" not in res.stdout
    assert "FINAL_REVIEWER=claude" in res.stdout
    assert "FINAL_VERDICT=none" in res.stdout
    assert not dec_log.exists()


def test_claude_tokenfile_retry_logic(tmp_path):
    """Claude retries with secrets/claude-token when native auth fails."""
    claude_script = """
if [ -n "$CLAUDE_CODE_OAUTH_TOKEN" ]; then
  echo "Authenticated via token: $CLAUDE_CODE_OAUTH_TOKEN"
  echo "VERDICT: APPROVE"
  exit 0
else
  echo "Error: invalid api key"
  exit 1
fi
"""
    res, _, _ = _run_review_fallback_bash(
        tmp_path, initial_reviewer="claude",
        agy_script="exit 1", claude_script=claude_script,
        secrets_files={"claude-token": "secret-oauth-tok-123"}
    )
    assert res.returncode == 0
    assert "FINAL_ROUTE=hermes-cron-claude-tokenfile-fallback" in res.stdout
    assert "FINAL_VERDICT=APPROVE" in res.stdout


def test_agy_worktree_dirty_detected(tmp_path):
    """AgY reviewer leaving dirty worktree changes is flagged as needs-action."""
    agy_script = "echo 'VERDICT: APPROVE'; exit 0"
    res, _, rev_out = _run_review_fallback_bash(
        tmp_path, initial_reviewer="agy",
        agy_script=agy_script, claude_script="exit 0",
        worktree_dirty=True
    )
    assert res.returncode == 0
    assert "REP: needs-action r1 agy reviewer left worktree changes" in res.stdout
    assert "agy reviewer modified the worktree" in rev_out.read_text()


def test_next_round_wrapper_preserves_original_reviewer_after_fallback(tmp_path):
    """When a fallback switches reviewer during a round, next-round wrapper preserves original reviewer."""
    fake_home = tmp_path / "home"
    fake_home.mkdir(parents=True)
    scripts_dir = fake_home / ".hermes" / "scripts"
    scripts_dir.mkdir(parents=True)

    with open(JOB_SH, "r", encoding="utf-8") as f:
        code = f.read()

    # Verify factory-job.sh exports ORIG_REVIEWER instead of sticking to fallback REVIEWER
    assert 'ORIG_REVIEWER=${FACTORY_REVIEWER:-claude}' in code
    assert '"${FACTORY_REVIEWER:-$ORIG_REVIEWER}"' in code

    # Execute simulation of round 1 where claude falls back to agy with CHANGES REQUESTED
    sim_script = fake_home / "sim.sh"
    sim_script.write_text("""#!/bin/bash
set -eu
HOME="{fake_home}"
card="test-card"
engine="claude"
round=1
mode="build"
# Unset FACTORY_REVIEWER to test default behavior
unset FACTORY_REVIEWER || true

ORIG_REVIEWER=${{FACTORY_REVIEWER:-claude}}
REVIEWER=$ORIG_REVIEWER

# Simulate fallback occurring:
REVIEWER=agy

# Simulate next round generation from factory-job.sh line 168-169:
nr=$((round+1))
w="$HOME/.hermes/scripts/fj-$card-$engine-r$nr.sh"
printf '#!/bin/bash\\nexport FACTORY_REVIEWER=%s\\nexec $HOME/.hermes/scripts/factory-job.sh %s %s %s\\n' "${{FACTORY_REVIEWER:-$ORIG_REVIEWER}}" "$card" "$engine" "$nr" > "$w"
chmod +x "$w"
""".format(fake_home=fake_home))
    sim_script.chmod(0o755)

    res = subprocess.run(["bash", str(sim_script)], capture_output=True, text=True)
    assert res.returncode == 0
    wrapper = scripts_dir / "fj-test-card-claude-r2.sh"
    assert wrapper.exists()
    content = wrapper.read_text()
    assert "export FACTORY_REVIEWER=claude" in content
    assert "export FACTORY_REVIEWER=agy" not in content


def test_claude_reviewer_json_output_records_usage_and_keeps_verdict(tmp_path):
    """factory-82: the claude reviewer runs with --output-format json; the review text is the
    JSON result and one token-ledger row (engine=claude role=reviewer) is appended."""
    payload = json.dumps({"type": "result", "is_error": False, "result": "Looks fine.\nVERDICT: APPROVE",
                          "usage": {"input_tokens": 11, "output_tokens": 22, "cache_read_input_tokens": 33}})
    claude_script = f"""
case " $* " in *" --output-format json "*) ;; *) echo "missing --output-format json"; exit 9;; esac
cat <<'JSON'
{payload}
JSON
exit 0
"""
    res, _, rev_out = _run_review_fallback_bash(
        tmp_path, initial_reviewer="claude", agy_script="exit 1", claude_script=claude_script)
    assert res.returncode == 0, res.stderr
    assert "FINAL_VERDICT=APPROVE" in res.stdout
    assert "FINAL_ROUTE=hermes-cron-claude-native" in res.stdout
    assert rev_out.read_text() == "Looks fine.\nVERDICT: APPROVE\n"
    ledger = Path(os.environ["FACTORY_METRICS_STATE_DIR"]) / "engine-token-ledger.jsonl"
    rows = [json.loads(l) for l in ledger.read_text().splitlines()]
    assert len(rows) == 1
    r = rows[0]
    assert (r["engine"], r["role"], r["card"], r["round"]) == ("claude", "reviewer", "test-card", 1)
    assert (r["prompt_tokens"], r["completion_tokens"], r["cache_read_tokens"]) == (11, 22, 33)
    assert "Looks fine" not in ledger.read_text()


def test_tokenfile_first_review_skips_native_when_token_ok(tmp_path):
    """FACTORY_CLAUDE_AUTH=tokenfile uses the token file on the first Claude review call."""
    claude_script = """
echo "call token=${CLAUDE_CODE_OAUTH_TOKEN:+set}" >> "$HOME/claude-calls"
if [ -n "$CLAUDE_CODE_OAUTH_TOKEN" ]; then
  echo "VERDICT: APPROVE"
  exit 0
else
  echo "Error: not logged in"
  exit 1
fi
"""
    res, _, rev_out = _run_review_fallback_bash(
        tmp_path, initial_reviewer="claude",
        agy_script="exit 1", claude_script=claude_script,
        secrets_files={"claude-token": "secret-oauth-tok-123"},
        claude_auth="tokenfile",
    )
    assert res.returncode == 0, res.stderr
    assert "FINAL_ROUTE=hermes-cron-claude-tokenfile-fallback" in res.stdout
    assert "FINAL_VERDICT=APPROVE" in res.stdout
    assert "REVIEW AUTH: token file first" in res.stdout
    calls = (tmp_path / f"home_claude_O_{tmp_path.name}" / "claude-calls").read_text().splitlines()
    assert calls == ["call token=set"]
    assert "secret-oauth-tok-123" not in res.stdout
    assert "secret-oauth-tok-123" not in rev_out.read_text()


def test_tokenfile_first_review_retries_native_on_auth_failure(tmp_path):
    """If the preferred token-file review fails with an auth error, retry native login once."""
    claude_script = """
echo "call token=${CLAUDE_CODE_OAUTH_TOKEN:+set}" >> "$HOME/claude-calls"
if [ -n "$CLAUDE_CODE_OAUTH_TOKEN" ]; then
  echo "Error: invalid api key"
  exit 1
fi
echo "VERDICT: APPROVE"
exit 0
"""
    res, _, rev_out = _run_review_fallback_bash(
        tmp_path, initial_reviewer="claude",
        agy_script="exit 1", claude_script=claude_script,
        secrets_files={"claude-token": "secret-oauth-tok-123"},
        claude_auth="tokenfile",
    )
    assert res.returncode == 0, res.stderr
    assert "FINAL_ROUTE=hermes-cron-claude-native" in res.stdout
    assert "FINAL_VERDICT=APPROVE" in res.stdout
    assert "REVIEW FALLBACK: token file auth failed" in res.stdout
    calls = (tmp_path / f"home_claude_O_{tmp_path.name}" / "claude-calls").read_text().splitlines()
    assert calls == ["call token=set", "call token="]
    assert "secret-oauth-tok-123" not in res.stdout
    assert "secret-oauth-tok-123" not in rev_out.read_text()
