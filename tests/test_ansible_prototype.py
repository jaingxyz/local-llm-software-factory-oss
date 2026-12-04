"""Tests for the Ansible prototype (ops/ansible/).

These tests verify:
  1. The playbook file exists and is valid YAML.
  2. The inventory file exists and is valid.
  3. If ansible-playbook is available, the playbook passes --syntax-check.
  4. Source paths referenced in the playbook (rendered with Jinja) exist on disk.
  5. The playbook enforces --check mode and command tasks are read-only probes.

If ansible is not installed, test 3 and the --check runs are skipped with a marker, but
file-existence and YAML/INI checks always run.
"""
import os
import subprocess

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ANSIBLE_DIR = os.path.join(REPO_ROOT, "ops", "ansible")
SITE_YML = os.path.join(ANSIBLE_DIR, "site.yml")
HOSTS = os.path.join(ANSIBLE_DIR, "hosts")


def _has_ansible():
    """Return True if ansible-playbook is on PATH."""
    return subprocess.run(
        ["which", "ansible-playbook"],
        capture_output=True,
    ).returncode == 0


TASK_KEYWORDS = {
    "name", "when", "loop", "vars", "register", "changed_when", "failed_when",
    "ignore_errors", "check_mode", "notify", "tags", "become", "listen",
}


def _load_plays():
    import yaml
    with open(SITE_YML) as f:
        return yaml.safe_load(f)


def _tasks(play):
    return list(play.get("pre_tasks") or []) + list(play.get("tasks") or [])


def _collect_source_paths(plays):
    """Render every controller-side source path in the playbook with Jinja,
    using the play vars, playbook_dir, ansible_env.HOME and each loop item.
    lookup('file', X) is captured rather than executed."""
    jinja2 = pytest.importorskip("jinja2")
    import yaml
    env = jinja2.Environment(undefined=jinja2.StrictUndefined)
    env.filters["from_yaml"] = yaml.safe_load
    found = []

    def lookup(kind, path, *a, **kw):
        if kind == "file":
            found.append(path)
        return ""

    def render(value, ctx):
        return env.from_string(value).render(lookup=lookup, **ctx)

    for play in plays:
        ctx = {"playbook_dir": ANSIBLE_DIR,
               "ansible_env": {"HOME": os.environ.get("HOME", "$HOME")}}
        for k, v in (play.get("vars") or {}).items():
            ctx[k] = render(v, ctx) if isinstance(v, str) else v
        for task in _tasks(play):
            module = next((k for k in task if k not in TASK_KEYWORDS), None)
            args = task.get(module) if module else None
            if not isinstance(args, dict):
                continue
            for item in task.get("loop") or [None]:
                tctx = dict(ctx, item=item)
                if module.endswith(("copy", "slurp")) and isinstance(args.get("src"), str):
                    # factory-132: an optional slurp (failed_when: false) reads the host's own
                    # state (~/.hermes/factory-model.env), which may be absent; skip it.
                    if not (module.endswith("slurp") and task.get("failed_when") is False):
                        found.append(render(args["src"], tctx))
                exprs = [args.get("content")] + list((task.get("vars") or {}).values())
                for expr in exprs:
                    if isinstance(expr, str) and "lookup(" in expr:
                        render(expr, tctx)
    return [os.path.normpath(p) for p in found]


# ── Always-run tests (no ansible required) ────────────────────────────────

class TestAnsibleFilesExist:
    """Tests that always run, regardless of ansible availability."""

    def test_site_yml_exists(self):
        assert os.path.isfile(SITE_YML), f"Playbook not found: {SITE_YML}"

    def test_hosts_inventory_exists(self):
        assert os.path.isfile(HOSTS), f"Inventory not found: {HOSTS}"

    def test_site_yml_is_valid_yaml(self):
        """Verify the playbook is parseable YAML (even without ansible)."""
        import yaml
        content = open(SITE_YML).read()
        docs = list(yaml.safe_load_all(content))
        assert len(docs) >= 1, "Playbook contains no valid YAML documents"
        assert isinstance(docs[0], list), "Playbook root must be a list of plays"

    def test_hosts_inventory_is_valid_ini(self):
        """Verify the inventory is parseable INI-style."""
        content = open(HOSTS).read()
        assert "[localhost]" in content, "Inventory must define [localhost] group"

    def test_source_paths_exist(self):
        """Every controller-side source path (copy/slurp src, lookup('file'))
        must resolve to an existing file. Catches wrong paths without ansible."""
        paths = _collect_source_paths(_load_plays())
        # 1 Brewfile slurp + 2 scripts/ copies + 4 bin/ copies + 1 plist lookup,
        # + factory-132: model-endpoints.yaml and rapidmlx.plist.template lookups.
        assert len(paths) >= 10, f"expected >= 10 source paths, resolved only {paths}"
        assert any(p.endswith("/ops/setup/launchagents/rapidmlx.plist.template") for p in paths), paths
        assert any(p.endswith("/config/model-endpoints.yaml") for p in paths), paths
        missing = [p for p in paths if not os.path.isfile(p)]
        assert not missing, f"source paths that do not exist: {missing}"

    def test_source_path_check_catches_bad_path(self):
        """Regression for the r3 bug: an ops/ops/ templates_dir must be detected."""
        plays = _load_plays()
        for play in plays:
            if "templates_dir" in (play.get("vars") or {}):
                play["vars"]["templates_dir"] = "{{ playbook_dir }}/../ops/setup/launchagents"
        paths = _collect_source_paths(plays)
        bad = [p for p in paths if not os.path.isfile(p)]
        assert any("/ops/ops/setup/launchagents/" in p for p in bad), paths

    def test_command_tasks_are_read_only_probes(self):
        """No shell tasks; every command task must be a read-only probe that
        runs in check mode (check_mode: false) and never reports a change."""
        for play in _load_plays():
            for task in _tasks(play):
                assert "shell" not in task and "ansible.builtin.shell" not in task, task
                if "command" in task or "ansible.builtin.command" in task:
                    assert task.get("changed_when") is False, task
                    assert task.get("check_mode") is False, task

    def test_no_hardcoded_user_paths(self):
        """Inventory and playbook should not hardcode $HOME"""
        content = open(SITE_YML).read() + open(HOSTS).read()
        # The inventory uses ansible_env.HOME; the playbook should too.
        # Hardcoded $HOME is a minor issue (finding 11).
        assert "$HOME" not in content, (
            "Hardcoded user path '$HOME' found in playbook or inventory. "
            "Use ansible_env.HOME instead."
        )

    def test_check_mode_guard_exists(self):
        """The playbook must enforce --check via a pre_tasks guard."""
        content = open(SITE_YML).read()
        assert "ansible_check_mode" in content, (
            "Playbook must enforce --check mode via ansible_check_mode in pre_tasks."
        )
        assert "MUST be run with --check" in content, (
            "Playbook must contain a clear warning about --check requirement."
        )


# ── factory-132: Rapid-MLX + chosen model's LaunchAgent play ──────────────
# The play is run offline by a tiny interpreter (set_fact, assert, slurp, when, loop) with
# Ansible-native Jinja semantics; other modules are only recorded, never executed. Its plist is
# compared with what ops/setup/launchagents.sh --with-rapidmlx writes for the same inputs.

RAPIDMLX_PLAY = "Install Rapid-MLX and the chosen model's LaunchAgent"
QWEN = "com.example.rapidmlx"
INKLING = "com.example.rapidmlx-inkling"


class _PlayFailed(Exception):
    pass


def _rapidmlx_play():
    plays = [p for p in _load_plays() if p.get("name") == RAPIDMLX_PLAY]
    assert len(plays) == 1, "site.yml must have exactly one Rapid-MLX model service play"
    return plays[0]


def _run_rapidmlx_play(home, env):
    """Run the Rapid-MLX play for HOME=home and controller env `env`; returns [(module, args)]."""
    import base64
    import re
    from urllib.parse import urlsplit

    import yaml
    jinja2 = pytest.importorskip("jinja2")
    nativetypes = pytest.importorskip("jinja2.nativetypes")
    # keep_trailing_newline: Ansible's templar preserves trailing newlines too.
    jenv = nativetypes.NativeEnvironment(undefined=jinja2.StrictUndefined, keep_trailing_newline=True)
    jenv.filters.update(
        from_yaml=yaml.safe_load,
        b64decode=lambda s: base64.b64decode(s).decode(),
        regex_findall=lambda s, pat: re.findall(pat, s),
        urlsplit=lambda u, part: getattr(urlsplit(u), part),
    )
    jenv.tests.update(match=lambda s, pat: re.match(pat, s) is not None,
                      search=lambda s, pat: re.search(pat, s) is not None)

    def lookup(kind, arg):
        if kind == "env":
            return env.get(arg, "")
        assert kind == "file", kind
        with open(arg) as f:
            return f.read().rstrip()  # Ansible's file lookup strips trailing whitespace

    def render(value, ctx):
        if isinstance(value, str):
            return jenv.from_string(value).render(lookup=lookup, **ctx) if "{" in value else value
        if isinstance(value, dict):
            return {k: render(v, ctx) for k, v in value.items()}
        if isinstance(value, list):
            return [render(v, ctx) for v in value]
        return value

    def truthy(expr, ctx):
        return bool(jenv.compile_expression(expr)(lookup=lookup, **ctx))

    play = _rapidmlx_play()
    ctx = {"playbook_dir": ANSIBLE_DIR, "ansible_env": {"HOME": str(home)}, "ansible_check_mode": True}
    for k, v in (play.get("vars") or {}).items():
        ctx[k] = render(v, ctx)
    actions = []
    for task in _tasks(play):
        if "when" in task and not truthy(task["when"], ctx):
            continue
        module = next(k for k in task if k not in TASK_KEYWORDS and k != "fail_msg")
        for item in task.get("loop") or [None]:
            tctx = dict(ctx, item=render(item, ctx)) if item is not None else ctx
            if module.endswith("set_fact"):
                ctx.update({k: render(v, ctx) for k, v in task[module].items()})
                continue
            if module.endswith("assert"):
                for cond in task[module]["that"]:
                    if not truthy(cond, ctx):
                        raise _PlayFailed(f"{task['name']}: {cond}")
                continue
            args = render(task[module], tctx)
            result = {}
            if module.endswith("slurp"):
                try:
                    with open(args["src"], "rb") as f:
                        result = {"content": base64.b64encode(f.read()).decode()}
                except OSError:
                    if task.get("failed_when") is not False:
                        raise
                    result = {"failed": True}
            actions.append((module, args))
            if task.get("register"):
                ctx[task["register"]] = result
    return actions


def _helper_plist(tmp_path, endpoints, model_id=None, model_ctx=None, env_file=None):
    """(home, label -> bytes) written by launchagents.sh --with-rapidmlx for these inputs."""
    from tests.test_launchagents import _run, _setup
    home, la, env, _log = _setup(tmp_path, endpoints=endpoints)
    if model_id is not None:
        env["FACTORY_MODEL_ID"], env["FACTORY_MODEL_CONTEXT"] = model_id, model_ctx or ""
    if env_file is not None:
        (home / ".hermes").mkdir(parents=True, exist_ok=True)
        (home / ".hermes" / "factory-model.env").write_text(env_file)
    _run(env, "--with-rapidmlx")
    plists = {p.name[:-len(".plist")]: p.read_bytes() for p in la.glob("com.example.rapidmlx*.plist")}
    return home, env, plists


def _by_module(actions, suffix):
    return [args for module, args in actions if module.endswith(suffix)]


MAIN_ENDPOINTS = """MODEL_ENDPOINT: rapid-mlx-local
endpoints:
  rapid-mlx-local:
    base_url: http://127.0.0.1:8000/v1
    model: big-model
    context_limit: 131072
  chotu-local:
    base_url: http://127.0.0.1:8001/v1
    model: qwen3-small-4bit
"""


class TestRapidMlxModelService:
    """factory-132: the playbook installs Rapid-MLX and the chosen model's agent like the helper."""

    def _compare(self, tmp_path, label, **kw):
        import plistlib
        home, env, helper = _helper_plist(tmp_path, MAIN_ENDPOINTS, **kw)
        assert list(helper) == [label], helper
        actions = _run_rapidmlx_play(home, env)
        copies = _by_module(actions, "copy")
        assert [c["dest"] for c in copies] == [f"{home}/Library/LaunchAgents/{label}.plist"]
        ours = copies[0]["content"].encode()
        assert ours == helper[label], "playbook plist differs from launchagents.sh output"
        assert plistlib.loads(ours)["Label"] == label
        return home, actions

    def test_qwen_from_endpoint_matches_helper(self, tmp_path):
        home, actions = self._compare(tmp_path, QWEN)
        [pip] = _by_module(actions, "pip")
        assert pip["name"] == "rapid-mlx==0.15.7"
        assert pip["virtualenv"] == f"{home}/.rapid-mlx"
        assert pip["virtualenv_command"] == "/opt/homebrew/bin/python3.12 -m venv"
        links = [a for a in _by_module(actions, "file") if a.get("state") == "link"]
        assert links == [{"src": f"{home}/.rapid-mlx/bin/rapid-mlx", "dest": f"{home}/.local/bin/rapid-mlx",
                          "state": "link", "force": True}]

    def test_inkling_from_env_matches_helper_and_skips_qwen(self, tmp_path):
        home, actions = self._compare(tmp_path, INKLING, model_id="mlx-community/Inkling-2-Mini-4bit",
                                      model_ctx="65536")
        [pip] = _by_module(actions, "pip")
        assert pip["name"] == "rapid-mlx==1.1.3" and pip["virtualenv"] == f"{home}/.rapid-mlx-1.1.3"
        links = [a for a in _by_module(actions, "file") if a.get("state") == "link"]
        assert [(a["src"], a["dest"]) for a in links] == [
            (f"{home}/.rapid-mlx-1.1.3/bin/rapid-mlx", f"{home}/.local/bin/rapid-mlx-inkling")]
        # Nothing in the play touches the other model's agent, venv or launcher.
        touched = repr(actions)
        assert f"{QWEN}.plist" not in touched and "/.rapid-mlx/" not in touched
        assert "/.local/bin/rapid-mlx'" not in touched

    def test_inkling_without_context_defaults_to_65536_like_helper(self, tmp_path):
        self._compare(tmp_path, INKLING, model_id="mlx-community/Inkling-2-Mini-4bit", model_ctx="")

    def test_choice_from_factory_model_env_file_matches_helper(self, tmp_path):
        self._compare(tmp_path, INKLING, env_file=(
            "OTHER=1\nFACTORY_MODEL_ID='mlx-community/Inkling-2-Mini-4bit'\nFACTORY_MODEL_CONTEXT=\"65536\"\n"))

    def test_qwen_env_choice_never_names_inkling_paths(self, tmp_path):
        home, actions = self._compare(tmp_path, QWEN, model_id="qwen3.6-35b-4bit", model_ctx="131072")
        # Paths and package only (the template's own comment mentions both labels).
        touched = [a for m, a in actions if not m.endswith("copy")] + [_by_module(actions, "copy")[0]["dest"]]
        assert "inkling" not in repr(touched).lower() and "1.1.3" not in repr(touched)

    def test_missing_context_stops_instead_of_guessing(self, tmp_path):
        from tests.test_launchagents import _setup
        home, _la, env, _log = _setup(tmp_path)  # :8000 endpoint without context_limit
        with pytest.raises(_PlayFailed, match="isdigit"):
            _run_rapidmlx_play(home, env)

    def test_unsafe_model_id_stops(self, tmp_path):
        from tests.test_launchagents import _setup
        home, _la, env, _log = _setup(tmp_path, endpoints=MAIN_ENDPOINTS)
        env["FACTORY_MODEL_ID"], env["FACTORY_MODEL_CONTEXT"] = "bad model; rm", "65536"
        with pytest.raises(_PlayFailed, match="match"):
            _run_rapidmlx_play(home, env)

    def test_agent_written_only_when_missing_and_never_loaded(self):
        """copy force: false never rewrites an existing plist (the helper leaves it alone);
        no launchctl, command or shell task in the play."""
        play = _rapidmlx_play()
        copies = [t["ansible.builtin.copy"] for t in _tasks(play) if "ansible.builtin.copy" in t]
        assert copies and all(c.get("force") is False for c in copies)
        text = repr(play)
        assert "launchctl" not in text
        for task in _tasks(play):
            assert not any(k.endswith(("command", "shell")) for k in task), task

    def test_play_is_after_the_check_mode_guard(self):
        names = [p.get("name") for p in _load_plays()]
        assert names[0] == "Enforce check mode"
        assert RAPIDMLX_PLAY in names[1:]




# ── Ansible-dependent tests (skipped when ansible is not installed) ───────

@pytest.mark.skipif(not _has_ansible(), reason="ansible-playbook not installed")
class TestAnsiblePrototype:
    """Tests that require ansible-playbook (skipped when not available)."""

    @classmethod
    def setup_class(cls):
        """Verify playbook files exist."""
        assert os.path.isfile(SITE_YML), f"Playbook not found: {SITE_YML}"
        assert os.path.isfile(HOSTS), f"Inventory not found: {HOSTS}"

    def test_playbook_syntax_check(self):
        """ansible-playbook --syntax-check must pass."""
        result = subprocess.run(
            ["ansible-playbook", "--syntax-check", "-i", HOSTS, SITE_YML],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, (
            f"Syntax check failed:\nstdout: {result.stdout}\nstderr: {result.stderr}"
        )

    def test_playbook_check_mode_only(self):
        """The playbook MUST run successfully with --check (no actual changes)."""
        result = subprocess.run(
            ["ansible-playbook", "-i", HOSTS, SITE_YML, "--check"],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, (
            f"Check mode failed:\nstdout: {result.stdout}\nstderr: {result.stderr}"
        )

    def test_playbook_diff_mode(self):
        """The playbook should produce diffs with --diff (no actual changes)."""
        result = subprocess.run(
            ["ansible-playbook", "-i", HOSTS, SITE_YML, "--check", "--diff"],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, (
            f"Diff mode failed:\nstdout: {result.stdout}\nstderr: {result.stderr}"
        )
