# Card branch sync (docs/design/review-and-merge.md "Card branch sync"): ops/hermes/factory-card-sync.sh
# brings an approved card branch up to date with its base before the merge. Real git, temp repos, no network.
import os
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SYNC = REPO_ROOT / "ops" / "hermes" / "factory-card-sync.sh"
GATE = REPO_ROOT / "ops" / "hermes" / "factory-review-merge-gate.sh"
CARD = "test-card"
BR = f"card/{CARD}"


def git(cwd, *args, check=True):
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid", GIT_TERMINAL_PROMPT="0",
               GIT_CONFIG_GLOBAL="/dev/null")
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=check, env=env)


def commit(cwd, name, text, msg):
    (Path(cwd) / name).write_text(text)
    git(cwd, "add", name)
    git(cwd, "commit", "-q", "-m", msg)


def setup(tmp_path):
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    main = tmp_path / "repo"
    git(tmp_path, "clone", "-q", str(origin), str(main))
    git(main, "checkout", "-q", "-b", "main")
    commit(main, "shared.txt", "a\nb\nc\n", "base")
    git(main, "push", "-q", "origin", "main")
    wt = tmp_path / "wt"
    git(main, "worktree", "add", "-q", "-b", BR, str(wt), "origin/main")
    return origin, main, wt


def advance_main(main, name, text):
    git(main, "checkout", "-q", "main")
    git(main, "pull", "-q", "--ff-only", "origin", "main")
    commit(main, name, text, f"sibling {name}")
    git(main, "push", "-q", "origin", "main")


def run_sync(wt, note=None):
    args = ["bash", str(SYNC), str(wt), CARD, "main"] + ([str(note)] if note else [])
    return subprocess.run(args, capture_output=True, text=True,
                          env=dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
                                   GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid",
                                   GIT_CONFIG_GLOBAL="/dev/null"))


def remote_head(origin, ref):
    return git(origin, "rev-parse", ref).stdout.strip()


def test_up_to_date_branch_is_pushed_fast_forward(tmp_path):
    origin, main, wt = setup(tmp_path)
    commit(wt, "card.txt", "x\n", "card change")
    r = run_sync(wt)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "pushed card/test-card (fast-forward)" in r.stdout
    assert remote_head(origin, BR) == git(wt, "rev-parse", "HEAD").stdout.strip()


def test_behind_base_with_clean_merge_is_merged_and_pushed(tmp_path):
    origin, main, wt = setup(tmp_path)
    commit(wt, "card.txt", "x\n", "card change")
    git(wt, "push", "-q", "origin", f"{BR}:refs/heads/{BR}")
    advance_main(main, "other.txt", "sibling\n")
    r = run_sync(wt)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "merged origin/main" in r.stdout
    head = git(wt, "rev-parse", "HEAD").stdout.strip()
    assert remote_head(origin, BR) == head
    assert git(wt, "merge-base", "--is-ancestor", "origin/main", "HEAD", check=False).returncode == 0
    # the base branch itself is never pushed to
    assert remote_head(origin, "main") == git(main, "rev-parse", "main").stdout.strip()


def test_conflict_is_aborted_and_leaves_a_fix_round_note(tmp_path):
    origin, main, wt = setup(tmp_path)
    commit(wt, "shared.txt", "a\nCARD\nc\n", "card edit")
    git(wt, "push", "-q", "origin", f"{BR}:refs/heads/{BR}")
    before = git(wt, "rev-parse", "HEAD").stdout.strip()
    advance_main(main, "shared.txt", "a\nSIBLING\nc\n")
    note = tmp_path / "jobs" / "test-card.r3.note"
    note.parent.mkdir()
    r = run_sync(wt, note)
    assert r.returncode == 3, r.stdout + r.stderr
    assert "CONFLICT merging origin/main" in r.stdout and "shared.txt" in r.stdout
    assert git(wt, "rev-parse", "HEAD").stdout.strip() == before
    assert git(wt, "status", "--porcelain").stdout.strip() == ""
    text = note.read_text()
    assert "git merge --no-edit origin/main" in text and "shared.txt" in text


def test_locally_rebased_reviewed_head_replaces_stale_remote_with_lease(tmp_path):
    origin, main, wt = setup(tmp_path)
    commit(wt, "card.txt", "old\n", "old card change")
    git(wt, "push", "-q", "origin", f"{BR}:refs/heads/{BR}")
    advance_main(main, "other.txt", "sibling\n")
    # the round rebased the branch locally onto the newer base and amended (as an engine would)
    git(wt, "fetch", "-q", "origin", "main")
    git(wt, "rebase", "-q", "origin/main")
    commit(wt, "card.txt", "new\n", "reviewed card change")
    r = run_sync(wt)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "--force-with-lease" in r.stdout
    assert remote_head(origin, BR) == git(wt, "rev-parse", "HEAD").stdout.strip()


def test_dirty_tracked_tree_is_not_merged(tmp_path):
    origin, main, wt = setup(tmp_path)
    commit(wt, "card.txt", "x\n", "card change")
    advance_main(main, "other.txt", "sibling\n")
    (wt / "card.txt").write_text("dirty\n")
    r = run_sync(wt)
    assert r.returncode == 2
    assert "uncommitted tracked changes" in r.stdout
    assert (wt / "card.txt").read_text() == "dirty\n"


def test_refuses_card_branch_as_base_and_missing_worktree(tmp_path):
    r = subprocess.run(["bash", str(SYNC), str(tmp_path / "nope"), CARD, "main"], capture_output=True, text=True)
    assert r.returncode == 2
    origin, main, wt = setup(tmp_path)
    r = subprocess.run(["bash", str(SYNC), str(wt), CARD, "card/other"], capture_output=True, text=True)
    assert r.returncode == 2 and "refusing base" in r.stdout


def test_gate_calls_card_sync_and_stops_on_conflict():
    s = GATE.read_text()
    assert "factory-card-sync.sh" in s
    i = s.index('"$_sync" "$WT" "$CARD" "$_sync_base"')
    tail = s[i:s.index("APPROVE + acceptable tests ->", i)]
    assert "-eq 3" in tail and "exit 1" in tail and ".failed" in tail
    assert "--force" not in s.replace("--force-with-lease", "")  # the gate itself never force-pushes
    assert "FACTORY_CARD_SYNC" in s


def test_sync_script_never_targets_base_or_deletes():
    s = SYNC.read_text()
    assert "--no-verify" not in s and "--delete" not in s and "push -f" not in s and " --force " not in s
    assert '"$BR:refs/heads/$BR"' in s



def test_merge_failure_without_conflict_returns_2_and_writes_no_note(tmp_path):
    origin, main, wt = setup(tmp_path)
    commit(wt, "card.txt", "x\n", "card change")
    git(wt, "push", "-q", "origin", f"{BR}:refs/heads/{BR}")
    advance_main(main, "new.txt", "sibling\n")
    # an untracked file in the worktree would be overwritten by the merge -> merge fails, not a conflict
    (wt / "new.txt").write_text("untracked\n")
    note = tmp_path / "jobs" / "test-card.r3.note"
    note.parent.mkdir()
    r = run_sync(wt, note)
    assert r.returncode == 2, r.stdout + r.stderr
    assert "no unmerged files" in r.stdout
    assert not note.exists()
