"""Tests for ops/install.sh installer and dry-run execution."""
import os
import stat
import subprocess
import sys
import pytest


def _fake_hermes(fake_home):
    """factory-116: install.sh fails without a Hermes CLI that answers --version. A fake one at
    ~/.local/bin/hermes (upstream v0.23.5 layout) keeps ~/.hermes absent for the dry-run test."""
    h = fake_home / ".local" / "bin" / "hermes"
    h.parent.mkdir(parents=True, exist_ok=True)
    h.write_text("#!/bin/sh\n[ \"$1\" = --version ] && echo 'Hermes Agent v0.23.5'\nexit 0\n")
    h.chmod(0o755)
    return h

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INSTALL_SH = os.path.join(REPO_ROOT, "ops", "install.sh")


def test_install_dry_run_isolated_home(tmp_path):
    """install.sh --dry-run shows diffs and creates NO files in HOME."""
    fake_home = tmp_path / "home"
    fake_home.mkdir()

    hermes = _fake_hermes(fake_home)
    env = dict(os.environ)
    env.pop("HERMES_BIN", None)
    env["HOME"] = str(fake_home)
    # Put a fake brew on PATH that succeeds
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_brew = fake_bin / "brew"
    fake_brew.write_text("#!/bin/sh\nexit 0\n")
    fake_brew.chmod(0o755)
    env["PATH"] = f"{fake_bin}:{env.get('PATH', '')}"
    env["FACTORY_PYTHON"] = sys.executable  # factory-130 model-choice lookup imports factory.model
    env["FACTORY_MODEL_ID"] = "qwen3.6-35b-4bit"  # factory-124 profile step: no :8000 fetch
    env.pop("FACTORY_MODEL_CONTEXT", None)
    env.pop("FACTORY_MODEL_CHOICE", None)

    res = subprocess.run(["bash", INSTALL_SH, "--dry-run"], env=env, capture_output=True, text=True)
    assert res.returncode == 0
    assert "=== [DRY RUN] Factory Ops Installation ===" in res.stdout
    assert "NEW FILE" in res.stdout
    assert "factory-job.sh" in res.stdout
    assert f"Hermes CLI: {hermes}" in res.stdout

    # Must not have created .hermes or factory-backups
    assert not (fake_home / ".hermes").exists()
    assert not (fake_home / "factory-backups").exists()


def test_install_live_isolated_home(tmp_path):
    """install.sh installs files into ~/.hermes/scripts and ~/.hermes/bin and creates backups on rerun."""
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    hermes_dir = fake_home / ".hermes"
    hermes_dir.mkdir()
    _fake_hermes(fake_home)
    # Create sensitive mock files that must NEVER be touched or deleted
    config_file = hermes_dir / "config.yaml"
    config_file.write_text("hermes: secret_config\n")
    secrets_dir = hermes_dir / "secrets"
    secrets_dir.mkdir()
    secret_key = secrets_dir / "token.env"
    secret_key.write_text("SECRET=12345\n")

    env = dict(os.environ)
    env.pop("HERMES_BIN", None)
    env["HOME"] = str(fake_home)
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_brew = fake_bin / "brew"
    fake_brew.write_text("#!/bin/sh\nexit 0\n")
    fake_brew.chmod(0o755)
    env["PATH"] = f"{fake_bin}:{env.get('PATH', '')}"
    env["FACTORY_PYTHON"] = sys.executable  # factory-43d context-cap step needs ruamel.yaml
    env["FACTORY_MODEL_ID"] = "qwen3.6-35b-4bit"  # factory-124 profile step: no :8000 fetch
    env.pop("FACTORY_MODEL_CONTEXT", None)
    env.pop("FACTORY_MODEL_CHOICE", None)

    # factory-78: without --with-git-hooks the repo's shared hooks dir must be left alone.
    hooks_dir = subprocess.run(["git", "-C", REPO_ROOT, "rev-parse", "--path-format=absolute", "--git-path", "hooks"],
                               capture_output=True, text=True).stdout.strip()
    hook = os.path.join(hooks_dir, "pre-commit") if hooks_dir else ""

    def _hook_state():
        if not hook or not os.path.exists(hook):
            return None
        st = os.stat(hook)
        with open(hook, "rb") as fh:
            return (fh.read(), st.st_mtime_ns, st.st_mode)

    hook_before = _hook_state()

    # First run: fresh installation (factory-63: the context-cap step is opt-in)
    res1 = subprocess.run(["bash", INSTALL_SH, "--with-hermes-context-cap"], env=env, capture_output=True, text=True)
    assert res1.returncode == 0
    assert "Factory Ops Installation Complete" in res1.stdout

    scripts_dir = hermes_dir / "scripts"
    bin_dir = hermes_dir / "bin"
    assert (scripts_dir / "factory-job.sh").exists()
    assert (bin_dir / "factory-merge-pr.sh").exists()
    assert (bin_dir / "factory-report.sh").exists()
    assert not (bin_dir / "factory-kanban-sync.sh").exists()  # factory-61: retired, not installed
    assert (bin_dir / "new-round.sh").exists()
    # factory-124: the builder profile is installed, so Hermes rounds take the scoped builder route
    assert (hermes_dir / "profiles" / "factory-builder" / "config.yaml").is_file()

    # Executable permissions check
    assert (scripts_dir / "factory-job.sh").stat().st_mode & stat.S_IXUSR
    assert (bin_dir / "factory-merge-pr.sh").stat().st_mode & stat.S_IXUSR

    # Guard: secrets untouched; config.yaml only gets the factory-43d context-cap keys,
    # after a byte-for-byte backup.
    assert secret_key.read_text() == "SECRET=12345\n"
    assert config_file.read_text() == (
        "hermes: secret_config\nmodel:\n  context_length: 131072\ncompression:\n  threshold_tokens: 98304\n")
    [cap_backup] = hermes_dir.glob("config.yaml-*.factory-43d-backup")
    assert cap_backup.read_text() == "hermes: secret_config\n"

    # Second run: must back up existing files to ~/factory-backups/<ts>-install/
    # Marking different contents in bin vs scripts new-round.sh to verify no overwrite in backup
    (scripts_dir / "new-round.sh").write_text("#!/bin/bash\n# from scripts\n")
    (bin_dir / "new-round.sh").write_text("#!/bin/bash\n# from bin\n")

    res2 = subprocess.run(["bash", INSTALL_SH], env=env, capture_output=True, text=True)
    assert res2.returncode == 0
    # factory-63: host copies edited after the last install are held (diff shown), not overwritten
    assert "HELD: " + str(scripts_dir / "new-round.sh") in res2.stdout
    assert (scripts_dir / "new-round.sh").read_text() == "#!/bin/bash\n# from scripts\n"
    assert "Hermes context cap: skipped (opt-in" in res2.stdout
    # factory-78: pre-commit hook is opt-in; neither run touched the shared .git/hooks
    assert "pre-commit hook: skipped (opt-in: --with-git-hooks)" in res1.stdout
    assert "pre-commit hook: skipped (opt-in: --with-git-hooks)" in res2.stdout
    assert _hook_state() == hook_before
    backups_dir = fake_home / "factory-backups"
    assert backups_dir.exists()
    backup_runs = list(backups_dir.glob("*-install"))
    assert len(backup_runs) == 1
    assert (backup_runs[0] / "scripts" / "factory-job.sh").exists()
    assert (backup_runs[0] / "bin" / "factory-merge-pr.sh").exists()
    # Confirm both copies of new-round.sh were backed up distinctly without overwriting
    assert (backup_runs[0] / "scripts" / "new-round.sh").exists()
    assert (backup_runs[0] / "bin" / "new-round.sh").exists()
    assert "from scripts" in (backup_runs[0] / "scripts" / "new-round.sh").read_text()
    assert "from bin" in (backup_runs[0] / "bin" / "new-round.sh").read_text()
    # factory-130: with no --model / FACTORY_MODEL_CHOICE the installer records the 35B default
    assert (hermes_dir / "factory-model.env").read_text() == (
        "FACTORY_MODEL_ID=qwen3.6-35b-4bit\nFACTORY_MODEL_CONTEXT=131072\n")


# --- factory-130: model choice (--model / FACTORY_MODEL_CHOICE -> ~/.hermes/factory-model.env) ---
MODEL_CHOICE_SH = os.path.join(REPO_ROOT, "ops", "lib", "model_choice.sh")
EXPECTED_MODELS = {
    "qwen35b": ("qwen3.6-35b-4bit", "131072"),
    "inkling2mini": ("mlx-community/Inkling-2-Mini-4bit", "65536"),
    "small": ("qwen3.5-4b-4bit", "65536"),
}


def _choice_env(tmp_path, choice_env=None):
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    env = dict(os.environ)
    env["HOME"] = str(home)
    env.pop("FACTORY_MODEL_CHOICE", None)
    if choice_env is not None:
        env["FACTORY_MODEL_CHOICE"] = choice_env
    return home, env


def _run_choice(tmp_path, flag="", choice_env=None):
    """Source ops/lib/model_choice.sh and do what install.sh does: pick, look up via
    factory/model/served.py, write $HOME/.hermes/factory-model.env (temp HOME)."""
    home, env = _choice_env(tmp_path, choice_env)
    script = ('set -euo pipefail; . "$1"; c=$(model_choice_pick "$2"); '
              'read -r id ctx <<<"$(model_choice_lookup "$3" "$4" "$c")"; '
              'model_choice_write "$HOME/.hermes/factory-model.env" "$id" "$ctx"; echo "$c"')
    res = subprocess.run(["bash", "-c", script, "_", MODEL_CHOICE_SH, flag, sys.executable, REPO_ROOT],
                         env=env, capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    lines = (home / ".hermes" / "factory-model.env").read_text().splitlines()
    return res.stdout.strip(), dict(line.split("=", 1) for line in lines)


@pytest.mark.parametrize("choice", sorted(EXPECTED_MODELS))
def test_model_choice_flag_writes_id_and_context(tmp_path, choice):
    picked, values = _run_choice(tmp_path, flag=choice)
    model_id, ctx = EXPECTED_MODELS[choice]
    assert picked == choice
    assert values == {"FACTORY_MODEL_ID": model_id, "FACTORY_MODEL_CONTEXT": ctx}


def test_model_choice_env_applies_without_flag(tmp_path):
    picked, values = _run_choice(tmp_path, choice_env="inkling2mini")
    assert picked == "inkling2mini"
    assert values == {"FACTORY_MODEL_ID": "mlx-community/Inkling-2-Mini-4bit", "FACTORY_MODEL_CONTEXT": "65536"}


def test_model_choice_flag_wins_over_env(tmp_path):
    picked, values = _run_choice(tmp_path, flag="small", choice_env="inkling2mini")
    assert picked == "small"
    assert values == {"FACTORY_MODEL_ID": "qwen3.5-4b-4bit", "FACTORY_MODEL_CONTEXT": "65536"}


def test_model_choice_default_is_qwen35b(tmp_path):
    picked, values = _run_choice(tmp_path)
    assert picked == "qwen35b"
    assert values == {"FACTORY_MODEL_ID": "qwen3.6-35b-4bit", "FACTORY_MODEL_CONTEXT": "131072"}


def _dry_run(tmp_path, args, choice_env=None):
    home, env = _choice_env(tmp_path, choice_env)
    _fake_hermes(home)
    env.pop("HERMES_BIN", None)
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir(exist_ok=True)
    (fake_bin / "brew").write_text("#!/bin/sh\nexit 0\n")
    (fake_bin / "brew").chmod(0o755)
    env["PATH"] = f"{fake_bin}:{env.get('PATH', '')}"
    env["FACTORY_PYTHON"] = sys.executable
    env["FACTORY_MODEL_ID"] = "qwen3.6-35b-4bit"  # factory-124 profile step: no :8000 fetch
    env.pop("FACTORY_MODEL_CONTEXT", None)
    res = subprocess.run(["bash", INSTALL_SH, "--dry-run", *args], env=env, capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    assert not (home / ".hermes").exists()
    return res.stdout


@pytest.mark.parametrize("args,choice_env,expected", [
    (["--model", "small"], "inkling2mini", "small -> qwen3.5-4b-4bit / 65536"),
    (["--model=inkling2mini"], None, "inkling2mini -> mlx-community/Inkling-2-Mini-4bit / 65536"),
    ([], "small", "small -> qwen3.5-4b-4bit / 65536"),
    ([], None, "qwen35b -> qwen3.6-35b-4bit / 131072"),
])
def test_install_dry_run_reports_model_choice(tmp_path, args, choice_env, expected):
    """install.sh wires --model (flag wins) and FACTORY_MODEL_CHOICE; dry-run writes nothing."""
    out = _dry_run(tmp_path, args, choice_env)
    assert f"Model choice: {expected} (would write " in out


def test_served_choice_cli():
    res = subprocess.run([sys.executable, "-m", "factory.model.served", "choice", "inkling2mini"],
                         cwd=REPO_ROOT, capture_output=True, text=True)
    assert res.returncode == 0
    assert res.stdout.strip() == "mlx-community/Inkling-2-Mini-4bit 65536"


# --- factory-130b: interactive model prompt + bad-value rejection ---
import os as _os
import select as _select
import pty as _pty


def _pty_run(argv, input_text, env, timeout=15):
    master, slave = _pty.openpty()
    proc = subprocess.Popen(argv, stdin=slave, stdout=slave, stderr=slave, env=env, close_fds=True)
    _os.close(slave)
    try:
        _os.write(master, input_text.encode())
    except OSError:
        pass
    out = b""
    while True:
        r, _, _ = _select.select([master], [], [], timeout)
        if not r:
            break
        try:
            chunk = _os.read(master, 4096)
        except OSError:
            break
        if not chunk:
            break
        out += chunk
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
    _os.close(master)
    return proc.returncode, out.decode(errors="replace")


def _prompt_script(tmp_path, flag="", choice_env=None, input_text=""):
    home, env = _choice_env(tmp_path, choice_env)
    script = ('set -euo pipefail; . "$1"; c=$(model_choice_pick "$2"); '
              'read -r id ctx <<<"$(model_choice_lookup "$3" "$4" "$c")"; '
              'model_choice_write "$HOME/.hermes/factory-model.env" "$id" "$ctx"; echo "$c"')
    return _pty_run(["bash", "-c", script, "_", MODEL_CHOICE_SH, flag, sys.executable, REPO_ROOT],
                    input_text, env), home


@pytest.mark.parametrize("answer,expected", [
    ("1\n", "qwen35b"),
    ("2\n", "inkling2mini"),
    ("3\n", "small"),
    ("\n", "qwen35b"),
])
def test_model_prompt_choices(tmp_path, answer, expected):
    (rc, out), home = _prompt_script(tmp_path, input_text=answer)
    assert rc == 0, out
    assert f"Choice [1]:" in out
    assert f"picked {expected}" in out or expected in out
    values = dict(line.split("=", 1) for line in (home / ".hermes" / "factory-model.env").read_text().splitlines())
    assert values == {"FACTORY_MODEL_ID": EXPECTED_MODELS[expected][0],
                      "FACTORY_MODEL_CONTEXT": EXPECTED_MODELS[expected][1]}


def test_model_prompt_invalid_answer_rejected(tmp_path):
    (rc, out), home = _prompt_script(tmp_path, input_text="9\n")
    assert rc != 0
    assert not (home / ".hermes" / "factory-model.env").exists()


def test_model_prompt_skipped_when_not_a_tty(tmp_path):
    home, env = _choice_env(tmp_path)
    script = ('set -euo pipefail; . "$1"; c=$(model_choice_pick ""); '
              'read -r id ctx <<<"$(model_choice_lookup "$3" "$4" "$c")"; '
              'model_choice_write "$HOME/.hermes/factory-model.env" "$id" "$ctx"; echo "$c"')
    res = subprocess.run(["bash", "-c", script, "_", MODEL_CHOICE_SH, "", sys.executable, REPO_ROOT],
                         env=env, capture_output=True, text=True, stdin=subprocess.PIPE)
    assert res.returncode == 0
    assert "Choice [1]:" not in res.stdout
    assert res.stdout.strip().endswith("qwen35b")
    assert (home / ".hermes" / "factory-model.env").read_text() == (
        "FACTORY_MODEL_ID=qwen3.6-35b-4bit\nFACTORY_MODEL_CONTEXT=131072\n")


@pytest.mark.parametrize("flag,choice_env", [
    ("bogus", None),
    ("", "bogus"),
])
def test_install_rejects_bad_choice_and_writes_nothing(tmp_path, flag, choice_env):
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    _fake_hermes(home)
    env = dict(os.environ)
    env["HOME"] = str(home)
    env.pop("FACTORY_MODEL_CHOICE", None)
    if choice_env is not None:
        env["FACTORY_MODEL_CHOICE"] = choice_env
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir(exist_ok=True)
    (fake_bin / "brew").write_text("#!/bin/sh\nexit 0\n")
    (fake_bin / "brew").chmod(0o755)
    env["PATH"] = f"{fake_bin}:{env.get('PATH', '')}"
    env["FACTORY_PYTHON"] = sys.executable
    args = ["--model", flag] if flag else []
    res = subprocess.run(["bash", INSTALL_SH, *args], env=env, capture_output=True, text=True)
    assert res.returncode != 0
    assert "unknown model choice" in (res.stdout + res.stderr).lower() or "invalid model choice" in (res.stdout + res.stderr).lower()
    assert not (home / ".hermes" / "factory-model.env").exists()


# --- factory-130c: re-run replaces model lines, keeps other keys ---
def test_model_choice_rerun_replaces_lines(tmp_path):
    home, env = _choice_env(tmp_path)
    script = ('set -euo pipefail; . "$1"; c=$(model_choice_pick "$2"); '
              'read -r id ctx <<<"$(model_choice_lookup "$3" "$4" "$c")"; '
              'model_choice_write "$HOME/.hermes/factory-model.env" "$id" "$ctx"; echo "$c"')
    fpath = home / ".hermes" / "factory-model.env"
    fpath.parent.mkdir(parents=True)
    fpath.write_text("FACTORY_OTHER=keepme\nFACTORY_MODEL_ID=old\nFACTORY_MODEL_CONTEXT=old\n")
    res = subprocess.run(["bash", "-c", script, "_", MODEL_CHOICE_SH, "qwen35b", sys.executable, REPO_ROOT],
                         env=env, capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    res = subprocess.run(["bash", "-c", script, "_", MODEL_CHOICE_SH, "small", sys.executable, REPO_ROOT],
                         env=env, capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    lines = fpath.read_text().splitlines()
    assert lines.count("FACTORY_MODEL_ID=qwen3.5-4b-4bit") == 1
    assert lines.count("FACTORY_MODEL_CONTEXT=65536") == 1
    assert "FACTORY_OTHER=keepme" in lines
    assert not any(l.startswith("FACTORY_MODEL_ID=old") for l in lines)
    assert not any(l.startswith("FACTORY_MODEL_CONTEXT=old") for l in lines)
