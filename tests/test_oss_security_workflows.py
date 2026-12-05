"""Public security workflow templates: export mapping, SHA pins, least privilege."""
from __future__ import annotations

import re
from pathlib import Path

import pytest

import factory.export_pipeline as ep

REPO = Path(__file__).resolve().parents[1]
OSS = REPO / "ops" / "oss"
WORKFLOWS = sorted(p.name for p in OSS.glob("*.yml") if p.name != "dependabot.yml")


def test_every_public_workflow_template_is_exported():
    mapped = dict(ep.EXPORT_TEMPLATES)
    for name in WORKFLOWS:
        assert mapped.get(f"ops/oss/{name}") == f".github/workflows/{name}", name


@pytest.mark.parametrize("name", ["codeql.yml", "semgrep.yml", "scorecard.yml"])
def test_security_scanners_present(name):
    assert name in WORKFLOWS


@pytest.mark.parametrize("name", WORKFLOWS)
def test_workflow_actions_are_sha_pinned(name):
    text = (OSS / name).read_text(encoding="utf-8")
    uses = re.findall(r"(?m)^\s+(?:- )?uses:\s*(\S+)", text)
    assert uses, name
    for ref in uses:
        assert re.search(r"@[0-9a-f]{40}$", ref), f"{name}: {ref}"


@pytest.mark.parametrize("name", WORKFLOWS)
def test_workflow_default_token_is_read_only(name):
    text = (OSS / name).read_text(encoding="utf-8")
    top = re.search(r"(?m)^permissions:[ \t]*(.*)$", text)
    assert top, f"{name}: no top-level permissions"
    if top.group(1).strip():
        assert top.group(1).strip() == "read-all", name
    else:
        assert re.search(r"(?m)^permissions:\n  contents: read\n", text), name
    assert "pull_request_target" not in text, name


def test_codeql_covers_repo_languages():
    text = (OSS / "codeql.yml").read_text(encoding="utf-8")
    for lang in ("python", "rust", "actions"):
        assert f"language: {lang}" in text, lang


def test_dependabot_entries_all_have_cooldown():
    text = (OSS / "dependabot.yml").read_text(encoding="utf-8")
    assert text.count("package-ecosystem:") == text.count("cooldown:")
