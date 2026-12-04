"""factory-103: the opt-in :8000 Rapid-MLX LaunchAgent (ops/setup/launchagents/rapidmlx.plist.template).

All offline: fake launchctl, isolated HOME under tmp_path, fixture model-endpoints.yaml. Nothing is loaded into
the real launchd domain and no real plist is read or written.
"""
import plistlib
from pathlib import Path

import yaml

from tests.test_launchagents import ENDPOINTS, _calls, _load, _run, _setup

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "ops" / "setup" / "launchagents" / "rapidmlx.plist.template"
LABEL = "com.example.rapidmlx"
MAIN_ENDPOINTS = ENDPOINTS.replace("    model: big-model\n", "    model: big-model\n    context_limit: 131072\n")


def test_template_renders_with_home_substituted(tmp_path):
    """Rendering the template the way launchagents.sh does yields a valid plist with HOME in every path."""
    home = "$HOME"
    text = TEMPLATE.read_text()
    for k, v in dict(HOME=home, LABEL=LABEL, PORT=8000, LAUNCHER="rapid-mlx", LOG_FILE="serve.log",
                     SERVE_ARGS="big-model --port 8000 --no-spec-decode --context-length 131072").items():
        text = text.replace(f"@{k}@", str(v))
    assert "@" not in text.replace("<?xml", "")  # no unfilled @PLACEHOLDER@
    d = plistlib.loads(text.encode())
    assert d["Label"] == LABEL and d["RunAtLoad"] is True and d["KeepAlive"] is True
    assert f"exec {home}/.local/bin/rapid-mlx serve big-model --port 8000" in d["ProgramArguments"][2]
    assert d["EnvironmentVariables"]["PATH"].startswith(f"{home}/.local/bin:")
    assert "8001" not in text and "chotu" not in text


def test_skipped_without_opt_in(tmp_path):
    home, la, env, log = _setup(tmp_path, endpoints=MAIN_ENDPOINTS)
    out = _run(env, "--dry-run")
    assert f"{LABEL}: SKIPPED — opt-in" in out
    assert f"would create {la}/{LABEL}.plist" not in out
    out = _run(env)
    assert not (la / f"{LABEL}.plist").exists()
    assert not [c for c in _calls(log) if c[-1].endswith(f"{LABEL}.plist")]


def test_dry_run_lists_it_only_with_opt_in_and_never_chotu(tmp_path):
    home, la, env, log = _setup(tmp_path, endpoints=MAIN_ENDPOINTS)
    out = _run(env, "--dry-run", "--with-rapidmlx")
    assert f"[dry-run] {LABEL}: would create {la}/{LABEL}.plist (model big-model on :8000" in out
    assert "com.example.rapidmlx-chotu: SKIPPED" in out
    assert "rapidmlx-chotu: would" not in out
    assert list(la.iterdir()) == [] and _calls(log) == []


def test_opt_in_creates_from_config_and_never_installs_chotu(tmp_path):
    home, la, env, log = _setup(tmp_path, endpoints=MAIN_ENDPOINTS)
    _run(env, "--with-rapidmlx")
    d = _load(la / f"{LABEL}.plist")
    assert d["RunAtLoad"] is True and d["KeepAlive"] is True
    assert (f"exec {home}/.local/bin/rapid-mlx serve big-model --port 8000 --no-spec-decode "
            "--context-length 131072 >> /tmp/rapidmlx/serve.log") in d["ProgramArguments"][2]
    assert not (la / "com.example.rapidmlx-chotu.plist").exists()
    assert not [c for c in _calls(log) if "rapidmlx-chotu" in " ".join(c)]
    assert [c for c in _calls(log) if c[0] == "bootstrap" and c[2] == str(la / f"{LABEL}.plist")]


def test_existing_plist_never_rewritten_or_reloaded(tmp_path):
    home, la, env, log = _setup(tmp_path, endpoints=MAIN_ENDPOINTS)
    existing = plistlib.dumps({"Label": LABEL, "ProgramArguments": ["/bin/true"], "RunAtLoad": True,
                               "KeepAlive": True})
    (la / f"{LABEL}.plist").write_bytes(existing)
    out = _run(env, "--with-rapidmlx")
    assert f"{LABEL}: exists; left alone" in out
    assert (la / f"{LABEL}.plist").read_bytes() == existing
    assert not list(la.glob(f"{LABEL}.plist.bak-*"))
    assert not [c for c in _calls(log) if c[0] in ("bootstrap", "bootout") and LABEL + ".plist" in c[-1]
                and "chotu" not in c[-1]]


def test_missing_context_limit_is_skipped_not_guessed(tmp_path):
    home, la, env, log = _setup(tmp_path)  # fixture :8000 endpoint has no context_limit
    out = _run(env, "--with-rapidmlx")
    assert f"{LABEL}: SKIPPED —" in out and "model/context" in out
    assert not (la / f"{LABEL}.plist").exists()


def test_repo_config_and_setup_agree_on_context_length():
    """One documented :8000 context length: config, SETUP's serve command and the Hermes cap agree (131072)."""
    cfg = yaml.safe_load((ROOT / "config" / "model-endpoints.yaml").read_text())
    assert cfg["endpoints"]["rapid-mlx-local"]["context_limit"] == 131072
    setup = (ROOT / "docs" / "SETUP.md").read_text()
    assert "--port 8000 --no-spec-decode --context-length 131072" in setup
    assert "--port 8000 --no-spec-decode --context-length 262144" not in setup
    assert "context_limit: 131072" in setup
    from factory.engine import hermes_context_cap
    assert hermes_context_cap._CONTEXT_LENGTH == cfg["endpoints"]["rapid-mlx-local"]["context_limit"]


def test_setup_has_concrete_install_steps():
    setup = (ROOT / "docs" / "SETUP.md").read_text()
    assert "https://github.com/NousResearch/hermes-agent" in setup
    assert "scripts/install.sh | bash" in setup
    assert "$HOME/.hermes/hermes-agent/venv/bin/hermes" in setup
    assert "pip install 'rapid-mlx==0.15.7'" in setup
    assert "ln -sf ~/.rapid-mlx/bin/rapid-mlx ~/.local/bin/rapid-mlx" in setup
    assert "ops/setup/launchagents.sh --dry-run --with-rapidmlx" in setup
    assert "Install Hermes Agent per its upstream instructions" not in setup
    assert "does not script the Rapid-MLX install" not in setup


def test_inkling_choice_writes_inkling_agent_only(tmp_path):
    """FACTORY_MODEL_ID/FACTORY_MODEL_CONTEXT for the Inkling choice => inkling label + launcher, Qwen plist untouched."""
    home, la, env, log = _setup(tmp_path, endpoints=MAIN_ENDPOINTS)
    env["FACTORY_MODEL_ID"] = "mlx-community/Inkling-2-Mini-4bit"
    env["FACTORY_MODEL_CONTEXT"] = "65536"
    out = _run(env, "--with-rapidmlx")
    assert "com.example.rapidmlx-inkling: created" in out
    d = _load(la / "com.example.rapidmlx-inkling.plist")
    assert d["Label"] == "com.example.rapidmlx-inkling"
    assert f"exec {home}/.local/bin/rapid-mlx-inkling serve mlx-community/Inkling-2-Mini-4bit --port 8000" in d["ProgramArguments"][2]
    assert "--context-length 65536" in d["ProgramArguments"][2]
    assert ">> /tmp/rapidmlx/serve-inkling.log" in d["ProgramArguments"][2]
    assert not (la / "com.example.rapidmlx.plist").exists()
    assert not [c for c in _calls(log) if c[0] == "bootstrap" and "com.example.rapidmlx.plist" in c[-1]]


def test_inkling_choice_leaves_existing_qwen_agent_alone(tmp_path):
    """Existing Qwen plist + inkling choice => Qwen plist left byte-identical, inkling agent created."""
    home, la, env, log = _setup(tmp_path, endpoints=MAIN_ENDPOINTS)
    existing = plistlib.dumps({"Label": LABEL, "ProgramArguments": ["/bin/true"], "RunAtLoad": True,
                               "KeepAlive": True})
    (la / f"{LABEL}.plist").write_bytes(existing)
    env["FACTORY_MODEL_ID"] = "mlx-community/Inkling-2-Mini-4bit"
    env["FACTORY_MODEL_CONTEXT"] = "65536"
    _run(env, "--with-rapidmlx")
    assert (la / f"{LABEL}.plist").read_bytes() == existing
    assert (la / "com.example.rapidmlx-inkling.plist").exists()


def test_qwen_choice_leaves_existing_inkling_agent_alone(tmp_path):
    """Existing inkling plist + Qwen choice => inkling plist left byte-identical, Qwen agent created."""
    home, la, env, log = _setup(tmp_path, endpoints=MAIN_ENDPOINTS)
    existing = plistlib.dumps({"Label": "com.example.rapidmlx-inkling", "ProgramArguments": ["/bin/true"],
                               "RunAtLoad": True, "KeepAlive": True})
    (la / "com.example.rapidmlx-inkling.plist").write_bytes(existing)
    _run(env, "--with-rapidmlx")
    assert (la / "com.example.rapidmlx-inkling.plist").read_bytes() == existing
    assert (la / f"{LABEL}.plist").exists()


def test_choice_from_factory_model_env_file(tmp_path):
    """FACTORY_MODEL_ID/CONTEXT from ~/.hermes/factory-model.env (not env vars) drives the choice."""
    home, la, env, log = _setup(tmp_path, endpoints=MAIN_ENDPOINTS)
    env.pop("FACTORY_MODEL_ID", None); env.pop("FACTORY_MODEL_CONTEXT", None)
    env_file = home / ".hermes" / "factory-model.env"
    env_file.parent.mkdir(parents=True, exist_ok=True)
    env_file.write_text("FACTORY_MODEL_ID=mlx-community/Inkling-2-Mini-4bit\nFACTORY_MODEL_CONTEXT=65536\n")
    _run(env, "--with-rapidmlx")
    assert (la / "com.example.rapidmlx-inkling.plist").exists()
    assert not (la / f"{LABEL}.plist").exists()


def test_inkling_choice_never_touches_qwen_keepalive(tmp_path):
    """Inkling chosen, Qwen plist exists without KeepAlive => byte-identical, no bootout/bootstrap on it."""
    home, la, env, log = _setup(tmp_path, endpoints=MAIN_ENDPOINTS)
    existing = plistlib.dumps({"Label": LABEL, "ProgramArguments": ["/bin/true"], "RunAtLoad": True})
    (la / f"{LABEL}.plist").write_bytes(existing)
    env["FACTORY_MODEL_ID"] = "mlx-community/Inkling-2-Mini-4bit"
    env["FACTORY_MODEL_CONTEXT"] = "65536"
    _run(env, "--with-rapidmlx")
    assert (la / f"{LABEL}.plist").read_bytes() == existing
    assert not list(la.glob(f"{LABEL}.plist.bak-*"))
    assert not [c for c in _calls(log) if c[0] in ("bootstrap", "bootout") and LABEL + ".plist" in c[-1]]


def test_inkling_default_context_when_only_id_set(tmp_path):
    """Inkling id without context => 65536, not the Qwen endpoint's context_limit."""
    home, la, env, log = _setup(tmp_path, endpoints=MAIN_ENDPOINTS)
    env["FACTORY_MODEL_ID"] = "mlx-community/Inkling-2-Mini-4bit"
    env.pop("FACTORY_MODEL_CONTEXT", None)
    _run(env, "--with-rapidmlx")
    d = _load(la / "com.example.rapidmlx-inkling.plist")
    assert "--context-length 65536" in d["ProgramArguments"][2]
