"""Tests for the controller flag loader (factory-42a).

Verifies:
- Legacy values (off, shadow, on) map correctly to S7 modes (launchd, rust-shadow, rust).
- The committed default (launchd) is returned when the flag is absent.
- Unknown values fall back to launchd.
"""
from __future__ import annotations

import pytest

from factory.flags import get_controller_mode


def _make_flags(tmp_path, **kwargs):
    """Write a minimal factory-flags.yaml and return its path."""
    import yaml
    defaults = {
        "version": 1,
        "kill_switch": "off",
    }
    defaults.update(kwargs)
    path = tmp_path / "factory-flags.yaml"
    path.write_text(yaml.safe_dump(defaults))
    return path


class TestLegacyMapping:
    """Legacy flag values map to the correct S7 controller mode."""

    def test_off_maps_to_launchd(self, tmp_path):
        flags = _make_flags(tmp_path, controller="off")
        assert get_controller_mode(str(flags)) == "launchd"

    def test_shadow_maps_to_rust_shadow(self, tmp_path):
        flags = _make_flags(tmp_path, controller="shadow")
        assert get_controller_mode(str(flags)) == "rust-shadow"

    def test_on_maps_to_rust(self, tmp_path):
        flags = _make_flags(tmp_path, controller="on")
        assert get_controller_mode(str(flags)) == "rust"


class TestNewValues:
    """New S7 controller values pass through unchanged."""

    def test_launchd_passes_through(self, tmp_path):
        flags = _make_flags(tmp_path, controller="launchd")
        assert get_controller_mode(str(flags)) == "launchd"

    def test_rust_shadow_passes_through(self, tmp_path):
        flags = _make_flags(tmp_path, controller="rust-shadow")
        assert get_controller_mode(str(flags)) == "rust-shadow"

    def test_rust_passes_through(self, tmp_path):
        flags = _make_flags(tmp_path, controller="rust")
        assert get_controller_mode(str(flags)) == "rust"


class TestDefault:
    """When the controller flag is absent, the default is launchd."""

    def test_missing_flag_returns_launchd(self, tmp_path):
        flags = _make_flags(tmp_path)  # no controller key
        assert get_controller_mode(str(flags)) == "launchd"

    def test_missing_file_returns_launchd(self):
        assert get_controller_mode("/nonexistent/path.yaml") == "launchd"


class TestUnknownFallback:
    """Unknown values fall back to launchd."""

    def test_invalid_value_falls_back_to_launchd(self, tmp_path):
        flags = _make_flags(tmp_path, controller="bogus")
        assert get_controller_mode(str(flags)) == "launchd"

    def test_bare_on_yaml_maps_to_rust(self, tmp_path):
        """YAML 1.1 parses bare on as True; _norm converts True to 'on',
        which maps to 'rust'.  Write a literal bare 'on' (no quotes) so
        the YAML parser actually returns True, exercising the _norm path."""
        path = tmp_path / "factory-flags.yaml"
        path.write_text("version: 1\ncontroller: on\n")
        assert get_controller_mode(str(path)) == "rust"
