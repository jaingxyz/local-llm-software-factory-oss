"""Tests for config/repos.yaml — structure, approval, visibility, preflight.

Verifies:
  - YAML loads without error
  - status == "approved", approved_by == "the maintainer", approved_on set
  - Every class_p entry has paths
  - Visibility metadata present: public/private lists non-empty and disjoint
  - Preflight refuses agy for a class_p data path and allows agy for
    a code path in the same repo (using tmp_path, no real repos)
  - Preflight refuses agy when worktree is the repo root containing
    class-P data dirs (Finding 1)

Flags in config/factory-flags.yaml stay off; cost caps stay $0.
No network access.
"""
from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml
from factory.runner import hooks

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

REPOS_YAML_PATH = Path(__file__).resolve().parent.parent / "config" / "repos.yaml"


def _write_cost_caps(tmp_path: Path) -> str:
    """Write a minimal cost-caps.yaml and return its path."""
    p = tmp_path / "config" / "cost-caps.yaml"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("# cost-caps.yaml\nversion: 1\n")
    return str(p)


def _write_repos(tmp_path: Path, content: str) -> str:
    """Write a repos.yaml and return its path."""
    p = tmp_path / "config" / "repos.yaml"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content)
    return str(p)


# ---------------------------------------------------------------------------
# Approval checks
# ---------------------------------------------------------------------------

def test_yaml_loads():
    """config/repos.yaml is valid YAML and returns a dict."""
    repos = _load_config()
    assert isinstance(repos, dict)


def test_status_approved():
    """Status must be 'approved' (not DRAFT)."""
    repos = _load_config()
    assert repos.get("status") == "approved"


def test_approved_fields():
    """the maintainer approved this on 2026-10-26."""
    repos = _load_config()
    assert repos.get("approved_by") == "the maintainer"
    assert repos.get("approved_on") == "2026-10-26"


# ---------------------------------------------------------------------------
# class_p completeness
# ---------------------------------------------------------------------------

def test_class_p_entries_have_paths():
    """Every class_p repo entry must list concrete paths."""
    repos = _load_config()
    for entry in repos.get("class_p", {}).get("repos", []):
        assert "paths" in entry and entry["paths"], (
            f"Entry for {entry.get('path')} has no paths")
    for p in repos.get("class_p", {}).get("paths", []):
        assert p, "A top-level class_p path is empty"


# ---------------------------------------------------------------------------
# Visibility metadata
# ---------------------------------------------------------------------------

def test_visibility_present():
    """Visibility section must exist with public and private lists."""
    repos = _load_config()
    vis = repos.get("visibility", {})
    assert "public" in vis and vis["public"], "public list missing"
    assert "private" in vis and vis["private"], "private list missing"


def test_visibility_disjoint():
    """Public and private lists must not overlap."""
    repos = _load_config()
    vis = repos.get("visibility", {})
    public = set(vis.get("public", []))
    private = set(vis.get("private", []))
    assert not (public & private), (
        f"Visibility overlap: {public & private}")


def test_visibility_public_exact():
    """Public repos must match the specified set."""
    repos = _load_config()
    expected = {
        "garvis", "example-messages-mcp", "example-mail-mcp",
        "example-calendar-mcp", "example-messages-app",
    }
    assert set(repos["visibility"]["public"]) == expected


def test_visibility_private_exact():
    """Private repos must match the specified set."""
    repos = _load_config()
    expected = {
        "local-llm-software-factory", "example-android", "example-app",
    }
    assert set(repos["visibility"]["private"]) == expected


# ---------------------------------------------------------------------------
# Preflight: class-P guard with approved config (tmp_path, no real repos)
# ---------------------------------------------------------------------------

@pytest.fixture
def standard_preflight_repo(tmp_path: Path):
    """Setup standard class-P repos.yaml and cost-caps.yaml with mocked REPO_ROOT and COST_CAPS."""
    repo = str(tmp_path / "repo")
    _write_repos(tmp_path, f"""class_p:
  repos:
    - path: {repo}
      paths: [data/]
""")
    cost_caps = _write_cost_caps(tmp_path)
    with patch("factory.flags.REPO_ROOT", str(tmp_path)), \
         patch("factory.s0.killswitch.COST_CAPS", cost_caps):
        yield repo


def test_preflight_refuses_agy_on_class_p_data(standard_preflight_repo):
    """agy should be refused for a class_p data path."""
    rc = hooks.main(
        ["preflight", "--card", "test-rp",
         "--worktree", f"{standard_preflight_repo}/data/x",
         "--engine", "agy"])
    assert rc == 3


def test_preflight_allows_agy_on_class_o_code(standard_preflight_repo):
    """agy is allowed for code (class O) even inside an approved repo."""
    rc = hooks.main(
        ["preflight", "--card", "test-ro",
         "--worktree", f"{standard_preflight_repo}/src",
         "--engine", "agy"])
    assert rc == 0


def test_preflight_refuses_agy_on_repo_root(standard_preflight_repo):
    """When worktree is the repo root (containing class-P data dirs),
    refuse agy (Finding 1)."""
    rc = hooks.main(
        ["preflight", "--card", "test-rr",
         "--worktree", standard_preflight_repo,
         "--engine", "agy"])
    assert rc == 3


# ---------------------------------------------------------------------------
# Open questions
# ---------------------------------------------------------------------------

def test_verify_dirs_question_kept():
    """The 'verify exact dir names' question is preserved."""
    repos = _load_config()
    q = repos.get("open_questions", [])
    assert any("verify" in q_i.lower() for q_i in q), (
        "open_questions must retain the 'verify exact dir names' item")


# ---------------------------------------------------------------------------
# Malformed repos.yaml: fail-closed (Finding 52)
# ---------------------------------------------------------------------------


def test_preflight_refuses_on_malformed_repos_class_p_null(tmp_path):
    """#52: class_p: null => fail-closed (refuses agy even for an unrelated worktree)."""
    _write_repos(tmp_path, "class_p: null\n")
    cost_caps = _write_cost_caps(tmp_path)
    with patch("factory.flags.REPO_ROOT", str(tmp_path)), \
         patch("factory.s0.killswitch.COST_CAPS", cost_caps):
        rc = hooks.main(
            ["preflight", "--card", "test-mal",
             "--worktree", str(tmp_path / "elsewhere"),
             "--engine", "agy"])
        assert rc == 3


def test_preflight_refuses_on_entry_without_path(tmp_path):
    """#52: a class_p repos entry with no path => fail-closed."""
    _write_repos(tmp_path, "class_p:\n  repos:\n    - paths: [data/]\n")
    cost_caps = _write_cost_caps(tmp_path)
    with patch("factory.flags.REPO_ROOT", str(tmp_path)), \
         patch("factory.s0.killswitch.COST_CAPS", cost_caps):
        rc = hooks.main(
            ["preflight", "--card", "test-nopath",
             "--worktree", str(tmp_path / "elsewhere"),
             "--engine", "agy"])
        assert rc == 3


def test_preflight_allows_repo_code_outside_class_p_paths(tmp_path):
    """Worktree under the repo root but outside its class-P paths is class O."""
    repo = str(tmp_path / "repo")
    _write_repos(tmp_path, f"class_p:\n  repos:\n    - path: {repo}\n      paths: [data/]\n")
    cost_caps = _write_cost_caps(tmp_path)
    with patch("factory.flags.REPO_ROOT", str(tmp_path)), \
         patch("factory.s0.killswitch.COST_CAPS", cost_caps):
        rc = hooks.main(
            ["preflight", "--card", "test-src",
             "--worktree", f"{repo}/src",
             "--engine", "agy"])
        assert rc == 0


def test_preflight_refuses_on_string_repos_entry(tmp_path):
    """#52: repos entry that is a string (not dict) => fail-closed."""
    repo = str(tmp_path / "repo")
    _write_repos(tmp_path, f"class_p:\n  repos: \"{repo}\"\n")
    cost_caps = _write_cost_caps(tmp_path)
    with patch("factory.flags.REPO_ROOT", str(tmp_path)), \
         patch("factory.s0.killswitch.COST_CAPS", cost_caps):
        rc = hooks.main(
            ["preflight", "--card", "test-str",
             "--worktree", repo,
             "--engine", "agy"])
        assert rc == 3


def test_preflight_refuses_on_non_list_paths(tmp_path):
    """#52: paths is a string (not list) => fail-closed."""
    repo = str(tmp_path / "repo")
    _write_repos(tmp_path, f"class_p:\n  repos:\n    - path: {repo}\n      paths: \"data/\"\n")
    cost_caps = _write_cost_caps(tmp_path)
    with patch("factory.flags.REPO_ROOT", str(tmp_path)), \
         patch("factory.s0.killswitch.COST_CAPS", cost_caps):
        rc = hooks.main(
            ["preflight", "--card", "test-nl",
             "--worktree", f"{repo}/data/x",
             "--engine", "agy"])
        assert rc == 3


def test_preflight_refuses_worktree_parent_of_class_p_path(tmp_path):
    """#110 11 r3#1: worktree that is a parent of a class-P path is refused."""
    repo = tmp_path / "repo"
    os.makedirs(repo / "data")
    _write_repos(tmp_path, f"class_p:\n  repos:\n    - path: {repo}\n      paths: [data/]\n")
    cost_caps = _write_cost_caps(tmp_path)
    # Worktree is the parent of the repo root (and so of repo/data)
    with patch("factory.flags.REPO_ROOT", str(tmp_path)), \
         patch("factory.s0.killswitch.COST_CAPS", cost_caps):
        rc = hooks.main(
            ["preflight", "--card", "test-parent",
             "--worktree", str(tmp_path),
             "--engine", "agy"])
        assert rc == 3


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _load_config() -> dict:
    """Load the real config/repos.yaml."""
    with open(REPOS_YAML_PATH) as f:
        return yaml.safe_load(f)
