from pathlib import Path

import pytest

from factory import targets
from factory.targets import UnknownTargetError, resolve


@pytest.fixture(autouse=True)
def fake_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    return tmp_path


def test_bare_default_name_keeps_flat_worktree(fake_home):
    t = resolve("local-llm-software-factory", card="c1")
    assert t.gh == "jaingxyz/local-llm-software-factory"
    assert t.base == "main"
    assert t.test_command == "pytest -q tests"
    assert t.path == fake_home / "code" / "local-llm-software-factory"
    assert t.worktree_dir == fake_home / "code" / "factory-wt" / "c1"


def test_owner_slug_for_other_target_uses_nested_worktree(fake_home):
    t = resolve("jaingxyz/plumerize", card="c2")
    assert t.name == "plumerize"
    assert "npm ci --ignore-scripts" in t.test_command
    assert t.worktree_dir == fake_home / "code" / "factory-wt" / "plumerize" / "c2"


def test_trailing_dot_is_accepted():
    assert resolve("local-llm-software-factory.").name == "local-llm-software-factory"
    assert resolve("jaingxyz/plumerize.").name == "plumerize"


@pytest.mark.parametrize("value", ["sample-app-app", "", ".", "jaingxyz/", "plumerize/extra"])
def test_unlisted_repo_is_rejected(value):
    with pytest.raises(UnknownTargetError):
        resolve(value)


def test_unknown_owner_is_rejected():
    with pytest.raises(UnknownTargetError):
        resolve("someoneelse/plumerize")


def test_cli_prints_fields_and_refuses_unknown(capsys):
    assert targets.main(["resolve", "plumerize", "--card", "c3"]) == 0
    out = capsys.readouterr().out
    for key in ("path:", "gh: jaingxyz/plumerize", "base: main", "test_command:", "worktree_dir:"):
        assert key in out
    assert targets.main(["resolve", "someoneelse/plumerize"]) == 2
    assert "refused" in capsys.readouterr().err


def test_config_file_is_in_repo():
    assert Path(targets.CONFIG_PATH).is_file()


def test_plumerize_setup_command_and_offline_test_command(capsys):
    t = resolve("jaingxyz/plumerize", card="c4")
    assert t.setup_command == "npm ci --ignore-scripts --no-audit --no-fund"
    assert "node_modules/vitest/package.json" in t.test_command
    assert t.test_command.endswith("node_modules/.bin/vitest run")
    assert targets.main(["resolve", "plumerize", "--card", "c4"]) == 0
    assert "setup_command: npm ci" in capsys.readouterr().out


def test_default_target_has_no_setup_command():
    assert resolve("local-llm-software-factory").setup_command == ""
