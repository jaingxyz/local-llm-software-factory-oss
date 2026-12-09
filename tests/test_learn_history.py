"""Tests for factory/learn/history.py — parsing card outcomes."""
import json
import os
from factory.learn.history import parse_history, _classify_card_kind, _extract_blocker_categories, extract_blocker_findings


def test_classify_card_kind_and_blockers():
    kind = _classify_card_kind("factory-21", ["factory/runner/auto_recovery.py"], ["recovery"])
    assert kind == "runner"
    kind_learn = _classify_card_kind("factory-23", ["factory/learn/history.py"], ["learn"])
    assert kind_learn == "learn"

    cats = _extract_blocker_categories(
        "1. BLOCKING: tests writing into real state in tests/test_foo.py\n"
        "2. MAJOR: wrong arg order when calling runner hook\n"
        "3. MINOR: malformed scripts in ops/hermes"
    )
    assert "tests writing into real state" in cats
    assert "wrong arg order" in cats
    # MINOR findings should not be counted as blockers
    assert "malformed scripts" not in cats


def test_extract_blocker_categories_no_false_positives():
    clean_approve = (
        "Summary: All tests pass. Factory flags must stay off. tmp_path used correctly.\n"
        "Major changes look solid.\n"
        "VERDICT: APPROVE"
    )
    assert _extract_blocker_categories(clean_approve) == []


def test_parse_history_full(tmp_path):
    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir()
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()

    # Create task spec
    task_file = tasks_dir / "card-1.md"
    task_file.write_text("Card card-1. Data class: O. Files: factory/runner/hooks.py, tests/test_hooks.py")

    # Round 1: failed empty round
    (jobs_dir / "card-1.r1.status").write_text("failed empty round engine=hermes rc=0")
    (jobs_dir / "card-1.r1.tests.log").write_text("1 failed, 5 passed in 0.2s")
    (jobs_dir / "card-1.r1.review.md").write_text(
        "1. BLOCKING: tests writing into real state\nVERDICT: CHANGES REQUESTED"
    )

    # Round 2: approved
    (jobs_dir / "card-1.r2.status").write_text("done engine=strands tests=0 verdict=APPROVE")
    (jobs_dir / "card-1.r2.tests.log").write_text("6 passed in 0.2s")
    (jobs_dir / "card-1.r2.review.md").write_text("All findings resolved.\nVERDICT: APPROVE")

    # Decisions log
    decisions_file = state_dir / "decisions.jsonl"
    decisions_file.write_text(
        json.dumps({"row_type": "routing_decision", "card": "card-1", "engine": "hermes", "data_class": "class-O"}) + "\n"
        + json.dumps({"row_type": "outcome", "card": "card-1", "rounds": 2, "claude_verdict": "APPROVE"}) + "\n"
    )

    history = parse_history(
        jobs_dir=str(jobs_dir),
        decisions_path=str(decisions_file),
        tasks_dir=str(tasks_dir),
        state_dir=str(state_dir),
    )

    assert "card-1" in history
    rec = history["card-1"]
    assert rec.card == "card-1"
    assert rec.data_class == "class-O"
    assert rec.card_kind == "runner"
    assert rec.engine_per_round[1] == "hermes"
    assert rec.engine_per_round[2] == "strands"
    assert rec.rounds_to_merge == 2
    assert rec.empty_rounds == 1
    assert rec.claude_verdict == "APPROVE"
    assert "tests writing into real state" in rec.blocker_categories
    assert rec.test_counts["r2"]["passed"] == 6


# ── review-finding formats (regression tests built from real Plumerize review lines) ──

# factory-166-plum-ai-provider-interface.r1: severity and location inside one bold span.
_PLUM_166_R1 = """## Findings
1. **BLOCKING `src/lib/config.ts:142`** - Problem: the line reads `imageApiKey: get('AZURE_IMAGE_SUBSCRIPTION_KEY') ?? ...`. That is a syntax error.
2. **BLOCKING commit a3fc738 message** - Problem: the line is `Design impact: none — no docs/design changes in this PR.`
3. **MAJOR `docs/design/platform-plan.md:312`** - Problem: the env-var list for AI text and image doesn't include the new `AI_BASE_URL`.

VERDICT: CHANGES REQUESTED
"""

# factory-180-plum-typed-config.r1: bold severity only, location after the bold span.
_PLUM_180_R1 = """## Findings
1. **MAJOR** `tests/config.test.ts:64-71` – The "error messages do not leak secret values" test never runs its check.
2. **MINOR** `docs/design/platform-plan.md:313` – Part 1 still says the code falls back to `VITE_*` copies of the OAuth secrets.

VERDICT: CHANGES REQUESTED
"""

# factory-166-plum-ai-provider-interface.r3: heading-only finding, problem in the next bullet,
# after a prior-round recap section.
_PLUM_166_R3 = """**Summary.** All six round-2 findings are fixed.

### Prior-round findings
1. **BLOCKING, `src/lib/config.ts:142` syntax error: fixed.** `get('AZURE_IMAGE_SUBSCRIPTION_KEY')` is restored.
2. **MAJOR, docs env list: fixed.** The new variables are listed.

## Findings
1. **MAJOR `src/lib/ai-provider.ts:142`, `api-server.js:447`/`api-server.js:8192`, `docs/design/platform-plan.md:312`**
   - **Problem:** no configuration routes `/api/ai/generate` to the OpenAI-compatible adapter.
   - **Fix:** in `api-server.js`:

VERDICT: CHANGES REQUESTED
"""

# factory-180-plum-typed-config.r2: bold-label recap inside the summary, current finding under ## Findings.
_PLUM_180_R2 = """## Summary
**Round-1 findings:**
1. MAJOR, empty leak test – **fixed.** `tests/config.test.ts:65-76` now loops over a bad `PORT`.
2. MINOR, stale `VITE_*` sentence – **fixed** at `docs/design/platform-plan.md:313`.

## Part 1 — Spec and correctness
The spec is otherwise met.

## Findings
1. **BLOCKING** `docs/design/platform-plan.md:313` – The PR touches `docs/design/`, but no commit message has a `Plan update: none — <reason>` line.

VERDICT: CHANGES REQUESTED
"""

# factory-181-plum-compose-local.r2: "## Prior findings (round 1)" recap, only MINOR findings this round.
_PLUM_181_R2 = """## Prior findings (round 1)

1. **BLOCKING, `.env.example` parsed as YAML — fixed.** `tests/compose.test.ts:16` now uses `dotenv.parse`.
2. **MAJOR, app key templates deleted — fixed.** `.env.example:8-65` restores every key name.

## Findings

1. **MINOR** `compose.yml:11`, `.env.example:74` — the `DATABASE_URL` password is the literal three characters `***`.

VERDICT: APPROVE
"""

# factory-182-plum-session-store.r1: bold severity, location after it, em dash before the text.
_PLUM_182_R1 = """## Findings
1. **BLOCKING** `daf5ac2` commit message, line 6 — the design-impact gate will refuse the merge.
2. **MAJOR** `docs/design/platform-plan.md:346`, `:727`, `:267` — design doc left stale.

VERDICT: CHANGES REQUESTED
"""

# factory-160-plum-baseline-tests.r2: bold severity, location list, problem in the next bullet.
_PLUM_160_R2 = """## Findings
1. **MAJOR** `PR_TITLE:1`, `PR_BODY.md:1`, `state/stall/round_check_factory-160-plum-baseline-tests.json:1` (added in commit d23aaf9)
   - **Problem:** three factory files are committed to the product repo.
   - **Fix:** remove the three paths from the branch with a new commit.

VERDICT: CHANGES REQUESTED
"""


def _sev_texts(text):
    return [(sev, finding) for sev, finding, _theme in extract_blocker_findings(text)]


def test_plum_severity_and_location_in_one_bold_span():
    got = _sev_texts(_PLUM_166_R1)
    assert [s for s, _ in got] == ["BLOCKING", "BLOCKING", "MAJOR"]
    assert got[0][1].startswith("`src/lib/config.ts:142`: Problem: the line reads")
    assert got[1][1].startswith("commit a3fc738 message: Problem: the line is")
    assert got[2][1].startswith("`docs/design/platform-plan.md:312`: Problem:")


def test_plum_bold_severity_then_location_and_minor_skipped():
    got = _sev_texts(_PLUM_180_R1)
    assert len(got) == 1
    sev, finding = got[0]
    assert sev == "MAJOR"
    assert finding.startswith("`tests/config.test.ts:64-71`")
    assert "never runs its check" in finding


def test_plum_heading_only_finding_takes_problem_bullet_and_skips_recap_heading():
    got = _sev_texts(_PLUM_166_R3)
    assert len(got) == 1
    sev, finding = got[0]
    assert sev == "MAJOR"
    assert "`src/lib/ai-provider.ts:142`" in finding
    assert "no configuration routes `/api/ai/generate` to the OpenAI-compatible adapter" in finding


def test_plum_bold_label_recap_skipped_current_finding_kept():
    got = _sev_texts(_PLUM_180_R2)
    assert [s for s, _ in got] == ["BLOCKING"]
    assert "no commit message has a `Plan update: none" in got[0][1]
    assert "empty leak test" not in got[0][1]


def test_plum_prior_findings_heading_recap_skipped():
    assert _sev_texts(_PLUM_181_R2) == []


def test_plum_em_dash_separator():
    got = _sev_texts(_PLUM_182_R1)
    assert [s for s, _ in got] == ["BLOCKING", "MAJOR"]
    assert "design-impact gate will refuse the merge" in got[0][1]
    assert "design doc left stale" in got[1][1]


def test_plum_location_list_with_problem_bullet():
    got = _sev_texts(_PLUM_160_R2)
    assert [s for s, _ in got] == ["MAJOR"]
    assert "`PR_TITLE:1`" in got[0][1]
    assert "three factory files are committed to the product repo" in got[0][1]


def test_old_colon_form_unchanged():
    text = "1. **BLOCKING: the guest suite failed** (guest.log). Two failures.\n- MAJOR - docs are missing.\n"
    got = _sev_texts(text)
    assert got[0] == ("BLOCKING", "the guest suite failed (guest.log). Two failures.")
    assert got[1][0] == "MAJOR" and "docs are missing" in got[1][1]


def test_prose_starting_with_severity_word_is_not_a_finding():
    text = "Major refactors are out of scope for this card.\nThe blocking issue was already fixed.\n"
    assert _sev_texts(text) == []


def test_resolved_label_in_recap_bullet_is_skipped():
    text = ("**Previous findings:**\n- **MAJOR — fixed.** The test is now `test_x`.\n"
            "\n## Findings\n- **MAJOR** current issue.\n")
    got = _sev_texts(text)
    assert len(got) == 1 and "current issue" in got[0][1]


def test_dunder_paths_and_inline_bold_are_kept():
    cases = {
        "1. MAJOR: `factory/__init__.py` imports flags at load time": "`factory/__init__.py` imports flags at load time",
        "1. **MAJOR** `factory/__main__.py:3` – text": "`factory/__main__.py:3`",
        "1. MAJOR: the **fixture** leaks": "the **fixture** leaks",
        "1. **MAJOR — `factory/__init__.py:3`**: text here": "`factory/__init__.py:3`",
    }
    for text, want in cases.items():
        got = _sev_texts(text)
        assert len(got) == 1, text
        assert want in got[0][1], (text, got)


def test_bold_label_recap_ends_at_next_heading():
    text = ("**Round-1 findings:**\n1. **MAJOR, a – fixed.** x\n\n"
            "## Blocking issues\n1. **BLOCKING** current issue here.\n")
    got = _sev_texts(text)
    assert got == [("BLOCKING", "current issue here.")]


def test_recap_words_need_word_boundaries():
    from factory.learn.history import _recap_kind
    for title in ["Findings by priority", "Unfixed findings", "Findings (unhandled errors)",
                  "Findings that must be addressed before merge:", "Findings to be fixed",
                  "Findings", "New findings", "Findings (round 3)"]:
        assert not _recap_kind(title), title
    for title in ["Round 1 findings", "Previous review findings", "Prior findings (round 1)",
                  "Status of r2 findings", "Round-1 findings:"]:
        assert _recap_kind(title), title


def test_none_summary_lines_are_not_findings():
    assert _sev_texts("- BLOCKING issues: none\n**MAJOR findings:** None.\n") == []
    got = _sev_texts("1. **MAJOR**: none of the required tests exist.")
    assert len(got) == 1 and "none of the required tests exist" in got[0][1]


def test_resolved_status_after_closing_bold_is_skipped():
    text = "## Previous review\n1. MAJOR, empty leak test – **fixed.** text\n1. **MAJOR, not fixed:** `x.py:3`. still broken\n"
    got = _sev_texts(text)
    assert len(got) == 1 and "still broken" in got[0][1]


def test_code_fence_comments_are_not_headings():
    text = "```bash\n# status of prior findings\necho hi\n```\n## Findings\n1. **MAJOR** real finding.\n"
    assert _sev_texts(text) == [("MAJOR", "real finding.")]
