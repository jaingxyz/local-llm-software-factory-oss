# A fix_round request's note reaches the engine: factory-requests.py writes jobs/<card>.r<n>.note, which
# factory-job.sh adds to the round prompt (docs/design/review-and-merge.md "Card branch sync").
import importlib.util
import os
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load(tmp_path, monkeypatch):
    # Point the module's import-time path setup at the temp home before loading it, so no real
    # ~/.hermes state is created.
    monkeypatch.setenv("FACTORY_HERMES_HOME", str(tmp_path / "hermes-home"))
    spec = importlib.util.spec_from_file_location("factory_requests_note", REPO_ROOT / "ops" / "hermes" / "factory-requests.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "J", str(tmp_path), raising=False)
    monkeypatch.setattr(mod, "log", lambda *a, **k: None, raising=False)
    return mod


def test_request_note_is_written_for_the_round(tmp_path, monkeypatch):
    mod = _load(tmp_path, monkeypatch)
    p = mod.write_round_note({"note": "merge origin/main first", "from": "foreman"}, "c1", 3)
    assert p == str(tmp_path / "c1.r3.note")
    assert (tmp_path / "c1.r3.note").read_text() == "REQUEST NOTE (from foreman): merge origin/main first\n"


def test_existing_note_is_kept_and_request_note_appended(tmp_path, monkeypatch):
    mod = _load(tmp_path, monkeypatch)
    (tmp_path / "c1.r2.note").write_text("MERGE CONFLICT NOTE (card-sync): x\n")
    mod.write_round_note({"note": "also fix tests"}, "c1", 2)
    t = (tmp_path / "c1.r2.note").read_text()
    assert t.startswith("MERGE CONFLICT NOTE (card-sync): x\n")
    assert "REQUEST NOTE (from request): also fix tests" in t


def test_no_note_writes_nothing(tmp_path, monkeypatch):
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    mod = _load(tmp_path, monkeypatch)
    monkeypatch.setattr(mod, "J", str(jobs), raising=False)
    assert mod.write_round_note({}, "c1", 2) is None
    assert not list(jobs.iterdir())


def test_launch_fix_round_calls_write_round_note():
    s = (REPO_ROOT / "ops" / "hermes" / "factory-requests.py").read_text()
    i = s.index("def launch_fix_round")
    assert "write_round_note(r, card, n)" in s[i:i + 1200]


def test_duplicate_note_is_not_appended_twice(tmp_path, monkeypatch):
    mod = _load(tmp_path, monkeypatch)
    mod.write_round_note({"note": "rebase onto main", "from": "foreman"}, "c1", 2)
    mod.write_round_note({"note": "rebase onto main", "from": "foreman"}, "c1", 2)
    assert (tmp_path / "c1.r2.note").read_text().count("rebase onto main") == 1
