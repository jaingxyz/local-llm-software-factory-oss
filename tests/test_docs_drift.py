"""Tests for factory.docs.drift — the docs<->code drift gate (factory-55b).

Fixture tests patch REPO_ROOT (and the pin/claim tables where needed) onto a
tmp tree; integration tests run against the real repo so `pytest -q` fails on
material drift exactly like the factory-job.sh gate does.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

import factory.docs.drift as drift

REPO_ROOT = Path(__file__).resolve().parent.parent


def _w(root: Path, rel: str, content: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content)


FLAG_DOC_OK = """# Flags

| # | Flag name | Allowed values | Current default | Description |
|---|-----------|---------------|-----------------|-------------|
| 1 | `kill_switch` | `off` \\| `on` | `off` | The kill switch. |
| 2 | `controller` | `launchd` \\| `rust-shadow` \\| `rust` (legacy: `off`→`launchd`) | `launchd` | Ctl. |
| 3 | `learning_log` | `off` \\| `on` | `on` (L0) | Log. |
"""
FLAG_YAML_OK = "version: 1\nkill_switch: off\ncontroller: launchd\nlearning_log: on\n"
ALLOWED_OK = {
    "kill_switch": ("off", "on"),
    "controller": ("launchd", "rust-shadow", "rust"),
    "learning_log": ("off", "on"),
}


@pytest.fixture
def flags_tree(tmp_path: Path):
    _w(tmp_path, drift.FLAGS_YAML, FLAG_YAML_OK)
    _w(tmp_path, drift.FLAGS_DOC, FLAG_DOC_OK)
    with patch.object(drift, "REPO_ROOT", tmp_path), patch.object(drift, "FLAG_ALLOWED", dict(ALLOWED_OK)):
        yield tmp_path


# ---------------------------------------------------------------------------
# (a) flags
# ---------------------------------------------------------------------------

def test_extract_flag_table_columns():
    t = drift._extract_flag_table(FLAG_DOC_OK)
    assert t["kill_switch"] == {"allowed": ("off", "on"), "current": "off"}
    assert t["controller"]["allowed"] == ("launchd", "rust-shadow", "rust")
    assert t["learning_log"]["current"] == "on"


def test_check_flags_ok(flags_tree):
    assert drift.check_flags_and_kill_switch() == []


def test_check_flags_missing_in_doc(flags_tree):
    _w(flags_tree, drift.FLAGS_DOC, FLAG_DOC_OK.replace("| 3 | `learning_log`", "| 3 | `zzz`"))
    errs = drift.check_flags_and_kill_switch()
    assert any("'learning_log'" in e and "not in" in e and "table" in e for e in errs)
    assert any("'zzz'" in e and "not in config/factory-flags.yaml" in e for e in errs)


def test_check_flags_current_mismatch(flags_tree):
    _w(flags_tree, drift.FLAGS_YAML, FLAG_YAML_OK.replace("kill_switch: off", "kill_switch: on"))
    errs = drift.check_flags_and_kill_switch()
    assert any("'kill_switch'" in e and "current='off'" in e for e in errs)


def test_check_flags_allowed_mismatch(flags_tree):
    _w(flags_tree, drift.FLAGS_DOC, FLAG_DOC_OK.replace("`rust-shadow` \\| ", ""))
    errs = drift.check_flags_and_kill_switch()
    assert any("'controller'" in e and "allowed" in e for e in errs)


def test_check_flags_yaml_flag_without_allowlist_entry(flags_tree):
    _w(flags_tree, drift.FLAGS_YAML, FLAG_YAML_OK + "new_flag: off\n")
    _w(flags_tree, drift.FLAGS_DOC, FLAG_DOC_OK + "| 4 | `new_flag` | `off` \\| `on` | `off` | New. |\n")
    errs = drift.check_flags_and_kill_switch()
    assert any("'new_flag'" in e and "no FLAG_ALLOWED entry" in e for e in errs)


def test_check_flags_stale_allowlist_entry(flags_tree):
    with patch.object(drift, "FLAG_ALLOWED", {**ALLOWED_OK, "gone": ("off", "on")}):
        errs = drift.check_flags_and_kill_switch()
    assert any("'gone'" in e and "FLAG_ALLOWED" in e for e in errs)


def test_check_flags_yaml_value_not_allowed(flags_tree):
    _w(flags_tree, drift.FLAGS_YAML, FLAG_YAML_OK.replace("kill_switch: off", "kill_switch: maybe"))
    errs = drift.check_flags_and_kill_switch()
    assert any("'kill_switch'" in e and "not in allowed" in e for e in errs)


def test_check_flags_missing_files(tmp_path: Path):
    with patch.object(drift, "REPO_ROOT", tmp_path):
        errs = drift.check_flags_and_kill_switch()
    assert any("factory-flags.yaml" in e for e in errs)
    assert any("flags-and-kill-switch.md" in e for e in errs)


def test_check_flags_real_repo():
    """Every flag in the real factory-flags.yaml (28 today) matches the real doc."""
    assert drift.check_flags_and_kill_switch() == []


# ---------------------------------------------------------------------------
# (b) review-and-merge.md -> factory-job.sh line refs
# ---------------------------------------------------------------------------
JOB = "\n".join([
    "#!/bin/bash",                    # 1
    'ALLOW="Read"',                   # 2
    'DENY="Edit"',                    # 3
    "v=$(grep VERDICT out)",          # 4
    'gh pr comment "$PRURL"',         # 5
]) + "\n"
PINS = {
    "2-3": ("allow/deny", ("ALLOW=", "DENY=")),
    "4": ("verdict", ("VERDICT",)),
    "5": ("comment", ('gh pr comment "$PRURL"',)),
}
REVIEW_OK = (
    "See `factory-job.sh:4` (verdict) and `:5` (comment).\n"
    "Prompt at `factory-job.sh:2-3`. Unrelated `orchestrator.py:447-449` and `:9`.\n"
)


@pytest.fixture
def review_tree(tmp_path: Path):
    _w(tmp_path, drift.JOB_SH, JOB)
    _w(tmp_path, drift.REVIEW_DOC, REVIEW_OK)
    with patch.object(drift, "REPO_ROOT", tmp_path), patch.object(drift, "JOB_LINE_PINS", dict(PINS)):
        yield tmp_path


def test_job_refs_parsing():
    refs = drift._job_refs(REVIEW_OK)
    assert [(ln, k) for ln, k, _, _ in refs] == [(1, "4"), (1, "5"), (2, "2-3")]


def test_check_review_ok(review_tree):
    assert drift.check_review_and_merge() == []


def test_check_review_shifted_line(review_tree):
    """A line inserted above the cited code makes the ref stale."""
    _w(review_tree, drift.JOB_SH, JOB.replace("#!/bin/bash\n", "#!/bin/bash\n# new line\n"))
    errs = drift.check_review_and_merge()
    assert errs and all("DEAD REF" in e for e in errs)
    assert any("factory-job.sh:4" in e and "VERDICT" in e for e in errs)


def test_check_review_past_eof(review_tree):
    _w(review_tree, drift.REVIEW_DOC, REVIEW_OK + "And `factory-job.sh:99`.\n")
    errs = drift.check_review_and_merge()
    assert any("factory-job.sh:99" in e and "5 lines" in e for e in errs)


def test_check_review_unpinned_ref(review_tree):
    _w(review_tree, drift.REVIEW_DOC, REVIEW_OK + "And `factory-job.sh:1`.\n")
    errs = drift.check_review_and_merge()
    assert any("factory-job.sh:1" in e and "not pinned" in e for e in errs)


def test_check_review_stale_pin(review_tree):
    _w(review_tree, drift.REVIEW_DOC, REVIEW_OK.replace(" and `:5` (comment)", ""))
    errs = drift.check_review_and_merge()
    assert errs == ["DEAD REF: JOB_LINE_PINS['5'] is no longer cited by docs/design/review-and-merge.md (remove the pin)"]


def test_check_review_missing_doc(tmp_path: Path):
    _w(tmp_path, drift.JOB_SH, JOB)
    with patch.object(drift, "REPO_ROOT", tmp_path):
        errs = drift.check_review_and_merge()
    assert any("review-and-merge.md" in e for e in errs)


def test_check_review_real_repo():
    assert drift.check_review_and_merge() == []


# ---------------------------------------------------------------------------
# (c) 55a material design claims
# ---------------------------------------------------------------------------

@pytest.fixture
def claims_tree(tmp_path: Path):
    _w(tmp_path, drift.REVIEW_DOC, "1. Runs the factory-71 hard Claude APPROVE gate\n7. `guest=fail|blocked`\n"
                                   "### Design-impact gate (factory-97)\n")
    _w(tmp_path, drift.MERGE_SH, "# factory-71 hard merge gate\ngrep -qE 'guest=(fail|blocked)'\n"
                                 "$PY -m factory.docs.cli design-impact --base x\n")
    _w(tmp_path, drift.JOB_SH, 'PROMPT="... Design-impact gate (factory-97, docs/design/review-and-merge.md) ..."\n')
    _w(tmp_path, drift.ARCH_DOC, "│   ├── factory-flags.yaml   # Feature flags (2 flags)\n")
    _w(tmp_path, drift.FLAGS_YAML, "version: 1\na: off\nb: on\n")
    with patch.object(drift, "REPO_ROOT", tmp_path):
        yield tmp_path


def test_check_claims_ok(claims_tree):
    assert drift.check_design_claims() == []


def test_check_claims_code_no_longer_implements(claims_tree):
    _w(claims_tree, drift.MERGE_SH, "# factory-71 hard merge gate\n")
    errs = drift.check_design_claims()
    assert any("guest-suite" in e and drift.MERGE_SH in e for e in errs)


def test_check_claims_doc_dropped_claim(claims_tree):
    _w(claims_tree, drift.REVIEW_DOC, "7. `guest=fail|blocked`\n")
    errs = drift.check_design_claims()
    assert any("factory-71" in e and "no longer says" in e for e in errs)


def test_check_claims_design_impact_gate_removed(claims_tree):
    """factory-97: dropping the merge-script gate or the review-prompt rule is drift."""
    _w(claims_tree, drift.MERGE_SH, "# factory-71 hard merge gate\ngrep -qE 'guest=(fail|blocked)'\n")
    _w(claims_tree, drift.JOB_SH, 'PROMPT="READ-ONLY code review"\n')
    errs = drift.check_design_claims()
    assert any("factory-97 design-impact merge gate" in e and drift.MERGE_SH in e for e in errs)
    assert any("factory-97 design-impact review prompt" in e and drift.JOB_SH in e for e in errs)


def test_check_claims_false_claim_returns(claims_tree):
    p = claims_tree / drift.REVIEW_DOC
    p.write_text(p.read_text() + "The script does not verify the verdict.\n")
    errs = drift.check_design_claims()
    assert any("does not verify the verdict" in e for e in errs)


def test_check_claims_flag_count(claims_tree):
    _w(claims_tree, drift.FLAGS_YAML, "version: 1\na: off\nb: on\nc: off\n")
    errs = drift.check_design_claims()
    assert any("says 2 flags" in e and "has 3" in e for e in errs)


def test_check_claims_real_repo():
    assert drift.check_design_claims() == []


# ---------------------------------------------------------------------------
# check() / CLI / shell wrapper
# ---------------------------------------------------------------------------

def test_check_real_repo_ok(capsys):
    assert drift.check() == 0
    assert "OK" in capsys.readouterr().out


def test_check_returns_2_on_drift(tmp_path: Path, capsys):
    _w(tmp_path, drift.FLAGS_YAML, "version: 1\nkill_switch: on\n")
    with patch.object(drift, "REPO_ROOT", tmp_path):
        assert drift.check() == 2
    assert "DRIFT:" in capsys.readouterr().err


def test_main_usage():
    assert drift.main([]) == 1
    assert drift.main(["bogus"]) == 1


def _env():
    return {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "FACTORY_PYTHON": sys.executable}


def test_cli_module_invocation():
    r = subprocess.run([sys.executable, "-W", "error", "-m", "factory.docs.cli", "check"],
                       cwd=REPO_ROOT, capture_output=True, text=True, env=_env())
    assert r.returncode == 0, r.stderr


def test_shell_wrapper():
    r = subprocess.run([str(REPO_ROOT / "ops" / "hermes" / "docs-drift-check.sh")],
                       capture_output=True, text=True, env=_env())
    assert r.returncode == 0, r.stderr
    assert "OK" in r.stdout


def test_factory_job_wires_gate_into_trc():
    """factory-job.sh runs the gate after pytest and folds a failure into trc."""
    job = (REPO_ROOT / drift.JOB_SH).read_text()
    i_tests = job.index('-m pytest -q -p no:cacheprovider "${TARGETS[@]}"; } >')
    i_gate = job.index("-m factory.docs.cli check")
    i_pr = job.index("if [ $trc -eq 0 ]; then\n  vis=")
    assert i_tests < i_gate < i_pr
    assert "trc=$drc" in job[i_gate:i_pr]
