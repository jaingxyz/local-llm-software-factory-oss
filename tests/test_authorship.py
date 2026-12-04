"""factory-59 authorship-survival metric.  Fixtures only (plus one tmp git repo)."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from factory.metrics import api
from factory.metrics.authorship import (
    BlameLine,
    CardPR,
    Commit,
    RoundStatus,
    attribute_card,
    collect_card_pr,
    parse_blame_porcelain,
    parse_status_file,
    read_rounds,
    record_merge,
    summarize_cards,
    write_results,
)

CLAUDE = "Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"


def sha(n: int) -> str:
    return f"{n:040x}"


def lines(s: str, n: int, text: str = "x = 1") -> list[BlameLine]:
    return [BlameLine(s, text) for _ in range(n)]


# Card A: local-only, two strands rounds, r2 approved.
CARD_A = CardPR(
    card="factory-70-local-only", pr_number=90, merge_sha=sha(0xA0),
    commits=[
        Commit(sha(0xA1), "factory-70-local-only r1: uncommitted SDE changes (auto-commit by job)", insertions=10),
        Commit(sha(0xA2), "factory-70 r2: fix review", insertions=4),
    ],
    rounds=[RoundStatus(1, "done", "strands", "CHANGES REQUESTED"),
            RoundStatus(2, "done", "strands", "APPROVE")],
    blame=lines(sha(0xA1), 7) + [BlameLine(sha(0xA1), "   ")] + lines(sha(0xA2), 4)
    + lines(sha(0x999), 20),  # pre-existing lines: not PR-introduced
)

# Card B: strands r1, claude r3 via trailer while status says strands (missed),
# plus a merge-from-main commit.
CARD_B = CardPR(
    card="factory-71-escalated", pr_number=91, merge_sha=sha(0xB0),
    commits=[
        Commit(sha(0xB1), "factory-71-escalated r1: uncommitted SDE changes (auto-commit by job)", insertions=20),
        Commit(sha(0xB2), "Merge remote-tracking branch 'origin/main' into card/factory-71-escalated",
               parents=(sha(1), sha(2))),
        Commit(sha(0xB3), "factory-71 r3: rewrite", body=f"details\n\n{CLAUDE}\n", insertions=15),
    ],
    rounds=[RoundStatus(1, "done", "strands", "CHANGES REQUESTED"),
            RoundStatus(2, "failed", "strands", None),
            RoundStatus(3, "done", "strands", "APPROVE")],
    blame=lines(sha(0xB1), 5) + lines(sha(0xB3), 15) + lines(sha(0xB2), 2),
)

# Card C: 46a-like, cloud round 4 from a Cursor Agent author, no status for r4.
CARD_C = CardPR(
    card="factory-46a-cloud", pr_number=92, merge_sha=sha(0xC0),
    commits=[
        Commit(sha(0xC1), "factory-46a-cloud r1: auto", insertions=6),
        Commit(sha(0xC4), "factory-46a r4: cloud pass", author_name="Cursor Agent",
               author_email="cursoragent@cursor.com", insertions=3),
    ],
    rounds=[RoundStatus(1, "done", "agy", "APPROVE")],
    blame=lines(sha(0xC1), 6) + lines(sha(0xC4), 3),
)

# Card D: catch-up PR #15, excluded.
CARD_D = CardPR(
    card="catch-up", pr_number=15, merge_sha=sha(0xD0),
    commits=[Commit(sha(0xD1), "catch up", insertions=500)],
    rounds=[], blame=lines(sha(0xD1), 500),
)

# Card E: no round in subject, two coder rounds -> unattributed.
CARD_E = CardPR(
    card="factory-72-mystery", pr_number=93, merge_sha=sha(0xE0),
    commits=[Commit(sha(0xE1), "fix: tidy up", insertions=2)],
    rounds=[RoundStatus(1, "done", "strands", "CHANGES REQUESTED"),
            RoundStatus(2, "done", "hermes", "APPROVE")],
    blame=lines(sha(0xE1), 2),
)

# Card F: single local round approved first time; subject has no round.
CARD_F = CardPR(
    card="factory-73-first-time", pr_number=94, merge_sha=sha(0xF0),
    commits=[Commit(sha(0xF1), "factory-73: add docs", insertions=5)],
    rounds=[RoundStatus(1, "done", "hermes", "APPROVE")],
    blame=lines(sha(0xF1), 5),
)

ALL = [CARD_A, CARD_B, CARD_C, CARD_D, CARD_E, CARD_F]


def test_local_only_card():
    r = attribute_card(CARD_A)
    assert r.lines == {"local": 11, "agy": 0, "claude": 0, "cloud": 0, "unknown": 0}
    assert r.gaps["whitespace_only_lines"] == 1
    assert not r.escalated and r.rounds_to_merge == 2
    assert r.first_round_class == "local" and not r.first_round_approved
    # survival: r1 inserted 10, 8 still blamed (incl. whitespace); r2 4/4
    assert (r.local_inserted, r.local_survived) == (14, 12)


def test_commit_evidence_beats_status_and_merge_from_main_labelled():
    r = attribute_card(CARD_B)
    assert r.lines["claude"] == 15 and r.lines["local"] == 5
    assert r.escalated and r.coder_rounds[3] == "claude"
    assert r.gaps["status_missed_engine"] == 1
    assert r.gaps["merge_from_main_commits"] == 1 and r.gaps["merge_commit_lines"] == 2
    assert r.rounds_to_merge == 3
    assert r.local_inserted == 20 and r.local_survived == 5
    ev = {a.sha: a for a in r.commits}
    assert ev[sha(0xB3)].evidence == "trailer" and ev[sha(0xB2)].gap == "merge_from_main"


def test_cursor_author_is_cloud_even_without_status():
    r = attribute_card(CARD_C)
    assert r.lines["cloud"] == 3 and r.lines["agy"] == 6
    assert r.escalated and r.coder_rounds == {1: "agy", 4: "cloud"} and r.rounds_to_merge == 4
    assert r.first_round_class == "agy"


def test_unattributed_commit_is_unknown_gap():
    r = attribute_card(CARD_E)
    assert r.lines["unknown"] == 2 and r.gaps["unattributed_commits"] == 1


def test_single_round_fallback():
    r = attribute_card(CARD_F)
    assert r.lines["local"] == 5 and r.first_round_approved and r.first_round_class == "local"


def test_summary_across_fixtures():
    s = summarize_cards(attribute_card(c) for c in ALL)
    assert s["cards"] == 5
    assert s["lines_by_class"] == {"local": 21, "agy": 6, "claude": 15, "cloud": 3, "unknown": 2}
    assert s["pr_lines"] == 47
    assert s["share_by_class"]["local"] == round(21 / 47, 4)
    assert s["cards_zero_claude_cloud_rounds"] == {"count": 3, "share": 0.6}
    assert s["first_round_local_approval"] == {"approved": 1, "local_first_rounds": 4}
    assert s["rounds_to_merge_mean"] == {"local_only": round((2 + 2 + 1) / 3, 3), "escalated": 3.5}
    assert s["local_survival"]["local_only_cards"] == round(17 / 19, 4)
    assert s["local_survival"]["escalated_cards"] == 0.25
    assert [e["pr_number"] for e in s["excluded"]] == [15]
    assert s["gaps"]["unattributed_commits"] == 1


def test_record_merge_per_merge_and_api(tmp_path):
    for c in ALL:
        record_merge(c)
    record_merge(CARD_A)  # re-recording replaces, not duplicates
    d = api.authorship_survival()
    assert d["schema"] == 1 and d["kind"] == "factory.authorship_survival"
    assert d["latest"] == CARD_A.card
    assert len(d["cards"]) == 6
    assert api.authorship_summary()["cards"] == 5
    a = [c for c in d["cards"] if c["card"] == CARD_A.card][0]
    assert a["local_survival"] == round(12 / 14, 4)


def test_write_results_roundtrip(tmp_path):
    p = tmp_path / "a.json"
    write_results([attribute_card(CARD_B)], str(p))
    assert json.loads(p.read_text())["cards"][0]["coder_rounds"] == {"1": "local", "3": "claude"}


@pytest.mark.parametrize("text,expected", [
    ("done engine=strands tests=1 guest=skip review_route=x verdict=CHANGES REQUESTED\n",
     ("done", "strands", "CHANGES REQUESTED")),
    ("done engine=claude tests=0 review_route=x verdict=APPROVE", ("done", "claude", "APPROVE")),
    ("failed empty round engine=strands rc=1", ("failed", "strands", None)),
    ("aborted watchdog-timeout", ("aborted", None, None)),
    ("done engine=none tests=0", ("done", None, None)),
    ("", ("unknown", None, None)),
])
def test_parse_status_file(text, expected):
    assert parse_status_file(text) == expected


def test_read_rounds(tmp_path):
    (tmp_path / "factory-9-x.r1.status").write_text("done engine=strands tests=1 verdict=CHANGES REQUESTED")
    (tmp_path / "factory-9-x.r2.status").write_text("done engine=claude tests=0 verdict=APPROVE")
    (tmp_path / "factory-9-xy.r1.status").write_text("done engine=agy")
    rs = read_rounds(str(tmp_path), "factory-9-x")
    assert [(r.round, r.engine) for r in rs] == [(1, "strands"), (2, "claude")]


def test_parse_blame_porcelain():
    a, b = sha(1), sha(2)
    text = (f"{a} 1 1 2\nauthor X\nfilename f\n\tline one\n"
            f"{a} 2 2\nauthor X\nfilename f\n\t\n"
            f"{b} 3 3 1\nauthor Y\nfilename f\n\tthird\n")
    out = parse_blame_porcelain(text, "f")
    assert [(x.sha, x.content) for x in out] == [(a, "line one"), (a, ""), (b, "third")]


def _git(repo, *args, env=None):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True,
                          text=True, env=env).stdout.strip()


def test_collector_on_tmp_repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull,
           "GIT_AUTHOR_NAME": "Dev", "GIT_AUTHOR_EMAIL": "dev@example.invalid",
           "GIT_COMMITTER_NAME": "Dev", "GIT_COMMITTER_EMAIL": "dev@example.invalid"}
    g = lambda *a: _git(repo, *a, env=env)  # noqa: E731
    g("init", "-q", "-b", "main")
    (repo / "base.txt").write_text("base\n")
    g("add", "."); g("commit", "-qm", "init")
    g("checkout", "-qb", "card/factory-80-demo")
    (repo / "f.py").write_text("a = 1\nb = 2\nc = 3\n")
    g("add", "."); g("commit", "-qm", "factory-80-demo r1: uncommitted SDE changes (auto-commit by job)")
    (repo / "f.py").write_text("a = 1\nb = 20\nc = 3\nd = 4\n")
    g("add", "."); g("commit", "-qm", f"factory-80 r2: review fixes\n\n{CLAUDE}")
    g("checkout", "-q", "main")
    g("merge", "--no-ff", "-qm", "Merge pull request #120 from someone/card/factory-80-demo",
      "card/factory-80-demo")
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    (jobs / "factory-80-demo.r1.status").write_text("done engine=strands tests=1 verdict=CHANGES REQUESTED")
    (jobs / "factory-80-demo.r2.status").write_text("done engine=claude tests=0 verdict=APPROVE")

    pr = collect_card_pr(str(repo), "HEAD", str(jobs))
    assert pr.card == "factory-80-demo" and pr.pr_number == 120
    r = attribute_card(pr)
    assert r.lines == {"local": 2, "agy": 0, "claude": 2, "cloud": 0, "unknown": 0}
    assert (r.local_inserted, r.local_survived) == (3, 2)
    assert r.escalated and r.rounds_to_merge == 2
