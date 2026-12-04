"""Builder token-file fallback in ops/hermes/factory-job.sh (the maintainer-approved 2026-11-22; host hotfix ported).

The real helper functions and the retry block are extracted from factory-job.sh and run against a fake
scope_launch, so no claude binary, keychain or network is touched. The token value must never reach the log.
"""
import os
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
JOB_SH = REPO_ROOT / "ops" / "hermes" / "factory-job.sh"
TOKEN = "fake-oauth-token-value-0123456789"


def _extract():
    code = JOB_SH.read_text(encoding="utf-8")
    start = code.index("CLAUDE_TOKEN_FILE=")
    end = code.index("claude_tokenfile_run(){")
    end = code.index("\n", end) + 1
    fns = code[start:end]
    bstart = code.index("  # builder token-file fallback (see claude_build_needs_tokenfile)")
    bend = code.index('  echo "ENGINE EXIT $erc $(date)"')
    return fns, code[bstart:bend]


def _run(tmp_path, first_output, first_rc=1, token=TOKEN, engine="claude"):
    fns, block = _extract()
    home = tmp_path / "home"
    (home / ".hermes" / "secrets").mkdir(parents=True)
    if token is not None:
        (home / ".hermes" / "secrets" / "claude-token").write_text(token + "\n")
    log = tmp_path / "job.log"
    calls = tmp_path / "calls"
    runner = tmp_path / "runner.sh"
    runner.write_text(f"""#!/bin/bash
set -u
HOME="{home}"
log="{log}"; P=/dev/null; J="{tmp_path}"; SCOPE_ROOT=x; engine={engine}
exec >>"$log" 2>&1
{fns}
n=0
scope_launch(){{ n=$((n+1)); c=$(bash -c 'echo ${{#CLAUDE_CODE_OAUTH_TOKEN}}'); if [ "$c" -gt 0 ]; then echo "call$n token-set len=$c" >> "{calls}"; echo "build ok"; return 0; fi
  echo "call$n token-unset" >> "{calls}"; printf '%s\\n' "{first_output}"; return {first_rc}; }}
echo "ENGINE START engine=$engine $(date)"
scope_launch; erc=$?
{block}
echo "ENGINE EXIT $erc"
""")
    env = {k: v for k, v in os.environ.items() if k not in ("CLAUDE_CODE_OAUTH_TOKEN", "FACTORY_CLAUDE_TOKEN_FILE")}
    subprocess.run(["bash", str(runner)], env=env, check=True)
    text = log.read_text()
    assert TOKEN not in text
    return text, (calls.read_text() if calls.exists() else "")


@pytest.mark.parametrize("msg", [
    "OAuth token has expired. Please obtain a new token or refresh your existing token.",
    "Invalid API key - Please run /login",
    "Not logged in - Please run /login",
])
def test_auth_failure_retries_once_with_token_file(tmp_path, msg):
    text, calls = _run(tmp_path, msg)
    assert "BUILDER FALLBACK" in text
    assert calls.splitlines() == ["call1 token-unset", f"call2 token-set len={len(TOKEN)}"]
    assert "ENGINE EXIT 0" in text


@pytest.mark.parametrize("out,rc,token,engine", [
    ("some test failure", 1, TOKEN, "claude"),          # not an auth error
    ("max turns reached; card is about CLAUDE_CODE_OAUTH_TOKEN and oauth_creds.json", 1, TOKEN, "claude"),
    ("OAuth token has expired", 0, TOKEN, "claude"),     # engine succeeded
    ("OAuth token has expired", 1, None, "claude"),      # no token file
    ("OAuth token has expired", 1, "", "claude"),        # empty token file
    ("OAuth token has expired", 1, TOKEN, "hermes"),     # not a claude build
])
def test_no_retry(tmp_path, out, rc, token, engine):
    text, calls = _run(tmp_path, out, first_rc=rc, token=token, engine=engine)
    assert "BUILDER FALLBACK" not in text
    assert calls.splitlines() == ["call1 token-unset"]
    assert f"ENGINE EXIT {rc}" in text


@pytest.mark.parametrize("earlier", [
    "earlier output: not logged in\n",
    "ENGINE START engine=claude (earlier attempt of this round)\nInvalid API key - Please run /login\n",
])
def test_auth_text_before_last_engine_start_is_ignored(tmp_path, earlier):
    log = tmp_path / "job.log"
    log.write_text(earlier)
    text, calls = _run(tmp_path, "plain failure")
    assert "BUILDER FALLBACK" not in text
    assert calls.splitlines() == ["call1 token-unset"]
