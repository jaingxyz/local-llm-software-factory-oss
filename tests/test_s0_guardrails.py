import json, os, subprocess, shutil
from pathlib import Path
import pytest
from factory.s0 import killswitch, stall, langfuse_scores as lf

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def w(tmp_path, name, body):
    p = tmp_path / name; p.write_text(body); return str(p)


# ---- kill switch -------------------------------------------------------------
def test_kill_switch_engages_and_forces_local(tmp_path):
    off = w(tmp_path, "f.yaml", "kill_switch: off\n"); caps = w(tmp_path, "c.yaml", "kill_switch: off\n")
    kf = str(tmp_path / "KILL")
    kw = dict(flags_path=off, caps_path=caps, kill_file=kf)
    assert not killswitch.is_killed(**kw) and killswitch.effective_route("grok", **kw) == "grok"
    on = w(tmp_path, "on.yaml", "kill_switch: on\n")
    for k in (dict(kw, flags_path=on), dict(kw, caps_path=on)):
        assert killswitch.is_killed(**k)
        assert killswitch.effective_route("grok", **k) == "local"
        assert killswitch.effective_route("cloud_cell", **k) == "local"
        assert killswitch.allow("strands", **k)
    open(kf, "w").close()
    assert killswitch.is_killed(**kw) and not killswitch.allow("antigravity", **kw)


def test_kill_switch_typo_fails_safe(tmp_path):
    t = w(tmp_path, "f.yaml", "kill_switch: onn\n")
    assert killswitch.is_killed(flags_path=t, caps_path=t, kill_file=str(tmp_path / "K"))


def test_kill_switch_unreadable_or_corrupt_fails_safe(tmp_path):
    caps = w(tmp_path, "c.yaml", "kill_switch: off\n")
    kf = str(tmp_path / "K")
    corrupt = w(tmp_path, "corrupt.yaml", "kill_switch: [broken yaml\n")
    assert killswitch.is_killed(flags_path=corrupt, caps_path=caps, kill_file=kf)
    not_dict = w(tmp_path, "str.yaml", "just a string\n")
    assert killswitch.is_killed(flags_path=not_dict, caps_path=caps, kill_file=kf)
    missing = str(tmp_path / "nonexistent.yaml")
    assert killswitch.is_killed(flags_path=missing, caps_path=caps, kill_file=kf)


def test_kill_switch_env_override(tmp_path, monkeypatch):
    off = w(tmp_path, "f.yaml", "kill_switch: off\n"); caps = w(tmp_path, "c.yaml", "kill_switch: off\n")
    env_kill = tmp_path / "ENV_KILL"
    monkeypatch.setenv("FACTORY_KILL_FILE", str(env_kill))
    kw = dict(flags_path=off, caps_path=caps)
    assert not killswitch.is_killed(**kw)
    env_kill.touch()
    assert killswitch.is_killed(**kw)


def test_real_configs_not_killed():
    assert not killswitch.is_killed(flags_path=os.path.join(REPO, "config", "factory-flags.yaml"),
                                    kill_file=str(os.path.join(REPO, "state", "KILL-does-not-exist")))


# ---- kill switch: review vs coding routes (fix for #33) -----------------------
def test_allow_review_allows_claude_under_kill(tmp_path):
    """#33: allow_review() permits 'claude' under kill, but allow() does not."""
    on = w(tmp_path, "on.yaml", "kill_switch: on\n")
    kf = str(tmp_path / "KILL")
    kw = dict(flags_path=on, caps_path=on, kill_file=kf)
    # allow() should NOT permit claude under kill (coding path)
    assert not killswitch.allow("claude", **kw)
    # allow() should permit local routes
    assert killswitch.allow("hermes", **kw)
    # allow_review() SHOULD permit claude under kill (review path)
    assert killswitch.allow_review("claude", **kw)
    assert killswitch.allow_review("claude_review_local_cli", **kw)
    # But allow_review() should NOT permit non-review routes
    assert not killswitch.allow_review("antigravity", **kw)


def test_kill_claude_allowed_for_review_but_not_coding(tmp_path):
    """#33: under kill, coding preferred=claude is forced local; review keeps claude."""
    from factory.breaker.router import Router
    from factory.breaker.breaker import CircuitBreaker
    from factory.breaker.store import EngineHealthStore

    router = Router(breaker=CircuitBreaker(store=EngineHealthStore(state_dir=str(tmp_path / "bs"))))
    on = w(tmp_path, "on.yaml", "circuit_breaker: on\nkill_switch: on\n")
    kw = dict(flags_path=on, caps_path=on, kill_file=str(tmp_path / "KILL"))
    assert killswitch.effective_route("claude", **kw) == "local"
    for mode in ("off", "on"):
        r = router.route_coding("c1", preferred="claude", mode=mode, **kw)
        assert r["applied_engine"] != "claude"
    assert router.route("c1", mode="on", **kw)["applied_engine"] == "claude"


# ---- stall detection ---------------------------------------------------------
def test_stall_tracker_initial_head():
    t = stall.StallTracker(started=0, initial_head="h0")
    assert t.last_head == "h0"
    # First commit immediately counts as progress
    assert t.observe(10, head="h1") is True


def test_stall_rule_modes(tmp_path):
    t = stall.StallTracker(started=0)
    t.observe(0, head="a", passed=3, failed=2)
    t.observe(10 * 60, head="a", passed=3, failed=2)       # nothing new
    assert not t.stalled(14 * 60) and t.stalled(15 * 60)
    for mode, want in (("off", "none"), ("shadow", "log"), ("on", "escalate")):
        assert stall.decide(t, 15 * 60, w(tmp_path, f"{mode}.yaml", f"stall_detection: {mode}\n")) == want


def test_stall_progress_resets_clock(tmp_path):
    on = w(tmp_path, "on.yaml", "stall_detection: on\n")
    t = stall.StallTracker(started=0)
    t.observe(0, head="a", passed=1)
    assert t.observe(12 * 60, head="b")                    # new commit
    assert stall.decide(t, 20 * 60, on) == "none"
    assert t.observe(26 * 60, passed=2)                    # test progress
    assert not t.observe(27 * 60, passed=2, failed=None)
    assert stall.decide(t, 40 * 60, on) == "none" and stall.decide(t, 41 * 60, on) == "escalate"


# ---- langfuse scores ---------------------------------------------------------
R = lf.CardResult("I13", "tr-1", "pass", "approve", 1, 1234.5, 98765, 0.0, "strands")


def test_build_scores_complete():
    s = lf.build_scores(R)
    assert {x["name"] for x in s} == {"ci_result", "claude_verdict", "fix_rounds", "wall_time_s", "tokens", "cost_usd", "engine"}
    assert all(x["traceId"] == "tr-1" for x in s)
    with pytest.raises(ValueError):
        lf.build_scores(lf.CardResult("x", "t", "maybe", "APPROVE", 0, 0, 0, 0, "hermes"))


def test_emit_off_sent_spooled(tmp_path):
    spool = str(tmp_path / "spool.jsonl")
    off = w(tmp_path, "off.yaml", "langfuse_scores: off\n"); on = w(tmp_path, "on.yaml", "langfuse_scores: on\n")
    sent = []
    off_res = lf.emit(R, off, spool=spool, env={}, poster=lambda *a: sent.append(a) or True)
    assert off_res == "off" and not sent
    env = {"LANGFUSE_PUBLIC_KEY": "pk", "LANGFUSE_SECRET_KEY": "sk"}
    on_res = lf.emit(R, on, spool=spool, env=env, poster=lambda *a: sent.append(a) or True, trace_poster=lambda *a: True)
    assert on_res == "sent"
    assert len(sent) == 7 and sent[0][2].startswith("Basic ")
    def boom(*a): raise OSError("refused")
    assert lf.emit(R, on, spool=spool, env=env, poster=boom, trace_poster=lambda *a: True) == "spooled"
    assert lf.emit(R, on, spool=spool, env={}, poster=boom, trace_poster=lambda *a: True) == "spooled"   # no keys
    lines = open(spool).read().splitlines()
    assert len(lines) == 2 and "sk" not in lines[0] and json.loads(lines[0])["card_id"] == "I13"


def test_langfuse_score_ids_and_partial_spool(tmp_path):
    spool = str(tmp_path / "spool_partial.jsonl")
    on = w(tmp_path, "on.yaml", "langfuse_scores: on\n")
    env = {"LANGFUSE_PUBLIC_KEY": "pk", "LANGFUSE_SECRET_KEY": "sk"}
    scores = lf.build_scores(R)
    for s in scores:
        assert s["id"] == f"{R.trace_id}:r{R.fix_rounds}:{s['name']}"

    # Simulate first 2 succeed, next 5 fail
    call_count = [0]
    def partial_poster(host, s, auth, timeout):
        call_count[0] += 1
        return call_count[0] <= 2

    assert lf.emit(R, on, spool=spool, env=env, poster=partial_poster, trace_poster=lambda *a: True) == "spooled"
    lines = open(spool).read().splitlines()
    assert len(lines) == 1
    spooled_obj = json.loads(lines[0])
    # Only the 5 failed scores should be in spool
    assert len(spooled_obj["scores"]) == 5
    assert [x["name"] for x in spooled_obj["scores"]] == [
        "fix_rounds", "wall_time_s", "tokens", "cost_usd", "engine"
    ]


def test_langfuse_remote_host_validation(tmp_path, capsys):
    on = w(tmp_path, "on.yaml", "langfuse_scores: on\n")
    env = {"LANGFUSE_PUBLIC_KEY": "pk", "LANGFUSE_SECRET_KEY": "sk"}
    # Non-loopback host without allow env var spools + warns on stderr (does not raise)
    spool_f = str(tmp_path / "spool.jsonl")
    res = lf.emit(R, on, host="http://langfuse.remote.example.com", env=env, spool=spool_f, poster=lambda *a: True, trace_poster=lambda *a: True)
    assert res == "spooled"
    assert "not loopback" in capsys.readouterr().err
    assert os.path.exists(spool_f)

    # Allowed with FACTORY_LANGFUSE_ALLOW_REMOTE=1
    env_remote = dict(env, FACTORY_LANGFUSE_ALLOW_REMOTE="1")
    assert lf.emit(R, on, host="http://langfuse.remote.example.com", env=env_remote, poster=lambda *a: True, trace_poster=lambda *a: True) == "sent"

    # Invalid engine raises ValueError
    bad_r = lf.CardResult("I13", "tr-1", "pass", "approve", 1, 100, 100, 0.0, "unknown_engine")
    with pytest.raises(ValueError, match="unknown engine"):
        lf.build_scores(bad_r)


# ---- router kill switch wiring -----------------------------------------------
def test_router_kill_switch_wiring(tmp_path, monkeypatch):
    from factory.breaker.router import Router
    from factory.breaker.breaker import CircuitBreaker
    from factory.breaker.store import EngineHealthStore

    store = EngineHealthStore(state_dir=str(tmp_path / "breaker_state"))
    b = CircuitBreaker(store=store)
    router = Router(breaker=b)

    flags_off = w(tmp_path, "flags_off.yaml", "circuit_breaker: on\ngrok_interim_review: on\nkill_switch: off\n")
    flags_on = w(tmp_path, "flags_on.yaml", "circuit_breaker: on\ngrok_interim_review: on\nkill_switch: on\n")
    caps = w(tmp_path, "caps.yaml", "kill_switch: off\n")
    kf = str(tmp_path / "NO_KILL")

    # Coding with mode="off": preferred="grok" with kill_switch=on forced to qwen_local
    r_off_mode = router.route_coding("c1", preferred="grok", mode="off", flags_path=flags_on, caps_path=caps, kill_file=kf)
    assert r_off_mode["applied_engine"] == "qwen_local"
    assert "kill switch" in r_off_mode["reason"]

    # Coding with mode="on": preferred="grok" with kill_switch=on routes to qwen_local
    r_on_mode = router.route_coding("c1", preferred="grok", mode="on", flags_path=flags_on, caps_path=caps, kill_file=kf)
    assert r_on_mode["applied_engine"] == "qwen_local"

    # Review with kill_switch=off: Claude closed -> Claude
    r_rev_off = router.route("c1", mode="on", flags_path=flags_off, caps_path=caps, kill_file=kf)
    assert r_rev_off["applied_engine"] == "claude"

    # Review with kill_switch=on: Claude closed -> Claude (included local CLI subscription)
    r_rev_on = router.route("c1", mode="on", flags_path=flags_on, caps_path=caps, kill_file=kf)
    assert r_rev_on["applied_engine"] == "claude"

    # Trip Claude breaker -> Claude unavailable
    b.record_failure("claude", "c1", "Usage limit exceeded", 429)

    # When kill_switch=off and grok_interim_review=on: Claude open -> routes to grok
    monkeypatch.setattr("factory.breaker.router.get_flag", lambda f, default="off": "on" if f == "grok_interim_review" else "off")
    r_grok_off = router.route("c1", mode="on", flags_path=flags_off, caps_path=caps, kill_file=kf)
    assert r_grok_off["applied_engine"] == "grok"

    # When kill_switch=on: grok interim review is blocked; card waits
    r_grok_on = router.route("c1", mode="on", flags_path=flags_on, caps_path=caps, kill_file=kf)
    assert r_grok_on["applied_engine"] is None
    assert r_grok_on["wait"] is True
    assert "kill switch" in r_grok_on["reason"]


# ---- backup / restore drill (temp dirs only) ----------------------------------
@pytest.mark.skipif(shutil.which("git") is None, reason="git needed")
def test_backup_restore_roundtrip(tmp_path):
    repo = tmp_path / "repo"; h = tmp_path / "hermes"; out = tmp_path / "bk"; s = tmp_path / "scratch"
    repo.mkdir(); h.mkdir(); (h / "cache").mkdir(); (h / "sub").mkdir()
    (h / "config.yaml").write_text("model: x\n"); (h / "sub" / "a.md").write_text("a")
    (h / "cache" / "big.bin").write_text("zzz"); os.symlink("config.yaml", h / "link.yaml")
    g = lambda *a: subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True)
    g("init", "-q"); (repo / "f.txt").write_text("1"); g("add", "."); g("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "c1")
    sh = os.path.join(REPO, "scripts", "backup_restore.sh")
    run = lambda *a: subprocess.run(["bash", sh, *map(str, a)], capture_output=True, text=True)
    assert run("backup", repo, h, out).returncode == 0
    assert run("restore", out, s).returncode == 0
    r = run("verify", out, s); assert r.returncode == 0, r.stderr
    assert (s / "hermes" / "config.yaml").read_text() == "model: x\n"
    assert not (s / "hermes" / "cache").exists()
    assert (s / "repo" / "f.txt").read_text() == "1"
    assert run("restore", out, s).returncode == 2          # refuses non-empty scratch
    (s / "hermes" / "sub" / "a.md").unlink()
    assert run("verify", out, s).returncode == 4


@pytest.mark.skipif(shutil.which("git") is None, reason="git needed")
def test_backup_restore_safety_checks(tmp_path):
    repo = tmp_path / "repo"; h = tmp_path / "hermes"; out = tmp_path / "bk"; s = tmp_path / "scratch"
    repo.mkdir(); h.mkdir(); (h / "installs").mkdir(); (h / "installs" / "venv.bin").write_text("bin")
    (h / "config.yaml").write_text("model: x\n")
    g = lambda *a: subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True)
    g("init", "-q"); (repo / "f.txt").write_text("1"); g("add", "."); g("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "c1")
    sh = os.path.join(REPO, "scripts", "backup_restore.sh")
    run = lambda *a: subprocess.run(["bash", sh, *map(str, a)], capture_output=True, text=True)

    # Backup refuses out inside repo or h
    assert run("backup", repo, h, repo / "out").returncode == 2
    assert run("backup", repo, h, h / "out").returncode == 2

    # Normal backup succeeds and installs/ is excluded
    assert run("backup", repo, h, out).returncode == 0
    assert run("restore", out, s).returncode == 0
    assert not (s / "hermes" / "installs").exists()

    # Restore refuses scratch inside h or out
    assert run("restore", out, h / "scratch").returncode == 2
    assert run("restore", out, out / "scratch").returncode == 2
    # Restore refuses empty scratch argument
    assert run("restore", out, "").returncode == 2


@pytest.mark.skipif(shutil.which("git") is None, reason="git needed")
def test_backup_restore_dotdot_guard_and_corrupt_bundle(tmp_path):
    repo = tmp_path / "repo"; h = tmp_path / "hermes"; out = tmp_path / "bk"; s = tmp_path / "scratch"
    repo.mkdir(); h.mkdir(); (h / "config.yaml").write_text("model: x\n")
    g = lambda *a: subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True)
    g("init", "-q"); (repo / "f.txt").write_text("1"); g("add", "."); g("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "c1")
    sh = os.path.join(REPO, "scripts", "backup_restore.sh")
    run = lambda *a: subprocess.run(["bash", sh, *map(str, a)], capture_output=True, text=True)

    # Backup refuses out inside repo even if folder starts with ..
    assert run("backup", repo, h, repo / "..out").returncode == 2

    # Restore refuses scratch inside h even if folder starts with ..
    assert run("backup", repo, h, out).returncode == 0
    assert run("restore", out, h / "..scratch").returncode == 2

    # Restore fails with error message when bundle is corrupt
    (out / "repo.bundle").write_text("corrupted bundle data")
    r = run("restore", out, s)
    assert r.returncode == 2
    assert "bundle verify failed" in r.stderr

