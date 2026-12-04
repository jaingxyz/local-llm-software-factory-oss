"""factory-review-merge-gate.sh tolerates only the listed live Strands flakes."""
from pathlib import Path

GATE = Path(__file__).resolve().parent.parent / "ops" / "hermes" / "factory-review-merge-gate.sh"


def test_gate_lists_both_live_strands_flakes():
    text = GATE.read_text(encoding="utf-8")
    line = next(l for l in text.splitlines() if l.startswith("FLAKES="))
    names = set(line.split("=", 1)[1].strip('"').split())
    assert names == {
        "tests/test_strands_session_live.py::test_strands_session_live_edit_one_line",
        "tests/test_strands_session_live.py::test_strands_session_live_create_hello",
    }
    assert "all(n in flakes for n in failed)" in text and "failed and" in text


MERGE_PR = Path(__file__).resolve().parent.parent / "ops" / "hermes" / "factory-merge-pr.sh"

def test_merge_pr_lists_both_live_strands_flakes():
    text = MERGE_PR.read_text(encoding="utf-8")
    line = next(l for l in text.splitlines() if l.startswith("FLAKES="))
    names = set(line.split("=", 1)[1].strip('"').split())
    assert names == {
        "tests/test_strands_session_live.py::test_strands_session_live_edit_one_line",
        "tests/test_strands_session_live.py::test_strands_session_live_create_hello",
    }
    assert "all(n in flakes for n in failed)" in text
    assert "_tolerate_live_flakes" in text
    assert text.index('ptrc=$(_tolerate_live_flakes "$TW"') < text.index(
        'git worktree remove --force "$TW" 2>/dev/null || true'
    )
    assert 'trc=$(_tolerate_live_flakes "$TW"' in text
    assert 'gh pr merge "$PR" --merge --match-head-commit' in text


def test_merge_pr_flushes_retry_marker_and_tolerates_empty_retry_parse():
    """#138 retried the flakes but still refused #139: the retry marker was
    flushed after pytest wrote to the same file, so split(marker)[-1] was empty
    and the helper returned rc 1. Flush before the child; treat retry rc 1 with
    no/only-flake ids as tolerated. Do not retry a non-1 pytest rc."""
    text = MERGE_PR.read_text(encoding="utf-8")
    helper = text.split("_tolerate_live_flakes() {", 1)[1].split("\n}\n", 1)[0]
    assert "f.flush()" in helper
    assert "if rc != 1:" in helper
    assert "if r.returncode == 1 and (not failed2 or all(n in flakes for n in failed2)):" in helper
