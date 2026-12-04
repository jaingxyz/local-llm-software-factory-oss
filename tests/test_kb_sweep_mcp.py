"""Tests for garvis-mcp registration template and SKILL.md.

These tests validate the proposed registration template and skill
documentation without requiring the actual MCP server module (which
is deferred to a future card).

Rules:
- Use ONLY a tmp_path fake memory tree — NEVER touch the real ~/code/garvis-memory.
- Personal data: class P — local engines only (strands, hermes).
  No personal data is committed to this repository.
"""
from __future__ import annotations

import sys
import re
from pathlib import Path

import pytest

# Ensure factory package is importable
_FACTORY_DIR = str(Path(__file__).resolve().parent.parent)
if _FACTORY_DIR not in sys.path:
    sys.path.insert(0, _FACTORY_DIR)

# Paths relative to repo root
REGISTRATION_TEMPLATE = (
    Path(__file__).resolve().parent.parent
    / "ops" / "hermes" / "garvis-mcp" / "registration-template.md"
)
SKILL_MD = (
    Path(__file__).resolve().parent.parent
    / "ops" / "hermes" / "skills" / "garvis" / "SKILL.md"
)
S6_M2_DOCS = (
    Path(__file__).resolve().parent.parent / "docs" / "s6-m2.md"
)
FACTORY_FLAGS = (
    Path(__file__).resolve().parent.parent / "config" / "factory-flags.yaml"
)


# =============================================================================
# Registration template tests
# =============================================================================


class TestRegistrationTemplate:
    """Validate the garvis-mcp registration template."""

    def test_file_exists(self):
        """The registration template must exist."""
        assert REGISTRATION_TEMPLATE.exists(), (
            "ops/hermes/garvis-mcp/registration-template.md is missing"
        )

    def test_no_broad_permissions(self):
        """The template must NOT propose broad command permissions."""
        content = REGISTRATION_TEMPLATE.read_text()
        assert "command(python)" not in content
        assert "command(rm)" not in content
        assert "command(cat)" not in content
        assert "command(find)" not in content
        assert "command(stat)" not in content
        assert "command(grep)" not in content
        assert "command(date)" not in content

    def test_defers_mcp_server(self):
        """The template must state the MCP server is deferred."""
        content = REGISTRATION_TEMPLATE.read_text()
        assert "deferred" in content.lower()

    def test_cron_script_is_bare_filename(self):
        """Hermes rejects absolute/~ --script paths: it must be a bare name under ~/.hermes/scripts/."""
        content = REGISTRATION_TEMPLATE.read_text()
        scripts = re.findall(r'--script\s+"([^"]+)"', content)
        assert scripts, "template must contain a --script argument"
        for script in scripts:
            assert not script.startswith(("/", "~")), f"absolute --script rejected by Hermes: {script}"
            assert "/" not in script, f"--script must be a bare filename: {script}"
            assert " " not in script, f"--script must not embed arguments: {script}"
            assert (REGISTRATION_TEMPLATE.parent / script).is_file(), (
                f"wrapper {script} referenced by the template is missing"
            )

    def test_cron_first_deployment_is_dry_run(self):
        """The first cron entry in the template must install the dry-run wrapper."""
        content = REGISTRATION_TEMPLATE.read_text()
        scripts = re.findall(r'--script\s+"([^"]+)"', content)
        assert scripts[0] == "garvis-sweep-cron-dryrun.sh"
        wrapper = (REGISTRATION_TEMPLATE.parent / scripts[0]).read_text()
        assert re.search(r'garvis-sweep\.sh"\s+--dry-run\s*$', wrapper, re.M)

    def test_cron_uses_only_verified_options(self):
        """Only options that `hermes cron create` actually accepts (no --args)."""
        content = REGISTRATION_TEMPLATE.read_text()
        verified = {"--name", "--no-agent", "--script", "--deliver"}
        assert "--args" not in content
        blocks = re.findall(r"hermes cron create \d\S*(.*?)(?:\n#\s*\n|\Z)", content, re.S)
        assert len(blocks) == 2
        for block in blocks:
            for opt in re.findall(r"(?<![\w-])(--[a-z][a-z-]*)", block):
                assert opt in verified, f"unverified hermes cron option: {opt}"

    def test_cron_no_repeat_1(self):
        """The cron entry must NOT use --repeat 1 (runs once, not scheduled)."""
        content = REGISTRATION_TEMPLATE.read_text()
        assert "--repeat 1" not in content

    def test_mentions_mcp_tools(self):
        """The template must mention the MCP tools."""
        content = REGISTRATION_TEMPLATE.read_text()
        assert "get_preferences" in content
        assert "recall" in content
        assert "remember" in content
        assert "supersede" in content

    def test_mentions_feature_flag(self):
        """The template must mention the feature flag."""
        content = REGISTRATION_TEMPLATE.read_text()
        assert "kb_sweep" in content

    def test_rollback_wording(self):
        """The template must NOT say 'not yet written to disk' for rollback."""
        content = REGISTRATION_TEMPLATE.read_text()
        assert "not yet written to disk" not in content, (
            "Rollback wording should not say 'not yet written to disk'"
        )

    def test_mentions_memory_types(self):
        """The template must list all 5 memory types."""
        content = REGISTRATION_TEMPLATE.read_text()
        for subdir in ["policy", "preference", "fact", "episodic", "trace"]:
            assert subdir in content, f"Memory type '{subdir}' missing from template"


# =============================================================================
# SKILL.md tests
# =============================================================================


class TestSkillMd:
    """Validate the garvis SKILL.md."""

    def test_file_exists(self):
        """SKILL.md must exist."""
        assert SKILL_MD.exists(), "ops/hermes/skills/garvis/SKILL.md is missing"

    def test_memory_types_table_format(self):
        """The memory-types table has a header, a separator and exactly 5 type rows."""
        lines = SKILL_MD.read_text().splitlines()
        start = next(i for i, l in enumerate(lines) if l.startswith("## Memory types"))
        table = []
        for line in lines[start + 1:]:
            if line.startswith("## "):
                break
            if line.strip():
                if table and not line.strip().startswith("|"):
                    break
                table.append(line.strip())
        assert all(row.startswith("|") and row.endswith("|") for row in table), table
        header, sep, *rows = table
        assert "Type" in header
        assert set(sep.replace("|", "").strip()) <= {"-", " "}
        types = [r.split("|")[1].strip() for r in rows]
        assert types == ["policy", "preference", "fact", "episodic", "trace"]

    def test_no_garbled_summary(self):
        """Summary must say the MCP server is deferred."""
        content = SKILL_MD.read_text()
        assert "deferred" in content.lower(), "SKILL.md summary should mention the MCP server is deferred"
        assert "wires up four" not in content, "Summary should not claim to wire up four tools"

    def test_mentions_all_tools(self):
        """SKILL.md must mention all 4 MCP tools."""
        content = SKILL_MD.read_text()
        for tool in ["get_preferences", "recall", "remember", "supersede"]:
            assert tool in content, f"Tool '{tool}' missing from SKILL.md"

    def test_mentions_cron_sweep(self):
        """SKILL.md must mention the cron sweep."""
        content = SKILL_MD.read_text()
        assert "garvis-sweep.sh" in content

    def test_mentions_vip_otp(self):
        """SKILL.md must mention VIP/OTP blocking."""
        content = SKILL_MD.read_text()
        assert "VIP" in content
        assert "OTP" in content

    def test_mentions_feature_flag(self):
        """SKILL.md must mention the feature flag."""
        content = SKILL_MD.read_text()
        assert "kb_sweep" in content


# =============================================================================
# docs/s6-m2.md tests
# =============================================================================


class TestS6M2Docs:
    """Validate docs/s6-m2.md."""

    def test_file_exists(self):
        """docs/s6-m2.md must exist."""
        assert S6_M2_DOCS.exists(), "docs/s6-m2.md is missing"

    def test_content(self):
        """docs/s6-m2.md must contain expected content."""
        content = S6_M2_DOCS.read_text()
        assert "mcp" in content.lower()
        assert "sweep" in content.lower()
        assert "kb_sweep" in content

    def test_mentions_all_memory_types(self):
        """docs/s6-m2.md must list all 5 memory types."""
        content = S6_M2_DOCS.read_text()
        for subdir in ["policy", "preference", "fact", "episodic", "trace"]:
            assert subdir in content, f"Memory type '{subdir}' missing from s6-m2.md"


# =============================================================================
# Factory flags tests
# =============================================================================


class TestFactoryFlags:
    """Validate config/factory-flags.yaml."""

    def test_kb_sweep_key_exists(self):
        """factory-flags.yaml must contain kb_sweep."""
        content = FACTORY_FLAGS.read_text()
        assert "kb_sweep" in content

    def test_kb_sweep_is_off(self):
        """kb_sweep is off (factory-56a: factory build/ship decoupled)."""
        content = FACTORY_FLAGS.read_text()
        assert "kb_sweep: off" in content

    def test_kb_sweep_with_comment_parses_off(self):
        """kb_sweep with a trailing comment must parse as off."""
        content = FACTORY_FLAGS.read_text()
        # Match on the key itself (not just substring) to skip the header
        # comment that mentions kb_sweep but doesn't define it.
        for line in content.splitlines():
            if line.startswith("kb_sweep:"):
                assert "#" in line, "kb_sweep line should have a trailing comment"
                # Actually parse the value: strip comment first, then extract value
                stripped = line.split("#")[0]
                val = stripped.split(":")[-1].strip()
                assert val == "off", f"Expected 'off', got '{val}' from line: {line}"
                break
