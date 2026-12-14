"""Merge check-in ping: one check-in per merged card, at most 3 attempts, never fails the merge.

All tests use a fake sender and temp dirs; nothing touches the network or real factory state.
"""
import json
import time
from pathlib import Path

import pytest

from factory.kanban import merge_checkin as mc

REPO_ROOT = Path(__file__).resolve().parent.parent
GATE_SH = REPO_ROOT / "ops" / "hermes" / "factory-review-merge-gate.sh"
REAPER_SH = REPO_ROOT / "ops" / "hermes" / "factory-status-reaper.sh"
SECRET_URL = "https://sentinel-url.invalid/hook-SENTINEL"
SECRET_KEY = "SENTINEL-KEY-0000"
TARGETS = ({"local-llm-software-factory": {}, "plumerize": {}}, "local-llm-software-factory")


class FakeSender:
    def __init__(self, results):
        self.results = list(results)
        self.calls = []

    def __call__(self, summary, status, board, feature, timeout):
        self.calls.append({"summary": summary, "status": status, "board": board,
                           "feature": feature, "timeout": timeout})
        r = self.results.pop(0) if self.results else True
        if isinstance(r, BaseException):
            raise r
        if r == "hang":
            time.sleep(5)
            return True
        return r


@pytest.fixture
def dirs(tmp_path):
    j, t = tmp_path / "jobs", tmp_path / "tasks"
    j.mkdir()
    t.mkdir()
    inbox = tmp_path / "inbox"
    (inbox / "state").mkdir(parents=True)
    return j, t, inbox


def _merged(j, t, card, md="# factory-9 — do a thing\nGoal: x\n", rounds=2):
    (t / f"{card}.md").write_text(md)
    (j / f"{card}.merged").write_text(
        "PR=https://github.com/o/r/pull/9\nmerge_commit=abc\nshort=abc\n"
        "when=2026-12-14 10:00:00 PST\nhelper=x\n")
    for n in range(1, rounds + 1):
        (j / f"{card}.r{n}.status").write_text("done verdict=APPROVE\n")


def _ping(j, t, inbox, card, sender, creds=True, **kw):
    return mc.ping_merged(card, str(j), str(t), inbox_dir=str(inbox), sender=sender,
                          creds_available=lambda: creds, targets=TARGETS, **kw)


def test_payload_shape_and_marker_on_2xx(dirs):
    j, t, inbox = dirs
    _merged(j, t, "factory-9")
    (inbox / "state" / "queue.json").write_text(json.dumps({"cards": [
        {"card": "factory-9"}, {"card": "factory-10"}, {"card": "factory-11"}, {"card": "factory-12"}]}))
    (t / "factory-11.hold").write_text("held\n")
    (j / "factory-12.merged").write_text("PR=x\n")
    s = FakeSender([True])
    assert _ping(j, t, inbox, "factory-9", s) == "pinged"
    call = s.calls[0]
    assert call["board"] == "software-factory"
    assert call["feature"] == "factory-9"
    assert call["status"] == "merged"
    summ = call["summary"]
    assert "factory-9 — do a thing" in summ
    assert "https://github.com/o/r/pull/9" in summ
    assert "2026-12-14 10:00:00 PST" in summ
    assert "rounds: 2" in summ
    assert "cards left: 1" in summ and "next: factory-10" in summ
    assert len(summ) <= 500
    assert (j / "factory-9.merged.pinged").exists()
    assert (j / "factory-9.merged.ping-attempts").read_text().strip() == "1"


def test_project_card_pings_project_board(dirs):
    j, t, inbox = dirs
    _merged(j, t, "plumerize-3", md="# plumerize-3 — fix it\nRepo: plumerize\n")
    s = FakeSender([True])
    assert _ping(j, t, inbox, "plumerize-3", s) == "pinged"
    assert s.calls[0]["board"] == "plumerize"
    assert "next: none" in s.calls[0]["summary"]


def test_unknown_fields_and_long_title(dirs):
    j, t, inbox = dirs
    (t / "factory-9.md").write_text("# " + "x" * 900 + "\n")
    (j / "factory-9.merged").write_text("garbage\n")
    s = FakeSender([True])
    _ping(j, t, inbox, "factory-9", s)
    summ = s.calls[0]["summary"]
    assert "rounds: unknown" in summ and "merged: unknown" in summ and len(summ) <= 500


def test_once_only(dirs):
    j, t, inbox = dirs
    _merged(j, t, "factory-9")
    s = FakeSender([True, True])
    assert _ping(j, t, inbox, "factory-9", s) == "pinged"
    assert _ping(j, t, inbox, "factory-9", s) == "already-pinged"
    assert len(s.calls) == 1


def test_no_marker_on_failure_retry_three_then_stop(dirs):
    j, t, inbox = dirs
    _merged(j, t, "factory-9")
    s = FakeSender([False, OSError("boom"), False, True])
    assert _ping(j, t, inbox, "factory-9", s) == "failed"
    assert not (j / "factory-9.merged.pinged").exists()
    assert _ping(j, t, inbox, "factory-9", s) == "failed"
    assert _ping(j, t, inbox, "factory-9", s) == "gave-up"
    assert _ping(j, t, inbox, "factory-9", s) == "gave-up"
    assert len(s.calls) == 3
    assert (j / "factory-9.merged.ping-attempts").read_text().strip() == "3"
    assert not (j / "factory-9.merged.pinged").exists()
    log = (j / mc.LOG_NAME).read_text()
    assert log.count("giving up") == 1


def test_hang_counts_as_failed_attempt_and_is_bounded(dirs):
    j, t, inbox = dirs
    _merged(j, t, "factory-9")
    s = FakeSender(["hang"])
    t0 = time.monotonic()
    assert _ping(j, t, inbox, "factory-9", s, outer_timeout=0.5) == "failed"
    assert time.monotonic() - t0 < 3
    assert (j / "factory-9.merged.ping-attempts").read_text().strip() == "1"


def test_missing_webhook_env_skips_without_attempt(dirs):
    j, t, inbox = dirs
    _merged(j, t, "factory-9")
    s = FakeSender([True])
    assert _ping(j, t, inbox, "factory-9", s, creds=False) == "skipped"
    assert s.calls == []
    assert not (j / "factory-9.merged.ping-attempts").exists()
    assert not (j / "factory-9.merged.pinged").exists()


def test_not_merged_does_nothing(dirs):
    j, t, inbox = dirs
    s = FakeSender([True])
    assert _ping(j, t, inbox, "factory-9", s) == "not-merged"
    assert s.calls == []


def test_locked_card_is_skipped(dirs):
    import fcntl
    j, t, inbox = dirs
    _merged(j, t, "factory-9")
    s = FakeSender([True])
    with open(j / "factory-9.merged.ping-lock", "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        assert _ping(j, t, inbox, "factory-9", s) == "locked"
    assert s.calls == []
    assert _ping(j, t, inbox, "factory-9", s) == "pinged"


def test_rejects_bad_card_id(dirs):
    j, t, inbox = dirs
    s = FakeSender([True])
    assert _ping(j, t, inbox, "../etc/passwd", s) == "bad-card"
    assert s.calls == []


def test_sweep_retries_only_cards_with_attempts(dirs):
    j, t, inbox = dirs
    _merged(j, t, "factory-9")
    _merged(j, t, "factory-8")  # old merge, never attempted: the sweep must not ping history
    (j / "factory-9.merged.ping-attempts").write_text("1\n")
    _merged(j, t, "factory-7")
    (j / "factory-7.merged.ping-attempts").write_text("3\n")
    s = FakeSender([True])
    res = mc.sweep(str(j), str(t), inbox_dir=str(inbox), sender=s,
                   creds_available=lambda: True, targets=TARGETS)
    assert res == {"factory-9": "pinged", "factory-7": "gave-up"}
    assert [c["feature"] for c in s.calls] == ["factory-9"]


def test_secrets_never_logged(dirs, tmp_path, monkeypatch, capsys):
    """Default sender reads a temp env file; sentinel URL/key stay out of logs, output and markers."""
    j, t, inbox = dirs
    _merged(j, t, "factory-9")
    envf = tmp_path / "webhook.env"
    envf.write_text(f"GROKBOT_WEBHOOK_URL={SECRET_URL}\nGROKBOT_WEBHOOK_KEY={SECRET_KEY}\n")
    seen = {}

    class Resp:
        status = 500
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def fake_urlopen(req, timeout=20):
        seen["body"] = req.data.decode()
        return Resp()

    import urllib.request
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    rc = mc.main(["ping", "--card", "factory-9", "--jobs-dir", str(j), "--tasks-dir", str(t),
                  "--inbox-dir", str(inbox), "--env-file", str(envf)])
    assert rc == 0
    out = capsys.readouterr()
    texts = [out.out, out.err, seen["body"]] + [p.read_text() for p in j.iterdir() if p.is_file()]
    for text in texts:
        assert SECRET_URL not in text and SECRET_KEY not in text
    assert (j / "factory-9.merged.ping-attempts").read_text().strip() == "1"


def test_main_never_fails(dirs, monkeypatch):
    j, t, inbox = dirs
    _merged(j, t, "factory-9")
    monkeypatch.setattr(mc, "ping_merged", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
    assert mc.main(["ping", "--card", "factory-9", "--jobs-dir", str(j), "--tasks-dir", str(t)]) == 0
    assert mc.main(["sweep", "--jobs-dir", str(j), "--tasks-dir", str(t)]) == 0


def test_gate_and_reaper_call_the_module_without_failing():
    gate = GATE_SH.read_text()
    assert "factory.kanban.merge_checkin ping --card \"$CARD\"" in gate
    # the ping runs after .merged is written and cannot change the exit status
    assert gate.index("> \"$J/$CARD.merged\"") < gate.index("merge_checkin ping")
    line = [ln for ln in gate.splitlines() if "merge_checkin ping" in ln][0]
    assert "|| true" in line or "|| true" in gate[gate.index("merge_checkin ping"):][:400]
    reaper = REAPER_SH.read_text()
    assert "factory.kanban.merge_checkin sweep" in reaper
