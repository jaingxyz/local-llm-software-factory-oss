"""Factory skills integration (docs/design/skills-hub-and-spoke.md).

The skills themselves live in a separate repository (see config/factory-skills.lock) with their own tests, evals and
validator. This file tests the factory side: choice and fallback, budgets, prompt wiring, the pinned fetch at install,
blank-HOME install and what the OSS export carries. Routing tests use tests/fixtures/factory-skills (the real
frontmatter, placeholder text); one test fetches the real pinned release and checks it end to end when it is reachable."""
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from factory.runner import skill_packs as sp

REPO = Path(__file__).resolve().parents[1]
FIX = REPO / "tests" / "fixtures" / "factory-skills"
LOCK = REPO / "config" / "factory-skills.lock"
NOHOME = Path("/nonexistent-home")
ENV = {"HOME": str(NOHOME), "FACTORY_SKILLS_DIR": str(FIX), "FACTORY_SKILL_FULL_SET": "off"}  # chooser mode
FULL = {"HOME": str(NOHOME), "FACTORY_SKILLS_DIR": str(FIX), "FACTORY_SKILL_FULL_SET": "on"}     # the default config
SPOKES = ["factory-ui-web", "factory-mobile", "factory-security-build", "factory-python", "factory-rust",
          "factory-ops", "factory-debugging"]
REVIEWERS = ["factory-review-core", "factory-diff-security", "factory-ui-review"]
UI_TASK = "## Goal\nBuild the settings page: a responsive dashboard UI with CSS in static/app.css and templates/index.html.\n"
OPS_TASK = "## Goal\nAdd an Ansible role and a launchd plist for the model service, with a shell script to install it.\n"
DOCS_TASK = "## Goal\nUpdate docs/design/factory-design-consolidated.md section 5 wording.\n"
BUG_TASK = "## Goal\nFix the stall detector regression in factory/runner/stall.py; add a failing test first.\n"


@pytest.fixture(scope="module")
def catalog():
    return sp.load_catalog(FIX)


def _spokes(catalog):
    return [s for s in catalog if s.kind == "spoke"]


def _build(task, call=None, round_num=1, engine="hermes", env=None, prior=None):
    return sp.choose_builder(card="c1", round_num=round_num, task=task, files=sp.files_from_text(sp.signal_text(task)),
                             engine=engine, repo=REPO, home=NOHOME, env=env or dict(ENV), call_model=call,
                             model_info=lambda: ("m", 65536), prior=prior)


def _names(rec):
    return [u["name"] for u in rec["skills"]]


def test_fixture_catalog_has_the_expected_skills(catalog):
    assert sorted(s.name for s in catalog) == sorted(["factory-hub"] + SPOKES + REVIEWERS)
    assert [s.name for s in catalog if s.kind == "hub"] == ["factory-hub"]
    assert sorted(s.name for s in catalog if s.kind == "reviewer") == sorted(REVIEWERS)


def test_no_skill_text_is_vendored_in_the_factory_repo():
    assert not (REPO / "skills").exists()
    for p in FIX.rglob("*.md"):
        assert "test fixture" in p.read_text(), p


# --- parsing + choice + fallback ---------------------------------------------------------------------------------------

def test_parse_choice_variants(catalog):
    sps = _spokes(catalog)
    a = '{"spokes": [{"name": "factory-ops", "reason": "ansible"}, {"name": "python", "reason": "py"}, {"name": "nope"}]}'
    assert sp.parse_choice(a, sps) == [("factory-ops", "ansible"), ("factory-python", "py")]
    assert sp.parse_choice("<think>x {y}</think>\n```json\n" + a + "\n```", sps)[0][0] == "factory-ops"
    assert sp.parse_choice('{"spokes": []}', sps) == []
    assert len(sp.parse_choice(json.dumps({"spokes": [{"name": n} for n in SPOKES]}), sps, 2)) == 2


@pytest.mark.parametrize("bad", ["", "no json", "{bad json}", '{"spokes": "x"}', '{"other": 1}',
                                 '{"spokes": [{"name": "nope"}, {"name": "factory-hub"}]}',
                                 '{"spokes": [{"name": "factory-review-core"}]}'])
def test_parse_choice_rejects_unusable(bad, catalog):
    with pytest.raises(sp.ChoiceError):
        sp.parse_choice(bad, _spokes(catalog))


def test_hermes_choice_recorded_with_hub_always():
    ans = json.dumps({"spokes": [{"name": "factory-ops", "reason": "ansible role"}]})
    rec = _build(OPS_TASK, call=lambda p: ans)
    assert rec["source"] == "hermes" and rec["model"] == "m"
    assert _names(rec) == ["factory-hub", "factory-ops"]
    assert rec["skills"][1]["reason"] == "ansible role" and rec["tokens"] <= rec["ceiling_tokens"]
    assert "factory-ops" in rec["block"] and "Factory rules (always on)" in rec["block"]


def test_hermes_choice_none_still_has_hub():
    rec = _build(DOCS_TASK, call=lambda p: '{"spokes": []}')
    assert rec["source"] == "hermes" and _names(rec) == ["factory-hub"]


@pytest.mark.parametrize("call", [lambda p: "", lambda p: "garbage", lambda p: (_ for _ in ()).throw(OSError("down")),
                                  lambda p: (_ for _ in ()).throw(TimeoutError("slow")),
                                  lambda p: '{"spokes":[{"name":"zzz"}]}'])
def test_fallback_to_rules_when_choice_missing_or_invalid(call):
    rec = _build(UI_TASK, call=call)
    assert rec["source"] == "rules (fallback)" and rec["fallback_reason"]
    assert _names(rec)[0] == "factory-hub" and "factory-ui-web" in _names(rec)


def test_at_most_two_spokes_even_if_hermes_asks_for_more():
    ans = json.dumps({"spokes": [{"name": n} for n in SPOKES]})
    assert len(_names(_build(UI_TASK, call=lambda p: ans))) == 3


def test_rules_give_different_cards_different_skills():
    env = {**ENV, "FACTORY_SKILL_PACKS_CHOOSER": "rules"}
    ui = _names(_build(UI_TASK, env=env))
    ops = _names(_build(OPS_TASK, env=env))
    docs = _names(_build(DOCS_TASK, env=env))
    bug = _names(_build(BUG_TASK, env=env))
    assert docs == ["factory-hub"]
    assert "factory-ui-web" in ui and "factory-ops" in ops and "factory-debugging" in bug
    assert "factory-ui-web" not in ops + docs + bug


def test_standing_rules_boilerplate_does_not_trigger_spokes():
    card = ("# card\nRepo: x. Data class: O.\nEngine: hermes.\nNever print secrets or .env values. Do not touch the token, "
            "workflow or cron settings.\n\n" + DOCS_TASK + "\n## Out of scope\nno workflows\n")
    env = {**ENV, "FACTORY_SKILL_PACKS_CHOOSER": "rules"}
    assert _names(_build(card, env=env)) == ["factory-hub"]


def test_fix_round_reuses_first_choice_and_adds_debugging():
    first = _build(UI_TASK, call=lambda p: json.dumps({"spokes": [{"name": "factory-ui-web", "reason": "page"}]}))
    rec = _build(UI_TASK, round_num=2, prior=first, call=lambda p: pytest.fail("no second model call"))
    assert rec["reused_from_round"] == 1 and rec["source"].endswith("(reused)")
    assert _names(rec) == ["factory-hub", "factory-ui-web", "factory-debugging"]


def test_claude_builder_gets_the_full_variant_local_gets_condensed():
    ans = json.dumps({"spokes": [{"name": "factory-ops", "reason": "r"}]})
    local = _build(OPS_TASK, call=lambda p: ans, engine="hermes")
    claude = _build(OPS_TASK, call=lambda p: ans, engine="claude")
    assert "# Ops: full notes" not in local["block"] and "# Ops: full notes" in claude["block"]
    assert claude["tokens"] > local["tokens"]


def test_over_ceiling_drops_spoke_not_hub(tmp_path):
    import shutil
    big = tmp_path / "skills"
    shutil.copytree(FIX, big)
    with open(big / "factory-ops" / "SKILL.md", "a") as f:
        f.write("word " * 10000)  # far over the 7,000-token ceiling
    rec = _build(OPS_TASK, env={**ENV, "FACTORY_SKILLS_DIR": str(big), "FACTORY_SKILL_PACKS_CHOOSER": "rules"})
    assert _names(rec) == ["factory-hub"] and rec["dropped"] and rec["dropped"][0]["name"] == "factory-ops"
    assert rec["tokens"] <= rec["ceiling_tokens"]


def _padded_fixture(tmp_path):
    """The fixture tree with every spoke (and its Claude reference) near its real size."""
    import shutil
    big = tmp_path / "skills"
    shutil.copytree(FIX, big)
    for n in SPOKES:
        with open(big / n / "SKILL.md", "a") as f:
            f.write("word " * 380)   # ~ 450 tokens, like the real spokes
        with open(big / n / "references" / "claude.md", "a") as f:
            f.write("word " * 600)   # the Claude variant is larger
    return big


def test_claude_builder_is_not_capped_by_the_local_context_share(tmp_path):
    big = _padded_fixture(tmp_path)
    env = {**ENV, "FACTORY_SKILLS_DIR": str(big)}
    ans = json.dumps({"spokes": [{"name": "factory-ui-web"}, {"name": "factory-ops"}]})
    claude = _build(UI_TASK, call=lambda p: ans, engine="claude", env=env)
    assert claude["source"] == "hermes" and _names(claude) == ["factory-hub", "factory-ui-web", "factory-ops"]
    assert claude["ceiling_tokens"] == 16000
    # a small served window: the local share caps the local builder, never the Claude builder
    small = lambda: ("m", 16384)   # noqa: E731
    claude = sp.choose_builder(card="c1", round_num=1, task=UI_TASK, files=[], engine="claude", repo=REPO, home=NOHOME,
                               env=env, call_model=lambda p: ans, model_info=small)
    local = sp.choose_builder(card="c1", round_num=1, task=UI_TASK, files=[], engine="hermes", repo=REPO, home=NOHOME,
                              env=env, call_model=lambda p: ans, model_info=small)
    share = int(16384 * 0.12)
    assert claude["ceiling_tokens"] == 16000 and claude["tokens"] > share
    assert local["tokens"] <= local["ceiling_tokens"] <= share and local["ceiling_tokens"] >= 500


def test_chooser_failures_of_any_kind_fall_back_to_rules():
    import http.client
    for exc in (http.client.IncompleteRead(b""), AttributeError("x"), TypeError("y"), RuntimeError("z")):
        rec = _build(UI_TASK, call=lambda p, e=exc: (_ for _ in ()).throw(e))
        assert rec["source"] == "rules (fallback)" and "factory-ui-web" in _names(rec) and _names(rec)[0] == "factory-hub"
    rec = _build(UI_TASK, call=lambda p: "[1, 2]")   # valid JSON that is not an object
    assert rec["source"] == "rules (fallback)"


def test_loopback_request_ignores_proxies_and_refuses_redirects(monkeypatch):
    import http.server
    import threading
    hits = []

    class H(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            hits.append(self.path)
            self.send_response(302)
            self.send_header("Location", "http://example.invalid/steal")
            self.end_headers()

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")   # a dead proxy: must be ignored, not used
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    try:
        with pytest.raises(Exception):
            sp._loopback_chat(f"http://127.0.0.1:{srv.server_port}/v1", "m", "p", 5)
    finally:
        srv.shutdown()
    assert hits == ["/v1/chat/completions"]   # reached the server directly, and did not follow the redirect


# --- switches -------------------------------------------------------------------------------------------------------------

def test_global_off_and_per_skill_off(tmp_path):
    assert _build(UI_TASK, env={**ENV, "FACTORY_SKILL_PACKS": "off"})["block"] == ""
    cfg = tmp_path / "c.yaml"
    cfg.write_text("skills:\n  factory-ui-web: off\n")
    rec = _build(UI_TASK, call=lambda p: '{"spokes":[{"name":"factory-ui-web"}]}', env={**ENV, "FACTORY_SKILL_PACKS_CONFIG": str(cfg)})
    assert "factory-ui-web" not in _names(rec) and rec["source"] == "rules (fallback)"


def test_default_config_parses_all_on():
    cfg = sp.load_config(REPO, NOHOME, dict(ENV))
    assert cfg["skill_packs"] == "on" and cfg["chooser"] == "hermes" and cfg["max_spokes"] == 2
    assert set(cfg["skills"]) == {"factory-hub"} | set(SPOKES) | set(REVIEWERS) and set(cfg["skills"].values()) == {"on"}


def test_chooser_prompt_lists_only_spokes(catalog):
    p = sp.chooser_prompt(UI_TASK, ["static/app.css"], 1, _spokes(catalog), 2)
    assert "factory-ui-web" in p and "factory-review-core" not in p and "factory-hub" not in p and "static/app.css" in p


def test_chooser_refuses_non_loopback():
    with pytest.raises(sp.ChoiceError):
        sp._loopback_chat("http://example.com/v1", "m", "p", 1)


# --- reviewer ---------------------------------------------------------------------------------------------------------------

def test_reviewer_always_gets_review_core_and_diff_security_ui_only_for_ui():
    for task, ui in ((UI_TASK, True), (OPS_TASK, False), (DOCS_TASK, False)):
        r = sp.reviewer_selection(card="c", round_num=1, task=task, files=sp.files_from_text(task), builder_rec=None,
                                  repo=REPO, home=NOHOME, env=dict(ENV))
        names = [u["name"] for u in r["skills"]]
        assert names[:2] == ["factory-review-core", "factory-diff-security"]
        assert ("factory-ui-review" in names) == ui
        assert r["tokens"] <= r["ceiling_tokens"]
    r = sp.reviewer_selection(card="c", round_num=1, task="x", files=["a.css"], builder_rec=None, repo=REPO, home=NOHOME, env=dict(ENV))
    assert "factory-ui-review" in [u["name"] for u in r["skills"]]


def test_reviewer_skills_never_offered_to_builder_or_chooser(catalog):
    rec = _build(UI_TASK, call=lambda p: '{"spokes":[{"name":"factory-review-core"}]}')
    assert rec["source"] == "rules (fallback)" and not set(_names(rec)) & set(REVIEWERS)


# --- CLI + wiring ------------------------------------------------------------------------------------------------------------

def _cli(role, tmp_path, task, extra=(), env_extra=None):
    t = tmp_path / "c1.md"
    t.write_text(task)
    env = {**os.environ, "HOME": str(tmp_path / "h"), "PYTHONPATH": str(REPO), "FACTORY_SKILLS_DIR": str(FIX), "FACTORY_SKILL_PACKS_CHOOSER": "rules",
           "FACTORY_SKILL_FULL_SET": "off", **(env_extra or {})}
    return subprocess.run([sys.executable, "-m", "factory.runner.skill_packs", role, "--card", "c1", "--round", "1",
                           "--task-file", str(t), "--jobs-dir", str(tmp_path), "--repo", str(REPO), *extra],
                          capture_output=True, text=True, env=env, cwd=str(REPO))


def test_cli_builder_writes_record_and_block(tmp_path):
    out = _cli("builder", tmp_path, UI_TASK)
    assert out.returncode == 0 and "Factory rules (always on)" in out.stdout and "Web UI rules" in out.stdout
    rec = json.loads((tmp_path / "c1.r1.skills.json").read_text())["builder"]
    assert rec["source"] == "rules" and "block" not in rec and rec["skills"][0]["name"] == "factory-hub" and rec["skills"][1]["reason"]


def test_cli_reviewer_adds_to_same_record(tmp_path):
    _cli("builder", tmp_path, UI_TASK)
    out = _cli("reviewer", tmp_path, UI_TASK)
    assert "VERDICT" in out.stdout
    data = json.loads((tmp_path / "c1.r1.skills.json").read_text())
    assert set(data) >= {"builder", "reviewer"} and "factory-ui-review" in [u["name"] for u in data["reviewer"]["skills"]]


def test_cli_never_fails_on_bad_input(tmp_path):
    out = subprocess.run([sys.executable, "-m", "factory.runner.skill_packs", "builder", "--card", "c", "--round", "1",
                          "--task-file", str(tmp_path / "missing.md"), "--jobs-dir", str(tmp_path)],
                         capture_output=True, text=True, env={**os.environ, "PYTHONPATH": str(REPO)}, cwd=str(REPO))
    assert out.returncode == 0 and out.stdout == ""


def test_factory_job_sh_injects_builder_and_reviewer_blocks():
    job = (REPO / "ops" / "hermes" / "factory-job.sh").read_text()
    assert "factory.runner.skill_packs builder" in job and "factory.runner.skill_packs reviewer" in job
    assert '--engine "$engine"' in job and '"$SKB"' in job and "${RSKILLS}" in job
    assert job.index("factory.runner.skill_packs builder") < job.index('echo "You are working in the git worktree')


# --- the lock file and the pinned fetch at install ------------------------------------------------------------------------------

def _lock_values(path):
    return dict(ln.split("=", 1) for ln in path.read_text().splitlines() if ln and not ln.startswith("#"))


def test_lock_file_pins_a_tag_and_a_full_commit():
    v = _lock_values(LOCK)
    assert v["repo"].startswith("https://") and v["repo"].endswith(".git")
    assert re.fullmatch(r"v\d+\.\d+\.\d+", v["tag"]) and re.fullmatch(r"[0-9a-f]{40}", v["sha"])


def _git(*a, cwd=None):
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@example.com", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}
    return subprocess.run(["git", *a], cwd=cwd, env=env, capture_output=True, text=True, check=True).stdout.strip()


def _skills_repo(tmp_path, name="skills-repo"):
    """A local stand-in for the skills repository: skills/ (the fixture), ATTRIBUTION.md, LICENSE."""
    r = tmp_path / name
    (r / "skills").mkdir(parents=True)
    subprocess.run(["cp", "-R", f"{FIX}/.", str(r / "skills")], check=True)
    (r / "ATTRIBUTION.md").write_text("# Attribution (fixture)\n")
    (r / "LICENSE").write_text("MIT License (fixture)\n")
    _git("init", "-q", "-b", "main", cwd=r)
    _git("add", "-A", cwd=r)
    _git("commit", "-q", "-m", "fixture", cwd=r)
    return r, _git("rev-parse", "HEAD", cwd=r)


def _write_lock(path, url, sha, tag="v9.9.9"):
    path.write_text(f"# test lock\nrepo={url}\ntag={tag}\nsha={sha}\n")
    return path


def _install_env(tmp_path, lock=None):
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    h = fake_home / ".local" / "bin" / "hermes"
    h.parent.mkdir(parents=True)
    h.write_text("#!/bin/sh\n[ \"$1\" = --version ] && echo 'Hermes Agent v0.23.5'\nexit 0\n")
    h.chmod(0o755)
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    brew = fake_bin / "brew"
    brew.write_text("#!/bin/sh\nexit 0\n")
    brew.chmod(0o755)
    env = dict(os.environ)
    env.pop("HERMES_BIN", None)
    env.update(HOME=str(fake_home), PATH=f"{fake_bin}:{env.get('PATH', '')}", FACTORY_PYTHON=sys.executable,
               FACTORY_MODEL_ID="qwen3.6-35b-4bit", GIT_TERMINAL_PROMPT="0")
    for k in ("FACTORY_MODEL_CONTEXT", "FACTORY_MODEL_CHOICE", "FACTORY_SKILLS_DIR", "FACTORY_SKILL_PACKS_CONFIG", "FACTORY_SKILLS_LOCK"):
        env.pop(k, None)
    if lock is not None:
        env["FACTORY_SKILLS_LOCK"] = str(lock)
    return fake_home, env


def _run_install(env, *args):
    return subprocess.run(["bash", str(REPO / "ops" / "install.sh"), *args], env=env, capture_output=True, text=True)


def test_blank_install_fetches_the_pinned_skills_and_prompt_includes_them(tmp_path):
    repo, sha = _skills_repo(tmp_path)
    lock = _write_lock(tmp_path / "lock", f"file://{repo}", sha)
    home, env = _install_env(tmp_path, lock)
    res = _run_install(env)
    assert res.returncode == 0, res.stdout + res.stderr
    inst = home / ".hermes" / "skills-factory"
    assert "factory skills: installed 11 skills (v9.9.9 @ " + sha[:12] in res.stdout
    for n in ["factory-hub"] + SPOKES + REVIEWERS:
        assert (inst / n / "SKILL.md").is_file(), n
    assert (inst / "ATTRIBUTION.md").is_file() and (inst / "LICENSE").is_file()
    assert (inst / ".pinned").read_text().strip() == sha
    assert (home / ".hermes" / "config" / "skill-packs.yaml").is_file()
    # a prompt built with ONLY the installed copy (no checkout, no override) carries the full installed builder set
    rec = sp.choose_builder(card="c", round_num=1, task=OPS_TASK, files=[], repo=tmp_path / "no-checkout", home=home,
                            env={"HOME": str(home), "FACTORY_SKILL_PACKS_CHOOSER": "rules"}, model_info=lambda: ("m", 65536))
    assert sorted(_names(rec)) == sorted(["factory-hub"] + SPOKES) and "Factory rules (always on)" in rec["block"]
    assert rec["source"] == "full set" and rec["check"]["ok"], rec["check"]
    # a second run keeps an edited config, backs up the previous copy and replaces the skills
    cfg = home / ".hermes" / "config" / "skill-packs.yaml"
    cfg.write_text(cfg.read_text() + "# edited\n")
    (inst / "stale-skill").mkdir()
    res2 = _run_install(env)
    assert res2.returncode == 0 and "# edited" in cfg.read_text()
    assert not (inst / "stale-skill").exists() and list(home.glob("**/skills-factory/stale-skill"))


def test_install_dry_run_reports_the_pin_and_writes_nothing(tmp_path):
    home, env = _install_env(tmp_path)
    res = _run_install(env, "--dry-run")
    v = _lock_values(LOCK)
    assert res.returncode == 0 and "factory skills: [DRY RUN]" in res.stdout and v["sha"] in res.stdout
    assert not (home / ".hermes").exists()


@pytest.mark.parametrize("case", ["unreachable repo", "unknown commit"])
def test_install_survives_an_unfetchable_pin_and_the_factory_runs_without_skills(tmp_path, case):
    repo, sha = _skills_repo(tmp_path)
    if case == "unreachable repo":
        lock = _write_lock(tmp_path / "lock", f"file://{tmp_path}/does-not-exist", sha)
    else:
        lock = _write_lock(tmp_path / "lock", f"file://{repo}", "0" * 40)
    home, env = _install_env(tmp_path, lock)
    res = _run_install(env)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "factory skills: NOT installed" in res.stdout and "without skills" in res.stdout
    assert not (home / ".hermes" / "skills-factory").exists()
    rec = sp.choose_builder(card="c", round_num=1, task=OPS_TASK, files=[], repo=tmp_path / "x", home=home,
                            env={"HOME": str(home)}, model_info=lambda: ("m", 65536))
    assert rec["block"] == "" and rec["skills"] == []


def test_install_rejects_a_checkout_that_is_not_the_pinned_commit(tmp_path):
    """The pin is verified after checkout; a tag or branch name in place of a SHA still resolves to a full SHA check."""
    repo, sha = _skills_repo(tmp_path)
    lock = _write_lock(tmp_path / "lock", f"file://{repo}", "main")
    home, env = _install_env(tmp_path, lock)
    res = _run_install(env)
    assert res.returncode == 0 and "factory skills: NOT installed" in res.stdout
    assert not (home / ".hermes" / "skills-factory").exists()


def _reachable(url):
    if os.environ.get("FACTORY_SKIP_NETWORK_TESTS") == "1":
        return False
    try:
        return subprocess.run(["git", "ls-remote", "--exit-code", url, "HEAD"], capture_output=True, timeout=40,
                              env={**os.environ, "GIT_TERMINAL_PROMPT": "0"}).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def test_real_pinned_release_installs_validates_and_routes(tmp_path):
    """Fetches the release pinned in config/factory-skills.lock into a blank HOME and checks it end to end.
    Opt-in (FACTORY_NETWORK_TESTS=1) so merge gates never depend on the network; also skipped when the
    repository is not reachable from this machine. Run it whenever the lock changes."""
    if os.environ.get("FACTORY_NETWORK_TESTS") != "1":
        pytest.skip("opt-in network test: set FACTORY_NETWORK_TESTS=1")
    v = _lock_values(LOCK)
    if not _reachable(v["repo"]):
        pytest.skip("skills repository not reachable from here")
    home, env = _install_env(tmp_path)
    # blank HOME for the factory's own state, but keep the developer's git/GitHub credentials so the pin can be cloned
    real = Path(os.environ.get("HOME", "~")).expanduser()
    if (real / ".gitconfig").is_file():
        env["GIT_CONFIG_GLOBAL"] = str(real / ".gitconfig")
    env["GH_CONFIG_DIR"] = os.environ.get("GH_CONFIG_DIR", str(real / ".config" / "gh"))
    res = _run_install(env)
    assert res.returncode == 0 and "factory skills: installed 11 skills" in res.stdout, res.stdout + res.stderr
    inst = home / ".hermes" / "skills-factory"
    assert (inst / ".pinned").read_text().strip() == v["sha"]
    cat = sp.load_catalog(inst)
    assert sorted(s.name for s in cat) == sorted(["factory-hub"] + SPOKES + REVIEWERS)
    # the skills repo's own validator (spec, metadata, evals, ceilings) on the pinned checkout
    clone = tmp_path / "pinned"
    subprocess.run(["git", "clone", "-q", v["repo"], str(clone)], check=True, env=env)
    subprocess.run(["git", "-C", str(clone), "checkout", "-q", v["sha"]], check=True)
    r = subprocess.run([sys.executable, str(clone / "tools" / "skill_validate.py"), str(clone / "skills")], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout
    # the same ceilings through the factory's own budget code
    cfg = sp.DEFAULTS
    hub = next(s for s in cat if s.kind == "hub")
    spokes = [s for s in cat if s.kind == "spoke"]
    # the full set fits: hub + every spoke (local variant), and with the Claude references
    assert sp.tokens(sp.skill_text(inst, hub)) + sum(sp.tokens(sp.skill_text(inst, s)) for s in spokes) <= cfg["builder_max_tokens"]
    assert sum(sp.tokens(sp.skill_text(inst, s, claude=True)) for s in [hub] + spokes) <= cfg["claude_builder_max_tokens"]
    assert sum(sp.tokens(sp.skill_text(inst, s, claude=True)) for s in cat if s.kind == "reviewer") <= cfg["reviewer_max_tokens"]
    # every spoke's trigger queries route as written
    for s in (x for x in cat if x.kind == "spoke"):
        ev = json.loads((clone / "skills" / s.name / "evals" / "evals.json").read_text())
        for q in ev["trigger_queries"]["should_trigger"]:
            assert sp.spoke_score(s, q, sp.files_from_text(q)) > 0, (s.name, q)
        for q in ev["trigger_queries"]["should_not_trigger"]:
            assert sp.spoke_score(s, q, sp.files_from_text(q)) == 0, (s.name, q)
    rec = sp.choose_builder(card="c", round_num=1, task=OPS_TASK, files=[], repo=tmp_path / "none", home=home,
                            env={"HOME": str(home), "FACTORY_SKILL_PACKS_CHOOSER": "rules"}, model_info=lambda: ("m", 65536))
    assert rec["source"] == "full set" and rec["check"]["ok"] and rec["tokens"] <= rec["ceiling_tokens"], rec["check"]


# --- full installed set + loaded-set check (factory-171) ---------------------------------------------------------------------------

FULL_BUILDER = ["factory-hub", "factory-security-build", "factory-ops", "factory-ui-web", "factory-mobile",
                "factory-rust", "factory-python", "factory-debugging"]


def test_default_config_turns_the_full_set_on():
    cfg = sp.load_config(REPO, NOHOME, {"HOME": str(NOHOME)})
    assert cfg["full_set"] == "on"
    assert sp.load_config(REPO, NOHOME, {"HOME": str(NOHOME), "FACTORY_SKILL_FULL_SET": "off"})["full_set"] == "off"


@pytest.mark.parametrize("task", [UI_TASK, OPS_TASK, DOCS_TASK, "## Goal\nAdd a vitest for the plumerize upload form.\n"])
@pytest.mark.parametrize("engine", ["hermes", "claude"])
def test_full_set_loads_every_installed_builder_skill_for_any_card(task, engine):
    rec = _build(task, engine=engine, env=dict(FULL), call=lambda p: pytest.fail("no chooser call in full-set mode"))
    assert rec["source"] == "full set" and _names(rec) == FULL_BUILDER and not rec["dropped"]
    assert rec["check"]["ok"] and rec["check"]["missing"] == [] and rec["check"]["expected"] == FULL_BUILDER
    assert "chosen by full set" in rec["block"] and not set(_names(rec)) & set(REVIEWERS)


def test_full_set_fix_round_still_loads_everything():
    first = _build(UI_TASK, env=dict(FULL))
    rec = _build(UI_TASK, round_num=2, prior=first, env=dict(FULL))
    assert _names(rec) == FULL_BUILDER and rec["check"]["ok"]


def test_full_set_reviewer_gets_every_reviewer_skill_even_without_ui():
    r = sp.reviewer_selection(card="c", round_num=1, task=DOCS_TASK, files=[], builder_rec=None,
                              repo=REPO, home=NOHOME, env=dict(FULL))
    assert [u["name"] for u in r["skills"]] == ["factory-review-core", "factory-diff-security", "factory-ui-review"]
    assert r["source"] == "full set" and r["check"]["ok"]


def test_check_counts_local_factory_and_fails_when_it_is_missing():
    ok = sp.choose_builder(card="c1", round_num=1, task=OPS_TASK, files=[], repo=REPO, home=NOHOME, env=dict(FULL),
                           model_info=lambda: ("m", 65536), local_factory_loaded=True)
    assert ok["check"]["ok"] and ok["check"]["expected"] == FULL_BUILDER + ["local-factory"]
    bad = sp.choose_builder(card="c1", round_num=1, task=OPS_TASK, files=[], repo=REPO, home=NOHOME, env=dict(FULL),
                            model_info=lambda: ("m", 65536), local_factory_loaded=False)
    assert not bad["check"]["ok"] and bad["check"]["missing"] == ["local-factory"]


def test_check_fails_when_a_required_skill_is_dropped_over_the_ceiling(tmp_path):
    import shutil
    big = tmp_path / "skills"
    shutil.copytree(FIX, big)
    with open(big / "factory-ops" / "SKILL.md", "a") as f:
        f.write("word " * 30000)
    rec = _build(OPS_TASK, env={**FULL, "FACTORY_SKILLS_DIR": str(big)})
    chk = rec["check"]
    assert not chk["ok"] and chk["missing"] == ["factory-ops"] and "factory-ops (over budget)" in chk["reason"]
    assert "factory-ops" not in _names(rec)   # the record never claims a skill that is not in the prompt
    line = sp.check_line("builder", chk)
    assert line.startswith("skills check FAILED (builder): missing 1 of 8")


@pytest.mark.parametrize("env", [{**FULL, "FACTORY_SKILL_PACKS": "off"}, {"HOME": str(NOHOME), "FACTORY_SKILLS_DIR": "/nonexistent"}])
def test_check_fails_when_skills_are_off_or_not_installed(env):
    rec = _build(OPS_TASK, env=env)
    assert rec["block"] == "" and not rec["check"]["ok"] and rec["check"]["reason"]


def _cli_full(role, tmp_path, task, skills_dir=FIX, extra=()):
    t = tmp_path / "c1.md"
    t.write_text(task)
    env = {**os.environ, "HOME": str(tmp_path / "h"), "PYTHONPATH": str(REPO), "FACTORY_SKILLS_DIR": str(skills_dir),
           "FACTORY_SKILL_FULL_SET": "on"}
    args = [role, "--card", "c1", "--round", "1", "--jobs-dir", str(tmp_path), "--repo", str(REPO), *extra]
    if role != "check":
        args += ["--task-file", str(t)]
    return subprocess.run([sys.executable, "-m", "factory.runner.skill_packs", *args],
                          capture_output=True, text=True, env=env, cwd=str(REPO))


def test_cli_check_logs_the_full_loaded_set(tmp_path):
    assert _cli_full("builder", tmp_path, OPS_TASK, extra=["--local-factory", "yes"]).returncode == 0
    assert _cli_full("reviewer", tmp_path, OPS_TASK).returncode == 0
    out = _cli_full("check", tmp_path, OPS_TASK)
    assert out.returncode == 0, out.stdout
    assert out.stdout.startswith("skills check ok (builder): all 9 expected skills loaded: ")
    assert all(n in out.stdout for n in FULL_BUILDER + ["local-factory"])
    rev = _cli_full("check", tmp_path, OPS_TASK, extra=["--of", "reviewer"])
    assert rev.returncode == 0 and all(n in rev.stdout for n in REVIEWERS)
    data = json.loads((tmp_path / "c1.r1.skills.json").read_text())
    assert [u["name"] for u in data["builder"]["skills"]] == FULL_BUILDER and data["builder"]["check"]["ok"]


def test_cli_check_fails_and_says_so(tmp_path):
    _cli_full("builder", tmp_path, OPS_TASK, extra=["--local-factory", "no"])
    out = _cli_full("check", tmp_path, OPS_TASK)
    assert out.returncode == 1 and out.stdout.startswith("skills check FAILED (builder): missing 1 of 9: local-factory")
    empty = tmp_path / "empty"
    empty.mkdir()
    missing = _cli_full("check", empty, OPS_TASK)
    assert missing.returncode == 1 and "no builder skills record" in missing.stdout


def test_factory_job_sh_checks_the_loaded_set_for_builder_and_reviewer():
    job = (REPO / "ops" / "hermes" / "factory-job.sh").read_text()
    b = next(ln for ln in job.splitlines() if "factory.runner.skill_packs builder" in ln)
    assert '--local-factory "$([ -n "$LSKILL" ] && echo yes || echo no)"' in b
    assert job.index("factory.runner.factory_skill_prompt") < job.index("factory.runner.skill_packs builder")
    for role in ("builder", "reviewer"):
        line = next(ln for ln in job.splitlines() if f"skill_packs check --of {role}" in ln)
        assert '>>"$log"' in line
        assert job.index(f"factory.runner.skill_packs {role} ") < job.index(f"skill_packs check --of {role}")


# --- OSS export -----------------------------------------------------------------------------------------------------------------

def test_oss_export_references_the_pinned_repo_and_does_not_copy_the_skills():
    doc = (REPO / "docs" / "design" / "skills-hub-and-spoke.md").read_text()
    assert "config/factory-skills.lock" in doc and "OSS export" in doc and "public" in doc
    assert LOCK.is_file() and not (REPO / "skills").exists()
    r = subprocess.run(["git", "-C", str(REPO), "check-ignore", "-q", "config/factory-skills.lock"], capture_output=True)
    assert r.returncode == 1  # the lock is tracked, so the export carries it
