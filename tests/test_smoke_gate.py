"""Tests for factory-143 live smoke gate (factory/smoke_gate.py)."""
import io
import json
import urllib.error

import pytest

from factory.model.registry import DIRECT_LOOPBACK_URL
from factory.smoke_gate import affected_paths, gate, is_affected, run_smoke


class FakeResponse:
    def __init__(self, data): self.data = data
    def read(self): return json.dumps(self.data).encode("utf-8")
    def __enter__(self): return self
    def __exit__(self, *a): return False


def ok_opener(req, timeout=None):
    body = json.loads(req.data.decode("utf-8"))
    return FakeResponse({"choices": [{"message": {"content": "OK"}}], "model": body["model"]})


from factory.model.served import Listed

def fetch_with_model(listed):
    return lambda _u: [Listed(x["id"], x.get("context_length"), x.get("loaded", False), None) for x in listed]


LISTED = [{"id": "served-model-x", "context_length": 131072, "loaded": True}]


def test_affected_path_detection():
    assert is_affected("factory/model/served.py")
    assert is_affected("factory/s0/card_intake_plan.py")
    assert is_affected("factory/s0/intake_plan_apply.py")
    assert is_affected("factory/inbox/processor.py")
    assert not is_affected("factory/docs/cli.py")
    assert not is_affected("tests/test_served_model.py")
    assert affected_paths(["factory/model/served.py", "docs/x.md"]) == ["factory/model/served.py"]


def test_gate_skips_when_no_affected_path():
    res = gate(["docs/x.md", "README.md"])
    assert res.ok and res.skipped


def test_gate_fails_when_server_unreachable():
    def bad_opener(req, timeout=None): raise urllib.error.URLError("refused")
    res = run_smoke(DIRECT_LOOPBACK_URL, env={"FACTORY_MODEL_ID": "", "FACTORY_MODEL_CONTEXT": ""},
                    fetch=fetch_with_model(LISTED), opener=bad_opener)
    assert not res.ok
    assert "unreachable" in res.reason or "failed" in res.reason


def test_gate_uses_served_model_not_hardcoded():
    res = run_smoke(DIRECT_LOOPBACK_URL, env={"FACTORY_MODEL_ID": "", "FACTORY_MODEL_CONTEXT": ""},
                    fetch=fetch_with_model(LISTED), opener=ok_opener)
    assert res.ok
    assert res.model_id == "served-model-x"


def test_gate_refuses_non_loopback():
    res = run_smoke("https://example.com/v1", env={"FACTORY_MODEL_ID": "", "FACTORY_MODEL_CONTEXT": ""})
    assert not res.ok
    assert "non-loopback" in res.reason


def test_gate_refuses_default_fallback_when_server_unreachable():
    def bad_opener(req, timeout=None): raise urllib.error.URLError("refused")
    res = run_smoke(DIRECT_LOOPBACK_URL, env={"FACTORY_MODEL_ID": "", "FACTORY_MODEL_CONTEXT": ""},
                    fetch=fetch_with_model([]), opener=bad_opener)
    assert not res.ok
    assert "default" in res.reason


def test_gate_fails_on_empty_content():
    def empty_opener(req, timeout=None):
        return FakeResponse({"choices": [{"message": {"content": ""}}]})
    res = run_smoke(DIRECT_LOOPBACK_URL, env={"FACTORY_MODEL_ID": "", "FACTORY_MODEL_CONTEXT": ""},
                    fetch=fetch_with_model(LISTED), opener=empty_opener)
    assert not res.ok


def test_gate_fails_on_mismatched_override():
    res = gate(["factory/model/served.py"], env={"FACTORY_MODEL_ID": "", "FACTORY_MODEL_CONTEXT": ""},
               fetch=fetch_with_model(LISTED), opener=ok_opener,
               model_override="not-the-served-model")
    assert not res.ok
    assert "not the served model" in res.reason


# --- merge-helper wiring -------------------------------------------------------------
import os
import subprocess
from pathlib import Path

MERGE_PR = Path(__file__).resolve().parent.parent / "ops" / "hermes" / "factory-merge-pr.sh"


def _smoke_fragment() -> str:
    text = MERGE_PR.read_text(encoding="utf-8")
    start = text.index("# factory-143 smoke gate")
    end = text.index('else rm -f "$_cf"; fi', start) + len('else rm -f "$_cf"; fi')
    assert start < text.index('gh pr merge "$PR" --merge'), "smoke gate must run before gh pr merge"
    return text[start:end]


def _run_fragment(tmp_path, changed, py_rc):
    bindir = tmp_path / "bin"; bindir.mkdir()
    (bindir / "git").write_text("#!/bin/sh\nprintf '%s\\n' " + " ".join(f"'{c}'" for c in changed) + "\n")
    seen = tmp_path / "seen"
    (bindir / "fakepy").write_text(
        f"#!/bin/sh\necho \"$*\" > '{seen}'\nf=$(echo \"$*\" | sed 's/.*--diff-file //')\n"
        f"cat \"$f\" >> '{seen}'\necho 'smoke gate: FAIL (server unreachable)' >&2\nexit {py_rc}\n")
    for f in bindir.iterdir():
        f.chmod(0o755)
    script = ('fail(){ echo "FAIL: $*"; exit 1; }; gecat(){ :; }\n'
              f'GE={tmp_path}/ge; B=main; _head=abc; PR=pr1; _fr=.; PY={bindir}/fakepy\n'
              + _smoke_fragment() + '\necho MERGE-CONTINUES\n')
    env = dict(os.environ, PATH=f"{bindir}{os.pathsep}{os.environ['PATH']}", TMPDIR=str(tmp_path))
    r = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, timeout=30)
    return r, (seen.read_text() if seen.exists() else "")


def test_merge_helper_refuses_when_smoke_gate_fails_on_model_change(tmp_path):
    r, seen = _run_fragment(tmp_path, ["factory/model/served.py", "dir with space/x.py"], py_rc=1)
    assert r.returncode == 1, r.stdout + r.stderr
    assert "smoke gate refused pr1" in r.stdout
    assert "MERGE-CONTINUES" not in r.stdout
    assert "-m factory.smoke_gate --diff-file" in seen
    assert "factory/model/served.py\ndir with space/x.py" in seen  # paths passed intact, one per line


def test_merge_helper_continues_when_smoke_gate_passes(tmp_path):
    r, seen = _run_fragment(tmp_path, ["factory/inbox/processor.py"], py_rc=0)
    assert r.returncode == 0 and "MERGE-CONTINUES" in r.stdout, r.stdout + r.stderr
    assert "factory.smoke_gate" in seen
