"""factory-56b: the factory path does not name the personal agent.

Scans tracked, non-.bak files under factory/, docs/, README.md,
config/factory-flags.yaml, ops/hermes/factory-job.sh and the scripts it calls
directly (factory-merge-pr.sh, factory-report.sh) (contents AND paths)
for the personal agent's name, case-insensitively. The only allowlisted file
is factory/external_names.py, which holds the external directory / skill /
cron / legacy env names the class-P guards must still recognise.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCOPE = ("factory", "docs", "README.md", "config/factory-flags.yaml",
         "ops/hermes/factory-job.sh",
         # Called directly by factory-job.sh (review 56b r1 finding 1).
         "ops/hermes/factory-merge-pr.sh", "ops/hermes/factory-report.sh")
ALLOWLIST = frozenset({"factory/external_names.py"})
# Built from parts so this test file does not itself trip repo-wide greps.
NAME = "gar" + "vis"


def _tracked_in_scope() -> list[str]:
    out = b""
    try:
        out = subprocess.run(
            ["git", "ls-files", "-z", "--", *SCOPE], cwd=REPO_ROOT,
            capture_output=True, check=True, timeout=30,
        ).stdout
    except (OSError, subprocess.CalledProcessError) as exc:  # pragma: no cover
        pytest.skip(f"git ls-files unavailable: {exc}")
    files = [p for p in out.decode().split("\0") if p]
    # Include working-tree files not yet committed, minus deletions.
    return sorted(p for p in files
                  if not p.endswith(".bak") and (REPO_ROOT / p).is_file())


def test_scope_is_non_empty():
    files = _tracked_in_scope()
    assert "README.md" in files
    assert "config/factory-flags.yaml" in files
    assert "ops/hermes/factory-job.sh" in files
    assert "ops/hermes/factory-merge-pr.sh" in files
    assert "ops/hermes/factory-report.sh" in files
    assert any(f.startswith("factory/") for f in files)
    assert any(f.startswith("docs/") for f in files)


def test_no_personal_agent_name_in_factory_path():
    hits = []
    for rel in _tracked_in_scope():
        if rel in ALLOWLIST:
            continue
        if NAME in rel.lower():
            hits.append(f"{rel}: (path)")
            continue
        try:
            text = (REPO_ROOT / rel).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for n, line in enumerate(text.splitlines(), 1):
            if NAME in line.lower():
                hits.append(f"{rel}:{n}: {line.strip()[:120]}")
    assert not hits, "personal-agent name found on the factory path:\n" + "\n".join(hits)


def test_allowlisted_module_is_the_single_source():
    from factory import external_names

    assert NAME in external_names.KB_DIRNAME
    assert external_names.KB_ROOT_ENV == "KB_MEMORY_ROOT"
