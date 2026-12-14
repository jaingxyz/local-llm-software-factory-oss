# Networked dependency step (deps_install request): factory/runner/deps_install.py and its wiring in
# ops/hermes/factory-requests.py.  Real git on a temp fixture repo with a local bare origin; npm and gh
# are fakes, so no test touches the network.
import importlib.util
import json
import os
import subprocess
from pathlib import Path

import pytest

from factory.runner import deps_install as di

REPO_ROOT = Path(__file__).resolve().parent.parent
CARD = "factory-x1-add-dep"


def _git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True).stdout


def _env_git(monkeypatch, tmp_path):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    (tmp_path / "gitconfig").write_text("[user]\n\tname = T\n\temail = t@example.invalid\n"
                                        "[init]\n\tdefaultBranch = main\n")


@pytest.fixture
def fx(tmp_path, monkeypatch):
    """repo with origin (bare, path ends in owner/name.git), targets config, task file, jobs dir."""
    _env_git(monkeypatch, tmp_path)
    bare = tmp_path / "remotes" / "acme" / "demo.git"
    bare.parent.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "package.json").write_text(json.dumps({"name": "demo", "dependencies": {"left-pad": "1.3.0"}}, indent=2) + "\n")
    (repo / "package-lock.json").write_text(json.dumps({"name": "demo", "lockfileVersion": 3, "packages": {}}) + "\n")
    (repo / ".gitignore").write_text("node_modules/\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")
    _git(repo, "remote", "add", "origin", str(bare))
    _git(repo, "push", "-q", "origin", "main")
    wt_root = tmp_path / "wt"
    cfg = tmp_path / "targets.yaml"
    cfg.write_text(f"default: demo\nworktree_root: {wt_root}\ntargets:\n  demo:\n    path: {repo}\n"
                   f"    gh: acme/demo\n    base: main\n    test_command: 'true'\n")
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    (tasks / f"{CARD}.md").write_text(f"# {CARD}\nRepo: demo\nRound cap: 3\n")
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    return {"tmp": tmp_path, "bare": bare, "repo": repo, "wt": wt_root / CARD, "cfg": cfg,
            "tasks": tasks, "jobs": jobs}


def _npm_adding(added, scripts_line="", touch=None, also_dep=None):
    """Fake npm install: writes the added deps (exact) into package.json and the lockfile."""
    def npm(argv, cwd):
        assert argv[:7] == ["npm", "install", "--save-exact", "--ignore-scripts", "--no-audit", "--no-fund", "--"]
        pj = Path(cwd) / "package.json"
        data = json.loads(pj.read_text())
        for n, v in {**added, **(also_dep or {})}.items():
            data["dependencies"][n] = v
        pj.write_text(json.dumps(data, indent=2) + "\n")
        lock = Path(cwd) / "package-lock.json"
        ld = json.loads(lock.read_text())
        for n, v in added.items():
            ld["packages"][f"node_modules/{n}"] = {"version": v, "resolved": f"https://registry.npmjs.org/{n}/-/{n}-{v}.tgz"}
            ld["packages"]["node_modules/some-transitive"] = {"version": "0.1.0"}
        lock.write_text(json.dumps(ld) + "\n")
        nm = Path(cwd) / "node_modules" / "x"
        nm.mkdir(parents=True, exist_ok=True)
        if touch:
            (Path(cwd) / touch).write_text("changed\n")
        return 0, "added 2 packages\n" + scripts_line
    return npm


def _runner(npm=None, gh="private\n", push=None, calls=None):
    def run(argv, cwd=None, env=None, timeout=600):
        argv = list(argv)
        if calls is not None:
            calls.append((argv, env))
        if argv[0] == "npm" and argv[1] == "install":
            return npm(argv, cwd)
        if argv[0] == "npm" and argv[1] == "view":
            return 0, json.dumps({"license": "MIT", "dist.unpackedSize": 12345})
        if argv[0] == "gh":
            return (0, gh) if gh else (1, "error connecting to api.github.com")
        if argv[0] == "git" and "push" in argv and push is not None:
            return push
        assert argv[0] == "git", f"unexpected command {argv[0]}"
        return di._real_run(argv, cwd, env, timeout)
    return run


def _ctx(fx, run):
    return di.Ctx(tasks_dir=str(fx["tasks"]), jobs_dir=str(fx["jobs"]), targets_config=str(fx["cfg"]),
                  home=str(fx["tmp"]), run=run)


def _req(**kw):
    r = {"id": "dep-1", "action": "deps_install", "card": CARD, "ecosystem": "npm",
         "packages": ["opendal@0.47.0"], "from": "operator", "approved_by": "owner"}
    r.update(kw)
    return r


# --- validation ------------------------------------------------------------------------------

@pytest.mark.parametrize("kw,why", [
    ({"approved_by": None}, "approved_by"),
    ({"approved_by": "  "}, "approved_by"),
    ({"ecosystem": "gem"}, "ecosystem"),
    ({"packages": []}, "packages"),
    ({"packages": "opendal"}, "packages"),
    ({"packages": ["--registry=http://evil"]}, "bad npm package name"),
    ({"packages": ["opendal@^1.0.0"]}, "exact version"),
    ({"packages": ["a; rm -rf /"]}, "bad npm package name"),
    ({"packages": ["opendal", "opendal@1.0.0"]}, "twice"),
    ({"card": "../etc"}, "card"),
])
def test_validate_rejects(kw, why):
    r = _req(**kw)
    if r.get("approved_by") is None:
        r.pop("approved_by")
    assert why in di.validate(r)


def test_validate_accepts_scoped_and_bare_names():
    assert di.validate(_req(packages=["@scope/pkg@1.2.3", "opendal"])) == ""
    assert di.validate(_req(ecosystem="pip", packages=["requests", "PyYAML@6.0.1"])) == ""
    assert di.validate(_req(ecosystem="cargo", packages=["serde@1.0.200"])) == ""


# --- the step --------------------------------------------------------------------------------

def test_valid_npm_request_branch_missing_creates_branch_commits_and_pushes(fx):
    calls = []
    run = _runner(npm=_npm_adding({"opendal": "0.47.0"}), calls=calls)
    msg = di.apply(_req(), _ctx(fx, run))
    wt = fx["wt"]
    assert "created card/" in msg and "push pushed" in msg
    assert _git(wt, "symbolic-ref", "--short", "HEAD").strip() == f"card/{CARD}"
    assert _git(wt, "log", "-1", "--format=%s").strip() == "Add opendal@0.47.0 dependency (networked step)"
    assert set(_git(wt, "show", "--name-only", "--format=", "HEAD").split()) == {"package.json", "package-lock.json"}
    assert _git(fx["bare"], "rev-parse", f"card/{CARD}").strip() == _git(wt, "rev-parse", "HEAD").strip()
    assert _git(fx["bare"], "rev-parse", "main").strip() == _git(fx["repo"], "rev-parse", "main").strip()
    rec = json.loads((fx["jobs"] / f"{CARD}.deps.json").read_text())
    p = rec["installs"][0]["packages"][0]
    assert p == {"name": "opendal", "version": "0.47.0", "license": "MIT", "unpacked_size": 12345}
    assert rec["installs"][0]["approved_by"] == "owner" and rec["installs"][0]["push"] == "pushed"
    npm_env = next(e for a, e in calls if a[:2] == ["npm", "install"])
    assert npm_env["npm_config_ignore_scripts"] == "true"
    assert npm_env["npm_config_registry"] == "https://registry.npmjs.org/"
    assert "GH_TOKEN" not in npm_env and "GITHUB_TOKEN" not in npm_env
    # no round started, no .failed cleared, cap unchanged
    assert (fx["tasks"] / f"{CARD}.md").read_text().endswith("Round cap: 3\n")


def test_unversioned_request_pins_latest_exactly(fx):
    run = _runner(npm=_npm_adding({"opendal": "0.48.1"}))
    msg = di.apply(_req(packages=["opendal"]), _ctx(fx, run))
    assert "opendal@0.48.1" in msg


def _clean_after_reject(fx, head):
    wt = fx["wt"]
    assert _git(wt, "rev-parse", "HEAD").strip() == head
    assert _git(wt, "status", "--porcelain").strip() == ""
    assert not (fx["jobs"] / f"{CARD}.deps.json").exists()


def _head_after_branch(fx):
    """Create the card worktree first (an existing branch), so rejects can be checked against its HEAD."""
    run = _runner()
    di.ensure_worktree(run, di.resolve_where(CARD, f"Repo: demo\n", str(fx["cfg"])), CARD)
    return _git(fx["wt"], "rev-parse", "HEAD").strip()


def test_extra_top_level_dependency_is_rejected_and_reverted(fx):
    head = _head_after_branch(fx)
    run = _runner(npm=_npm_adding({"opendal": "0.47.0"}, also_dep={"sneaky": "1.0.0"}))
    with pytest.raises(di.Rejected, match="unrequested top-level dependencies appeared: sneaky"):
        di.apply(_req(), _ctx(fx, run))
    _clean_after_reject(fx, head)


def test_non_manifest_file_changed_is_rejected_and_reverted(fx):
    head = _head_after_branch(fx)
    run = _runner(npm=_npm_adding({"opendal": "0.47.0"}, touch="src.js"))
    with pytest.raises(di.Rejected, match="files other than the manifest and lockfile changed: src.js"):
        di.apply(_req(), _ctx(fx, run))
    _clean_after_reject(fx, head)
    assert not (fx["wt"] / "src.js").exists()


def test_script_execution_attempt_is_rejected_and_reverted(fx):
    head = _head_after_branch(fx)
    run = _runner(npm=_npm_adding({"opendal": "0.47.0"}, scripts_line="> opendal@0.47.0 postinstall\n> node x.js\n"))
    with pytest.raises(di.Rejected, match="script ran or was attempted"):
        di.apply(_req(), _ctx(fx, run))
    _clean_after_reject(fx, head)


def test_caret_range_instead_of_exact_pin_is_rejected(fx):
    head = _head_after_branch(fx)
    run = _runner(npm=_npm_adding({"opendal": "^0.47.0"}))
    with pytest.raises(di.Rejected, match="not pinned to an exact version"):
        di.apply(_req(packages=["opendal"]), _ctx(fx, run))
    _clean_after_reject(fx, head)


def test_worktree_npmrc_is_refused_before_install(fx):
    _head_after_branch(fx)
    (fx["wt"] / ".npmrc").write_text("registry=http://evil/\n")
    _git(fx["wt"], "add", ".npmrc")
    _git(fx["wt"], "commit", "-q", "-m", "npmrc")
    run = _runner(npm=lambda *a: pytest.fail("npm must not run"))
    with pytest.raises(di.Rejected, match=".npmrc"):
        di.apply(_req(), _ctx(fx, run))


def test_dirty_worktree_is_refused(fx):
    _head_after_branch(fx)
    (fx["wt"] / "wip.txt").write_text("x\n")
    run = _runner(npm=lambda *a: pytest.fail("npm must not run"))
    with pytest.raises(di.Rejected, match="uncommitted changes"):
        di.apply(_req(), _ctx(fx, run))
    assert (fx["wt"] / "wip.txt").exists()


def test_push_failure_undoes_commit_and_rejects(fx):
    head = _head_after_branch(fx)
    run = _runner(npm=_npm_adding({"opendal": "0.47.0"}), push=(1, "! [rejected] card (non-fast-forward)"))
    with pytest.raises(di.Rejected, match="git push .* failed.*commit undone"):
        di.apply(_req(), _ctx(fx, run))
    _clean_after_reject(fx, head)


def test_github_outage_keeps_commit_and_records_pending(fx):
    head = _head_after_branch(fx)
    pings = []
    run = _runner(npm=_npm_adding({"opendal": "0.47.0"}),
                  push=(128, "fatal: unable to access: Could not resolve host: github.com"))
    ctx = _ctx(fx, run)
    ctx.report = lambda c, e, m: pings.append((c, e))
    msg = di.apply(_req(), ctx)
    assert "push pending (GitHub unavailable: network)" in msg
    assert _git(fx["wt"], "rev-parse", "HEAD").strip() != head
    st = json.loads((fx["jobs"] / "github-status.json").read_text())
    assert st["state"] == "down"
    assert pings == [("factory", "needs-action")]
    rec = json.loads((fx["jobs"] / f"{CARD}.deps.json").read_text())
    assert rec["installs"][0]["push"].startswith("pending")


def test_public_repo_is_not_pushed(fx):
    head = _head_after_branch(fx)
    run = _runner(npm=_npm_adding({"opendal": "0.47.0"}), gh="public\n")
    with pytest.raises(di.Rejected, match="not private"):
        di.apply(_req(), _ctx(fx, run))
    _clean_after_reject(fx, head)
    assert "card/" not in _git(fx["bare"], "branch", "--list")


def test_worktree_on_other_branch_is_refused(fx):
    _head_after_branch(fx)
    _git(fx["wt"], "checkout", "-q", "-b", "other")
    run = _runner(npm=lambda *a: pytest.fail("npm must not run"))
    with pytest.raises(di.Rejected, match="not card/"):
        di.apply(_req(), _ctx(fx, run))


# --- other ecosystems: entry checks ----------------------------------------------------------

def test_check_entries_cargo_and_pip():
    pinned = di.check_entries("cargo", {"dependencies:serde": "1"},
                              {"dependencies:serde": "1", "dependencies:opendal": "=0.47.0"},
                              [di.Spec("opendal")])
    assert pinned == {"opendal": "0.47.0"}
    with pytest.raises(di.Rejected, match="existing top-level"):
        di.check_entries("pip", {"requests": "==2.0"}, {"requests": "==2.1", "x": "==1.0"}, [di.Spec("x")])


# --- request processor wiring ----------------------------------------------------------------

def _load_proc(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_HERMES_HOME", str(tmp_path / "hermes-home"))
    spec = importlib.util.spec_from_file_location("factory_requests_deps", REPO_ROOT / "ops" / "hermes" / "factory-requests.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "REPO", str(REPO_ROOT), raising=False)
    return mod


def test_processor_validates_deps_install(tmp_path, monkeypatch):
    mod = _load_proc(tmp_path, monkeypatch)
    (Path(mod.T) / f"{CARD}.md").write_text("# c\nRound cap: 2\n")
    assert mod.validate(_req()) == ""
    r = _req(); r.pop("approved_by")
    assert "approved_by" in mod.validate(r)
    assert "ecosystem" in mod.validate(_req(ecosystem="gem"))
    assert "unknown keys" in mod.validate(_req(round=2))
    assert "unknown card" in mod.validate(_req(card="factory-nope"))


def test_processor_rejects_and_moves_request_without_running(tmp_path, monkeypatch):
    mod = _load_proc(tmp_path, monkeypatch)
    (Path(mod.T) / f"{CARD}.md").write_text("# c\nRound cap: 2\n")
    import yaml
    r = _req(); r.pop("approved_by")
    (Path(mod.RQ) / "dep-1.yaml").write_text(yaml.safe_dump(r))
    monkeypatch.setattr(mod, "report", lambda *a: None)
    monkeypatch.setattr(mod, "auto_scan", lambda *a: [])
    monkeypatch.setattr(mod, "apply_deps_install", lambda r: pytest.fail("must not run"))
    mod.main()
    res = Path(mod.RQ) / "rejected" / "dep-1.yaml.result"
    assert "approved_by" in res.read_text()


def test_processor_waits_while_card_round_runs(tmp_path, monkeypatch):
    mod = _load_proc(tmp_path, monkeypatch)
    (Path(mod.T) / f"{CARD}.md").write_text("# c\nRound cap: 2\n")
    (Path(mod.J)).mkdir(parents=True, exist_ok=True)
    (Path(mod.J) / f"{CARD}.r2.status").write_text("running engine=hermes\n")
    import yaml
    (Path(mod.RQ) / "dep-1.yaml").write_text(yaml.safe_dump(_req()))
    monkeypatch.setattr(mod, "report", lambda *a: None)
    monkeypatch.setattr(mod, "auto_scan", lambda *a: [])
    monkeypatch.setattr(mod, "kill_switch_on", lambda: False)
    monkeypatch.setattr(mod, "apply_deps_install", lambda r: pytest.fail("must not run"))
    mod.main()
    assert (Path(mod.RQ) / "dep-1.yaml").exists()
    assert "running" in json.loads(Path(mod.WAITF).read_text())["dep-1.yaml"]


def test_processor_runs_deps_install_and_records(tmp_path, monkeypatch):
    mod = _load_proc(tmp_path, monkeypatch)
    (Path(mod.T) / f"{CARD}.md").write_text("# c\nRound cap: 2\n")
    import yaml
    (Path(mod.RQ) / "dep-1.yaml").write_text(yaml.safe_dump(_req()))
    monkeypatch.setattr(mod, "report", lambda *a: None)
    monkeypatch.setattr(mod, "auto_scan", lambda *a: [])
    monkeypatch.setattr(mod, "kill_switch_on", lambda: False)
    monkeypatch.setattr(mod, "ps", lambda: [])
    monkeypatch.setattr(mod, "apply_deps_install", lambda r: "added opendal@0.47.0")
    mod.main()
    assert (Path(mod.RQ) / "processed" / "dep-1.yaml.result").read_text().startswith("added opendal")
    assert "accepted dep-1.yaml: added opendal@0.47.0" in Path(mod.LOG).read_text()
