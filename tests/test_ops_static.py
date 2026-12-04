"""Static checks for ops scripts: bash -n syntax, path isolation, and secret safety."""
import os
import re
import subprocess
import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OPS_DIR = os.path.join(REPO_ROOT, "ops")


def _get_ops_scripts():
    scripts = []
    for root, _, files in os.walk(OPS_DIR):
        for f in files:
            if f.endswith(".sh"):
                scripts.append(os.path.join(root, f))
    return sorted(scripts)


@pytest.mark.parametrize("script_path", _get_ops_scripts())
def test_ops_scripts_syntax(script_path):
    """Every shell script must pass bash -n syntax check."""
    res = subprocess.run(["bash", "-n", script_path], capture_output=True, text=True)
    assert res.returncode == 0, f"Syntax error in {script_path}: {res.stderr}"


@pytest.mark.parametrize("script_path", _get_ops_scripts())
def test_ops_scripts_no_hardcoded_user_paths(script_path):
    """Ops scripts must use $HOME or ~ and not hard-code /Users paths."""
    content = open(script_path, "r", encoding="utf-8").read()
    # Allow comments that mention /Users in doc/tests only if needed, but here we require none.
    matches = re.findall(r"/Users/[a-zA-Z0-9_\.-]+", content)
    assert not matches, f"Hard-coded /Users paths found in {script_path}: {matches}"


@pytest.mark.parametrize("script_path", _get_ops_scripts())
def test_ops_scripts_no_secret_values(script_path):
    """Ops scripts must not contain hard-coded secret keys, tokens, or passwords."""
    content = open(script_path, "r", encoding="utf-8").read()
    patterns = [
        r"(?i)(api[_-]?key|secret[_-]?key|oauth[_-]?token|password)\s*=\s*['\"][a-zA-Z0-9_\-\.]{12,}['\"]",
        r"sk-ant-[a-zA-Z0-9_\-]{20,}",
        r"ghp_[a-zA-Z0-9]{20,}",
        r"BEGIN (RSA|OPENSSH|EC) PRIVATE KEY",
    ]
    for pattern in patterns:
        matches = re.findall(pattern, content)
        assert not matches, f"Secret-looking pattern {pattern} matched in {script_path}: {matches}"


def test_ops_brewfile_contents():
    """ops/Brewfile must exist and specify core factory dependencies."""
    brewfile_path = os.path.join(OPS_DIR, "Brewfile")
    assert os.path.exists(brewfile_path)
    content = open(brewfile_path).read()
    for dep in ("colima", "docker", "docker-compose", "gh", "git", "python@3.14"):
        assert f'brew "{dep}"' in content
    # ripgrep must not be in Brewfile (finding 11: no unrelated packages)
    assert 'brew "ripgrep"' not in content


def test_agy_review_setup_script(tmp_path):
    """ops/setup/agy-review.sh adds read-only command permissions idempotently."""
    setup_script = os.path.join(OPS_DIR, "setup", "agy-review.sh")
    settings_file = tmp_path / "settings.json"
    settings_file.write_text('{"permissions": {"allow": ["command(git status)"]}}\n')
    # Temp HOME: the script backs up into $HOME/factory-backups (never the real home; factory-64's
    # sandboxed test step refuses that write).
    (tmp_path / "home").mkdir()
    env = dict(os.environ, HOME=str(tmp_path / "home"))

    res1 = subprocess.run(["bash", setup_script, str(settings_file)], capture_output=True, text=True, env=env)
    assert res1.returncode == 0
    assert "Updated" in res1.stdout

    import json
    data1 = json.loads(settings_file.read_text())
    allows = data1["permissions"]["allow"]
    assert "command(git status)" in allows
    assert "command(git status:*)" in allows
    assert "command(git log)" in allows
    assert "command(git log:*)" in allows
    assert "command(git diff)" in allows
    assert "command(git diff:*)" in allows
    assert "command(git show)" in allows
    assert "command(git show:*)" in allows
    assert "command(cat)" in allows
    assert "command(cat:*)" in allows
    assert "command(ls)" in allows
    assert "command(ls:*)" in allows
    assert "command(pytest)" in allows
    assert "command(pytest:*)" in allows

    # Second run is idempotent
    res2 = subprocess.run(["bash", setup_script, str(settings_file)], capture_output=True, text=True, env=env)
    assert res2.returncode == 0
    assert "already present" in res2.stdout


def test_agy_review_backup_on_modification(tmp_path):
    """agy-review.sh backs up existing settings.json to ~/factory-backups/ before modifying."""
    setup_script = os.path.join(OPS_DIR, "setup", "agy-review.sh")
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    settings_file = fake_home / "settings.json"
    settings_file.write_text('{"custom_key": "custom_val", "permissions": {"allow": []}}\n')

    env = dict(os.environ, HOME=str(fake_home))
    res = subprocess.run(["bash", setup_script, str(settings_file)], env=env, capture_output=True, text=True)
    assert res.returncode == 0
    assert "Backed up existing settings" in res.stdout

    backups = list((fake_home / "factory-backups").glob("*-agy-settings"))
    assert len(backups) == 1
    backed_up_file = backups[0] / "settings.json"
    assert backed_up_file.exists()
    assert "custom_val" in backed_up_file.read_text()


def test_agy_review_refuses_corrupt_json(tmp_path):
    """agy-review.sh exits non-zero and refuses to overwrite corrupt or invalid JSON."""
    setup_script = os.path.join(OPS_DIR, "setup", "agy-review.sh")
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    settings_file = fake_home / "settings.json"
    corrupt_content = '{\n  "broken": [1, 2, ],\n}\n'
    settings_file.write_text(corrupt_content)

    env = dict(os.environ, HOME=str(fake_home))
    res = subprocess.run(["bash", setup_script, str(settings_file)], env=env, capture_output=True, text=True)
    assert res.returncode != 0
    assert "Error: could not parse existing JSON" in res.stderr
    assert "Refusing to overwrite" in res.stderr
    # Original file must remain untouched
    assert settings_file.read_text() == corrupt_content
