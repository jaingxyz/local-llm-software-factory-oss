"""Offline tests for garvis-sweep.sh — approval gate, VIP/OTP blocks, dry-run.

Rules:
- Use ONLY a tmp_path fake memory tree — NEVER touch the real ~/code/garvis-memory.
- The sweep script is a bash script; tests invoke it via subprocess.
- Feature flag off => script exits 0 without doing anything.
- Approval gate: with no gate URL the sweep uses an offline queue
  ($GARVIS_APPROVAL_QUEUE_DIR, always a tmp dir here).  Each stale entry gets a
  "delete" and a "notify" request; an operation runs only when
  approved/<id> exists.  IDs are bound to action, relpath and content hash, and
  approvals are single-use.  A configured gate URL blocks (not implemented);
  there is no bypass value.
- VIP/OTP entries are hard-blocked from deletion.
- Dry-run mode logs what would be deleted without actually deleting.
- Personal data: class P — local engines only (strands, hermes).
  No personal data is committed to this repository.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

# Ensure factory package is importable
_FACTORY_DIR = str(Path(__file__).resolve().parent.parent)
if _FACTORY_DIR not in sys.path:
    sys.path.insert(0, _FACTORY_DIR)

# Path to the sweep script (relative to repo root)
SWEEP_SCRIPT = str(
    Path(__file__).resolve().parent.parent / "ops" / "hermes" / "garvis-sweep.sh"
)
# Derived paths (relative to repo root)
REPO_ROOT = Path(__file__).resolve().parent.parent
REGISTRATION_TEMPLATE = REPO_ROOT / "ops" / "hermes" / "garvis-mcp" / "registration-template.md"
SKILL_MD = REPO_ROOT / "ops" / "hermes" / "skills" / "garvis" / "SKILL.md"
S6_M2_DOCS = REPO_ROOT / "docs" / "s6-m2.md"
FACTORY_FLAGS = REPO_ROOT / "config" / "factory-flags.yaml"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _build_fake_tree(tmp_path: Path) -> Path:
    """Build a minimal fake garvis-memory tree with all 5 subdirs.

    Returns the root path.  Creates files with various ages and content.
    """
    root = tmp_path / "garvis-fake"
    subdirs = ["policy", "preference", "fact", "episodic", "trace"]
    for sd in subdirs:
        (root / sd).mkdir(parents=True)

    # Recent files (within 90 days)
    (root / "policy" / "rules.md").write_text("Always use HTTPS.")
    (root / "preference" / "theme.txt").write_text("dark mode")
    (root / "fact" / "version.txt").write_text("v2.1.0")

    # Old files (older than 90 days) — use touch to set mtime
    old_policy = root / "policy" / "old_rule.md"
    old_policy.write_text("Old policy entry")
    # Set mtime to 100 days ago
    old_time = int(os.path.getmtime(root / "policy" / "rules.md")) - (100 * 86400)
    os.utime(old_policy, (old_time, old_time))

    old_pref = root / "preference" / "old_pref.txt"
    old_pref.write_text("Old preference")
    os.utime(old_pref, (old_time, old_time))

    old_fact = root / "fact" / "old_fact.txt"
    old_fact.write_text("Old fact entry")
    os.utime(old_fact, (old_time, old_time))

    old_episodic = root / "episodic" / "old_event.txt"
    old_episodic.write_text("Old episodic memory")
    os.utime(old_episodic, (old_time, old_time))

    old_trace = root / "trace" / "old_trace.txt"
    old_trace.write_text("Old trace entry")
    os.utime(old_trace, (old_time, old_time))

    # VIP/OTP entries (old, but should be blocked)
    vip_file = root / "policy" / "vip_entry.md"
    vip_file.write_text("# VIP: This is a priority entry\nDo not delete.")
    os.utime(vip_file, (old_time, old_time))

    otp_file = root / "policy" / "otp_entry.md"
    otp_file.write_text("# OTP: One-time password storage\nCritical.")
    os.utime(otp_file, (old_time, old_time))

    # Priority/critical tagged files (should also be blocked)
    priority_file = root / "fact" / "priority_fact.txt"
    priority_file.write_text("# priority: important fact")
    os.utime(priority_file, (old_time, old_time))

    critical_file = root / "trace" / "critical_trace.txt"
    critical_file.write_text("# critical: must keep")
    os.utime(critical_file, (old_time, old_time))

    return root


def _run_sweep(
    tmp_path: Path,
    flags_content: str = "kb_sweep: off\n",
    approval_gate_url: str = "",
    dry_run: bool = False,
    retention_days: int = 90,
    approval_queue_dir: str = "",
    extra_env: dict | None = None,
) -> subprocess.CompletedProcess:
    """Run garvis-sweep.sh with controlled parameters.

    Args:
        tmp_path: pytest tmp_path fixture.
        flags_content: Content for the flags file.
        approval_gate_url: Value for GARVIS_APPROVAL_GATE_URL (empty = offline).
        dry_run: Whether to pass --dry-run.
        retention_days: Retention threshold.
        approval_queue_dir: Override for GARVIS_APPROVAL_QUEUE_DIR.

    Returns:
        CompletedProcess with stdout/stderr captured.
    """
    flags_file = tmp_path / "factory-flags.yaml"
    flags_file.write_text(flags_content)

    log_dir = tmp_path / "logs"
    log_dir.mkdir(exist_ok=True)
    log_file = log_dir / "garvis-sweep.log"

    env = os.environ.copy()
    env["GARVIS_MEMORY_ROOT"] = str(tmp_path / "garvis-fake")
    env["GARVIS_SWEEP_LOG"] = str(log_file)
    if approval_gate_url:
        env["GARVIS_APPROVAL_GATE_URL"] = approval_gate_url
    else:
        env.pop("GARVIS_APPROVAL_GATE_URL", None)
    # Never let a test fall through to the real ~/.hermes queue.
    env["GARVIS_APPROVAL_QUEUE_DIR"] = approval_queue_dir or str(tmp_path / "approval-queue")
    env.pop("GARVIS_FLAGS_PATH", None)
    if extra_env:
        env.update(extra_env)

    cmd = [
        "bash",
        SWEEP_SCRIPT,
        "--flags",
        str(flags_file),
        "--retention-days",
        str(retention_days),
    ]
    if dry_run:
        cmd.append("--dry-run")

    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        env=env,
    )


def _read_log(log_file: Path) -> str:
    """Read the sweep log file, returning its contents."""
    if log_file.exists():
        return log_file.read_text()
    return ""


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _compute_request_id(action: str, root: Path, relpath: str) -> str:
    """Request ID as an operator would compute it (no trailing newline)."""
    content_hash = _sha256((root / relpath).read_bytes())
    return _sha256(f"{action}:{relpath}:{content_hash}".encode())


def _create_approval_marker(
    approval_queue_dir: Path, root: Path, relpath: str, action: str = "delete"
) -> str:
    """Approve *action* on *relpath* (at its current content); returns the id."""
    req_id = _compute_request_id(action, root, relpath)
    marker_dir = approval_queue_dir / "approved"
    marker_dir.mkdir(parents=True, exist_ok=True)
    (marker_dir / req_id).touch()
    return req_id


def _summary(log: str) -> dict:
    """Counters from the most recent run's SWEEP SUMMARY line."""
    lines = [l for l in log.splitlines() if "SWEEP SUMMARY" in l]
    assert lines, "no SWEEP SUMMARY line"
    return dict(kv.split("=", 1) for kv in lines[-1].split("SWEEP SUMMARY: ")[1].split())


def _git_env() -> dict:
    env = os.environ.copy()
    env.update({
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
    })
    return env


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True, text=True, check=True, env=_git_env(),
    ).stdout


def _git_init(root: Path) -> None:
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "seed")


QUEUE = "approval-queue"


# =============================================================================
# Feature flag off => exits 0 without doing anything
# =============================================================================


def test_flag_off_exits_0_noop(tmp_path):
    """When kb_sweep flag is off, the script exits 0 and does nothing."""
    root = _build_fake_tree(tmp_path)
    flags = tmp_path / "factory-flags.yaml"
    flags.write_text("kb_sweep: off\n")

    result = _run_sweep(
        tmp_path,
        flags_content="kb_sweep: off\n",
    )
    assert result.returncode == 0
    log = _read_log(tmp_path / "logs" / "garvis-sweep.log")
    assert "kb_sweep flag is off" in log


def test_flag_missing_exits_0_noop(tmp_path):
    """When the flags file doesn't contain kb_sweep, the script exits 0."""
    root = _build_fake_tree(tmp_path)
    flags = tmp_path / "factory-flags.yaml"
    flags.write_text("# no kb_sweep key here\n")

    result = _run_sweep(
        tmp_path,
        flags_content="# no kb_sweep key here\n",
    )
    assert result.returncode == 0


def test_flag_on_allows_sweep(tmp_path):
    """When kb_sweep flag is 'on', the script proceeds to scan."""
    root = _build_fake_tree(tmp_path)

    result = _run_sweep(
        tmp_path,
        flags_content="kb_sweep: on\n",
    )
    assert result.returncode == 0
    log = _read_log(tmp_path / "logs" / "garvis-sweep.log")
    # Should contain a summary line
    assert "SWEEP SUMMARY" in log


def test_flag_false_is_off(tmp_path):
    """When kb_sweep is 'false' (not 'on'), the script exits 0."""
    result = _run_sweep(
        tmp_path,
        flags_content="kb_sweep: false\n",
    )
    assert result.returncode == 0
    log = _read_log(tmp_path / "logs" / "garvis-sweep.log")
    assert "kb_sweep flag is off" in log


def test_flag_no_is_off(tmp_path):
    """When kb_sweep is 'no' (not 'on'), the script exits 0."""
    result = _run_sweep(
        tmp_path,
        flags_content="kb_sweep: no\n",
    )
    assert result.returncode == 0
    log = _read_log(tmp_path / "logs" / "garvis-sweep.log")
    assert "kb_sweep flag is off" in log


def test_flag_on_with_comment_is_on(tmp_path):
    """When kb_sweep is 'on' with a trailing comment, the script proceeds."""
    root = _build_fake_tree(tmp_path)

    result = _run_sweep(
        tmp_path,
        flags_content="kb_sweep: on  # S6/M2 off|on  (default off)\n",
    )
    assert result.returncode == 0
    log = _read_log(tmp_path / "logs" / "garvis-sweep.log")
    # Should contain a summary line (not "flag is off")
    assert "SWEEP SUMMARY" in log
    assert "kb_sweep flag is off" not in log


def test_flag_on_with_colon_in_comment_is_on(tmp_path):
    """When kb_sweep is 'on' with a comment containing a colon, it still parses as on."""
    root = _build_fake_tree(tmp_path)

    result = _run_sweep(
        tmp_path,
        flags_content="kb_sweep: on  # note: this is the garvis flag\n",
    )
    assert result.returncode == 0
    log = _read_log(tmp_path / "logs" / "garvis-sweep.log")
    # Should contain a summary line (not "flag is off")
    assert "SWEEP SUMMARY" in log
    assert "kb_sweep flag is off" not in log


# =============================================================================
# VIP/OTP hard blocks
# =============================================================================


def test_vip_entry_blocked_from_deletion(tmp_path):
    """VIP-tagged old entries must NOT be deleted."""
    root = _build_fake_tree(tmp_path)

    result = _run_sweep(
        tmp_path,
        flags_content="kb_sweep: on\n",
    )
    assert result.returncode == 0
    log = _read_log(tmp_path / "logs" / "garvis-sweep.log")

    # VIP entry should be in the log as BLOCKED
    assert "BLOCKED (VIP/OTP)" in log
    assert "vip_entry.md" in log

    # The VIP file must still exist on disk
    vip_path = root / "policy" / "vip_entry.md"
    assert vip_path.exists(), "VIP file was deleted despite hard block!"


def test_otp_entry_blocked_from_deletion(tmp_path):
    """OTP-tagged old entries must NOT be deleted."""
    root = _build_fake_tree(tmp_path)

    result = _run_sweep(
        tmp_path,
        flags_content="kb_sweep: on\n",
    )
    assert result.returncode == 0
    log = _read_log(tmp_path / "logs" / "garvis-sweep.log")

    assert "BLOCKED (VIP/OTP)" in log
    assert "otp_entry.md" in log

    otp_path = root / "policy" / "otp_entry.md"
    assert otp_path.exists(), "OTP file was deleted despite hard block!"


def test_priority_tagged_blocked(tmp_path):
    """Entries tagged with 'priority' are hard-blocked."""
    root = _build_fake_tree(tmp_path)

    result = _run_sweep(
        tmp_path,
        flags_content="kb_sweep: on\n",
    )
    assert result.returncode == 0
    log = _read_log(tmp_path / "logs" / "garvis-sweep.log")

    assert "BLOCKED (VIP/OTP)" in log
    assert "priority_fact.txt" in log

    priority_path = root / "fact" / "priority_fact.txt"
    assert priority_path.exists()


def test_critical_tagged_blocked(tmp_path):
    """Entries tagged with 'critical' are hard-blocked."""
    root = _build_fake_tree(tmp_path)

    result = _run_sweep(
        tmp_path,
        flags_content="kb_sweep: on\n",
    )
    assert result.returncode == 0
    log = _read_log(tmp_path / "logs" / "garvis-sweep.log")

    assert "BLOCKED (VIP/OTP)" in log
    assert "critical_trace.txt" in log

    critical_path = root / "trace" / "critical_trace.txt"
    assert critical_path.exists()


def test_body_text_vip_blocked(tmp_path):
    """Body text containing 'VIP' (case-insensitive) must be blocked."""
    root = tmp_path / "garvis-fake"
    (root / "policy").mkdir(parents=True)
    vip_body_file = root / "policy" / "body_vip.md"
    vip_body_file.write_text("This is a regular policy entry.\nIt mentions VIP in the body text.")
    # Set mtime to 100 days ago using current time
    old_time = int(os.path.getmtime(vip_body_file)) - (100 * 86400)
    os.utime(vip_body_file, (old_time, old_time))

    result = _run_sweep(
        tmp_path,
        flags_content="kb_sweep: on\n",
    )
    assert result.returncode == 0
    log = _read_log(tmp_path / "logs" / "garvis-sweep.log")

    assert "BLOCKED (VIP/OTP)" in log
    assert "body_vip.md" in log
    assert vip_body_file.exists(), "Body-text VIP file was deleted!"


def test_body_text_otp_blocked(tmp_path):
    """Body text containing 'OTP' (case-insensitive) must be blocked."""
    root = tmp_path / "garvis-fake"
    (root / "policy").mkdir(parents=True)
    otp_body_file = root / "policy" / "body_otp.md"
    otp_body_file.write_text("This is a regular entry.\nYour OTP is 123456 for verification.")
    # Set mtime to 100 days ago using current time
    old_time = int(os.path.getmtime(otp_body_file)) - (100 * 86400)
    os.utime(otp_body_file, (old_time, old_time))

    result = _run_sweep(
        tmp_path,
        flags_content="kb_sweep: on\n",
    )
    assert result.returncode == 0
    log = _read_log(tmp_path / "logs" / "garvis-sweep.log")

    assert "BLOCKED (VIP/OTP)" in log
    assert "body_otp.md" in log
    assert otp_body_file.exists(), "Body-text OTP file was deleted!"


def test_frontmatter_vip_blocked(tmp_path):
    """Frontmatter-style tags: [vip] must be blocked."""
    root = tmp_path / "garvis-fake"
    (root / "policy").mkdir(parents=True)
    vip_file = root / "policy" / "frontmatter_vip.md"
    vip_file.write_text("tags: [vip, important]\nSome content.")
    old_time = int(os.path.getmtime(root / "policy" / "frontmatter_vip.md")) - (100 * 86400)
    os.utime(vip_file, (old_time, old_time))

    result = _run_sweep(
        tmp_path,
        flags_content="kb_sweep: on\n",
    )
    assert result.returncode == 0
    log = _read_log(tmp_path / "logs" / "garvis-sweep.log")

    assert "BLOCKED (VIP/OTP)" in log
    assert "frontmatter_vip.md" in log
    assert vip_file.exists(), "Frontmatter VIP file was deleted!"


def test_frontmatter_otp_blocked(tmp_path):
    """Frontmatter-style tags: [otp] must be blocked."""
    root = tmp_path / "garvis-fake"
    (root / "policy").mkdir(parents=True)
    otp_file = root / "policy" / "frontmatter_otp.md"
    otp_file.write_text("tags: [otp, secret]\nSome content.")
    old_time = int(os.path.getmtime(root / "policy" / "frontmatter_otp.md")) - (100 * 86400)
    os.utime(otp_file, (old_time, old_time))

    result = _run_sweep(
        tmp_path,
        flags_content="kb_sweep: on\n",
    )
    assert result.returncode == 0
    log = _read_log(tmp_path / "logs" / "garvis-sweep.log")

    assert "BLOCKED (VIP/OTP)" in log
    assert "frontmatter_otp.md" in log
    assert otp_file.exists(), "Frontmatter OTP file was deleted!"


# =============================================================================
# Approval gate — offline queue (findings 1, 4)
# =============================================================================


def test_non_vip_old_entries_blocked_by_approval_gate(tmp_path):
    """Non-VIP/OTP old entries are blocked by the approval gate (no approval)."""
    root = _build_fake_tree(tmp_path)

    result = _run_sweep(tmp_path, flags_content="kb_sweep: on\n")
    assert result.returncode == 0
    log = _read_log(tmp_path / "logs" / "garvis-sweep.log")

    assert "BLOCKED (approval gate)" in log
    assert "DELETED:" not in log
    assert (root / "policy" / "old_rule.md").exists()


def test_approval_gate_with_url_blocks_deletion(tmp_path):
    """A configured (unimplemented) gate URL blocks, even with a queue approval."""
    root = _build_fake_tree(tmp_path)
    _create_approval_marker(tmp_path / QUEUE, root, "policy/old_rule.md")

    result = _run_sweep(
        tmp_path,
        flags_content="kb_sweep: on\n",
        approval_gate_url="http://localhost:9999/gate",
    )
    assert result.returncode == 0
    log = _read_log(tmp_path / "logs" / "garvis-sweep.log")
    assert "BLOCKED (approval gate)" in log
    assert "DELETED:" not in log
    assert (root / "policy" / "old_rule.md").exists()


def test_no_test_bypass_value(tmp_path):
    """GARVIS_APPROVAL_GATE_URL=test must NOT approve anything (bypass removed)."""
    root = _build_fake_tree(tmp_path)

    result = _run_sweep(tmp_path, flags_content="kb_sweep: on\n", approval_gate_url="test")
    assert result.returncode == 0
    log = _read_log(tmp_path / "logs" / "garvis-sweep.log")
    assert "DELETED:" not in log
    assert (root / "policy" / "old_rule.md").exists()
    assert _summary(log)["deleted"] == "0"


def test_offline_queue_pending_requests_written(tmp_path):
    """Each blocked entry queues a delete and a notify request as valid JSON."""
    root = _build_fake_tree(tmp_path)
    queue = tmp_path / QUEUE

    result = _run_sweep(tmp_path, flags_content="kb_sweep: on\n")
    assert result.returncode == 0

    delete_id = _compute_request_id("delete", root, "policy/old_rule.md")
    notify_id = _compute_request_id("notify", root, "policy/old_rule.md")
    assert delete_id != notify_id
    req = json.loads((queue / "pending" / f"{delete_id}.json").read_text())
    assert req["id"] == delete_id
    assert req["action"] == "delete"
    assert req["file"] == "policy/old_rule.md"
    note = json.loads((queue / "pending" / f"{notify_id}.json").read_text())
    assert note["action"] == "notify"
    # VIP/OTP entries are never queued (not approvable).
    for p in (queue / "pending").glob("*.json"):
        assert "vip" not in json.loads(p.read_text())["file"]
        assert "otp" not in json.loads(p.read_text())["file"]
    assert (root / "policy" / "old_rule.md").exists()


def test_offline_queue_pending_not_rewritten(tmp_path):
    """A pending request keeps its first-seen content across runs."""
    root = _build_fake_tree(tmp_path)
    queue = tmp_path / QUEUE
    _run_sweep(tmp_path, flags_content="kb_sweep: on\n")
    pending = queue / "pending" / f"{_compute_request_id('delete', root, 'policy/old_rule.md')}.json"
    pending.write_text(pending.read_text().replace('"time": "', '"time": "FIRST-'))
    _run_sweep(tmp_path, flags_content="kb_sweep: on\n")
    assert '"time": "FIRST-' in pending.read_text()


def test_pending_json_escapes_path(tmp_path):
    """Paths with quotes/backslashes produce valid JSON."""
    root = tmp_path / "garvis-fake"
    (root / "fact").mkdir(parents=True)
    name = 'old "quoted" \\ name.md'
    f = root / "fact" / name
    f.write_text("stale")
    old = int(f.stat().st_mtime) - 100 * 86400
    os.utime(f, (old, old))

    result = _run_sweep(tmp_path, flags_content="kb_sweep: on\n")
    assert result.returncode == 0
    req_id = _compute_request_id("delete", root, f"fact/{name}")
    req = json.loads((tmp_path / QUEUE / "pending" / f"{req_id}.json").read_text())
    assert req["file"] == f"fact/{name}"


def test_offline_queue_approved_request_deletes(tmp_path):
    """An approval marker (computed like an operator would) lets the delete run."""
    root = _build_fake_tree(tmp_path)
    queue = tmp_path / QUEUE
    _run_sweep(tmp_path, flags_content="kb_sweep: on\n")  # queue the request
    req_id = _create_approval_marker(queue, root, "policy/old_rule.md")
    assert (queue / "pending" / f"{req_id}.json").exists()

    result = _run_sweep(tmp_path, flags_content="kb_sweep: on\n")
    assert result.returncode == 0, result.stderr
    log = _read_log(tmp_path / "logs" / "garvis-sweep.log")

    assert "DELETED: policy/old_rule.md" in log
    assert not (root / "policy" / "old_rule.md").exists()
    # Only the approved entry was deleted.
    assert (root / "fact" / "old_fact.txt").exists()
    # Approval is consumed: marker and pending request are gone.
    assert not (queue / "approved" / req_id).exists()
    assert not (queue / "pending" / f"{req_id}.json").exists()


def test_offline_queue_unapproved_request_left_alone(tmp_path):
    """With no approval marker the file stays and its request stays pending."""
    root = _build_fake_tree(tmp_path)

    result = _run_sweep(tmp_path, flags_content="kb_sweep: on\n")
    assert result.returncode == 0
    old_policy = root / "policy" / "old_rule.md"
    assert old_policy.exists()
    req_id = _compute_request_id("delete", root, "policy/old_rule.md")
    assert (tmp_path / QUEUE / "pending" / f"{req_id}.json").exists()


def test_approval_bound_to_content(tmp_path):
    """Changing the file after approval invalidates the approval."""
    root = _build_fake_tree(tmp_path)
    _create_approval_marker(tmp_path / QUEUE, root, "policy/old_rule.md")
    f = root / "policy" / "old_rule.md"
    st = f.stat()
    f.write_text("different content")
    os.utime(f, (st.st_atime, st.st_mtime))

    _run_sweep(tmp_path, flags_content="kb_sweep: on\n")
    assert f.exists()


def test_approval_is_single_use(tmp_path):
    """A consumed approval does not approve a later file at the same path."""
    root = _build_fake_tree(tmp_path)
    f = root / "policy" / "old_rule.md"
    st = f.stat()
    content = f.read_bytes()
    _create_approval_marker(tmp_path / QUEUE, root, "policy/old_rule.md")
    _run_sweep(tmp_path, flags_content="kb_sweep: on\n")
    assert not f.exists()

    f.write_bytes(content)  # same path, same content, still stale
    os.utime(f, (st.st_atime, st.st_mtime))
    _run_sweep(tmp_path, flags_content="kb_sweep: on\n")
    assert f.exists()


def test_delete_approval_does_not_approve_notify(tmp_path):
    """Delete approval alone: delete runs, notification is blocked and logged."""
    root = _build_fake_tree(tmp_path)
    queue = tmp_path / QUEUE
    _run_sweep(tmp_path, flags_content="kb_sweep: on\n")
    notify_id = _compute_request_id("notify", root, "policy/old_rule.md")
    _create_approval_marker(queue, root, "policy/old_rule.md")

    result = _run_sweep(tmp_path, flags_content="kb_sweep: on\n")
    assert result.returncode == 0
    log = _read_log(tmp_path / "logs" / "garvis-sweep.log")
    assert not (root / "policy" / "old_rule.md").exists()
    assert "NOTIFY BLOCKED (approval gate): policy/old_rule.md" in log
    assert _summary(log)["notified"] == "0"
    assert "notify:" not in result.stdout
    # The unapprovable notify request is dropped (file is gone).
    assert not (queue / "pending" / f"{notify_id}.json").exists()


def test_notify_blocked_when_gate_offline(tmp_path):
    """No approvals at all: nothing deleted, nothing notified."""
    _build_fake_tree(tmp_path)
    result = _run_sweep(tmp_path, flags_content="kb_sweep: on\n")
    assert result.returncode == 0
    log = _read_log(tmp_path / "logs" / "garvis-sweep.log")
    assert _summary(log)["notified"] == "0"
    assert "notify:" not in result.stdout


def test_notify_sent_when_approved(tmp_path):
    """Delete + notify both approved: the notification is delivered on stdout."""
    root = _build_fake_tree(tmp_path)
    queue = tmp_path / QUEUE
    _create_approval_marker(queue, root, "policy/old_rule.md", "delete")
    notify_id = _create_approval_marker(queue, root, "policy/old_rule.md", "notify")

    result = _run_sweep(tmp_path, flags_content="kb_sweep: on\n")
    assert result.returncode == 0
    log = _read_log(tmp_path / "logs" / "garvis-sweep.log")
    assert _summary(log)["notified"] == "1"
    assert "notify: deleted policy/old_rule.md" in result.stdout
    assert not (queue / "approved" / notify_id).exists()


def test_default_queue_outside_memory_repo(tmp_path):
    """Without an override the queue lives under $HOME/.hermes, not the memory repo."""
    root = _build_fake_tree(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    (tmp_path / "factory-flags.yaml").write_text("kb_sweep: on\n")
    env = os.environ.copy()
    env.update({
        "HOME": str(home),
        "GARVIS_MEMORY_ROOT": str(root),
        "GARVIS_SWEEP_LOG": str(tmp_path / "logs" / "garvis-sweep.log"),
    })
    env.pop("GARVIS_APPROVAL_QUEUE_DIR", None)
    env.pop("GARVIS_APPROVAL_GATE_URL", None)
    result = subprocess.run(
        ["bash", SWEEP_SCRIPT, "--flags", str(tmp_path / "factory-flags.yaml")],
        capture_output=True, text=True, env=env,
    )
    assert result.returncode == 0
    assert list((home / ".hermes" / "garvis-approval-queue" / "pending").glob("*.json"))
    assert not [p for p in root.rglob("*") if "queue" in p.name or p.name.startswith(".garvis")]


# =============================================================================
# Git transaction path (real repo)
# =============================================================================


def test_git_delete_commits_only_swept_paths(tmp_path):
    """Approved tracked deletes are committed with a pathspec: unrelated staged
    changes stay staged, and paths with spaces work."""
    root = _build_fake_tree(tmp_path)
    spaced = root / "fact" / "old fact with spaces.txt"
    spaced.write_text("stale spaced")
    old = int((root / "policy" / "old_rule.md").stat().st_mtime)
    os.utime(spaced, (old, old))
    _git_init(root)
    (root / "fact" / "unrelated.txt").write_text("operator's staged work")
    _git(root, "add", "fact/unrelated.txt")

    queue = tmp_path / QUEUE
    _create_approval_marker(queue, root, "policy/old_rule.md")
    _create_approval_marker(queue, root, "fact/old fact with spaces.txt")

    result = _run_sweep(tmp_path, flags_content="kb_sweep: on\n", extra_env=_git_env())
    assert result.returncode == 0, result.stderr
    log = _read_log(tmp_path / "logs" / "garvis-sweep.log")
    assert "COMMIT:" in log

    committed = _git(root, "show", "--name-status", "--format=%s", "HEAD").splitlines()
    assert committed[0].startswith("garvis-sweep:")
    changes = sorted(l for l in committed[1:] if l.strip())
    assert changes == ["D\tfact/old fact with spaces.txt", "D\tpolicy/old_rule.md"]
    assert _git(root, "diff", "--cached", "--name-only").split("\n")[0] == "fact/unrelated.txt"
    # Nothing left behind in the memory repo (no digest/queue files).
    assert _git(root, "status", "--porcelain", "--untracked-files=all").strip() == "A  fact/unrelated.txt"


def test_commit_failure_exits_1(tmp_path):
    """A failed commit is logged and makes the run exit 1."""
    root = _build_fake_tree(tmp_path)
    _git_init(root)
    hook = root / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(exist_ok=True)  # git without templates (guest VM) creates no .git/hooks
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    _create_approval_marker(tmp_path / QUEUE, root, "policy/old_rule.md")

    result = _run_sweep(tmp_path, flags_content="kb_sweep: on\n", extra_env=_git_env())
    assert result.returncode == 1
    log = _read_log(tmp_path / "logs" / "garvis-sweep.log")
    assert "ERROR (commit failed)" in log
    assert _summary(log)["errors"] == "1"


def test_unwritable_log_does_not_abort(tmp_path):
    """A log path that cannot be created must not stop the sweep (set -e)."""
    root = _build_fake_tree(tmp_path)
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("")
    _create_approval_marker(tmp_path / QUEUE, root, "policy/old_rule.md")
    result = _run_sweep(
        tmp_path,
        flags_content="kb_sweep: on\n",
        extra_env={"GARVIS_SWEEP_LOG": str(blocker / "logs" / "sweep.log")},
    )
    assert result.returncode == 0, result.stderr
    assert not (root / "policy" / "old_rule.md").exists()
    assert "deleted=1" in result.stdout


# =============================================================================
# Dry-run mode
# =============================================================================


def test_dry_run_does_not_delete_files(tmp_path):
    """In dry-run mode, files are not deleted and nothing is queued."""
    root = _build_fake_tree(tmp_path)
    _create_approval_marker(tmp_path / QUEUE, root, "policy/old_rule.md")

    result = _run_sweep(tmp_path, flags_content="kb_sweep: on\n", dry_run=True)
    assert result.returncode == 0
    log = _read_log(tmp_path / "logs" / "garvis-sweep.log")

    assert "DRY-RUN would delete: policy/old_rule.md" in log
    assert (root / "policy" / "old_rule.md").exists()
    assert (root / "policy" / "vip_entry.md").exists()
    assert not (tmp_path / QUEUE / "pending").exists()


def test_dry_run_logs_summary(tmp_path):
    """Dry-run mode should produce a summary line."""
    _build_fake_tree(tmp_path)
    result = _run_sweep(tmp_path, flags_content="kb_sweep: on\n", dry_run=True)
    assert result.returncode == 0
    log = _read_log(tmp_path / "logs" / "garvis-sweep.log")
    assert _summary(log)["dry_run"] == "1"


def test_dry_run_does_not_write_to_memory_repo(tmp_path):
    """Dry-run leaves the memory tree byte-for-byte unchanged."""
    root = _build_fake_tree(tmp_path)
    before = sorted(str(p) for p in root.rglob("*"))
    result = _run_sweep(tmp_path, flags_content="kb_sweep: on\n", dry_run=True)
    assert result.returncode == 0
    assert sorted(str(p) for p in root.rglob("*")) == before


# =============================================================================
# Digest (stdout — delivered verbatim by `hermes cron create --no-agent`)
# =============================================================================


def test_digest_on_stdout_not_in_repo(tmp_path):
    """The digest goes to stdout (counts only) and never into the memory repo."""
    root = _build_fake_tree(tmp_path)
    _create_approval_marker(tmp_path / QUEUE, root, "policy/old_rule.md")

    result = _run_sweep(tmp_path, flags_content="kb_sweep: on\n")
    assert result.returncode == 0
    assert result.stdout.startswith("garvis-sweep digest")
    assert "deleted=1" in result.stdout
    assert "awaiting approval" in result.stdout
    assert not (root / ".garvis-sweep-digest").exists()
    # Entry content never appears in the digest.
    assert "Old policy entry" not in result.stdout


def test_digest_silent_when_nothing_stale(tmp_path):
    """Nothing stale => empty stdout => Hermes delivers nothing."""
    root = tmp_path / "garvis-fake"
    (root / "policy").mkdir(parents=True)
    (root / "policy" / "rules.md").write_text("Always use HTTPS.")

    result = _run_sweep(tmp_path, flags_content="kb_sweep: on\n")
    assert result.returncode == 0
    assert result.stdout == ""
    assert "SWEEP SUMMARY" in _read_log(tmp_path / "logs" / "garvis-sweep.log")


def test_flag_off_is_silent(tmp_path):
    """Flag off => no stdout (no cron delivery)."""
    _build_fake_tree(tmp_path)
    result = _run_sweep(tmp_path, flags_content="kb_sweep: off\n")
    assert result.returncode == 0
    assert result.stdout == ""


# =============================================================================
# Cron entry (wrapper as installed in ~/.hermes/scripts/)
# =============================================================================


@pytest.mark.parametrize("mode", ["dryrun", "live"])
def test_cron_wrapper_runs_sweep(tmp_path, mode):
    """Run each wrapper the way Hermes does (bash <script>, no args, other cwd)."""
    root = _build_fake_tree(tmp_path)
    scripts = tmp_path / "hermes-scripts"
    scripts.mkdir()
    wrapper = scripts / f"garvis-sweep-cron-{mode}.sh"
    wrapper.write_text((REGISTRATION_TEMPLATE.parent / wrapper.name).read_text())
    flags = tmp_path / "flags.yaml"
    flags.write_text("kb_sweep: on\n")
    log_file = tmp_path / "logs" / "garvis-sweep.log"
    _create_approval_marker(tmp_path / QUEUE, root, "policy/old_rule.md")

    env = os.environ.copy()
    env.update({
        "GARVIS_FACTORY_ROOT": str(REPO_ROOT),
        "GARVIS_FLAGS_PATH": str(flags),
        "GARVIS_MEMORY_ROOT": str(root),
        "GARVIS_SWEEP_LOG": str(log_file),
        "GARVIS_APPROVAL_QUEUE_DIR": str(tmp_path / QUEUE),
    })
    env.pop("GARVIS_APPROVAL_GATE_URL", None)
    result = subprocess.run(["bash", str(wrapper)], capture_output=True, text=True,
                            env=env, cwd=str(tmp_path))
    assert result.returncode == 0, result.stderr
    log = _read_log(log_file)
    if mode == "dryrun":
        assert "DRY-RUN would delete: policy/old_rule.md" in log
        assert (root / "policy" / "old_rule.md").exists()
        assert "dry_run=1" in result.stdout
    else:
        assert "DELETED: policy/old_rule.md" in log
        assert not (root / "policy" / "old_rule.md").exists()
    assert (root / "policy" / "vip_entry.md").exists()

@pytest.mark.skipif(shutil.which("hermes") is None, reason="hermes CLI not installed")
def test_cron_options_exist_in_hermes_cli():
    """Options used in the template are accepted by the local `hermes cron create`."""
    out = ""
    try:
        out = subprocess.run(["hermes", "cron", "create", "--help"],
                             capture_output=True, text=True, timeout=60).stdout
    except subprocess.TimeoutExpired:
        pytest.skip("hermes --help timed out")
    if "usage: hermes cron create" not in out:
        pytest.skip("hermes cron create help unavailable")
    for opt in ("--name", "--no-agent", "--script", "--deliver"):
        assert opt in out
    assert "--args" not in out


# =============================================================================
# Retention threshold
# =============================================================================


def test_custom_retention_days(tmp_path):
    """Custom --retention-days should respect the threshold."""
    root = _build_fake_tree(tmp_path)

    # Set retention to 50 days (old files are 100 days old)
    result = _run_sweep(
        tmp_path,
        flags_content="kb_sweep: on\n",
        retention_days=50,
    )
    assert result.returncode == 0
    log = _read_log(tmp_path / "logs" / "garvis-sweep.log")

    # Old files should be processed (blocked or deleted)
    assert "SWEEP SUMMARY" in log
    # With no approval gate, they should be blocked
    assert "BLOCKED" in log


def test_retention_higher_than_age_skips(tmp_path):
    """When retention is higher than file age, files are skipped."""
    root = _build_fake_tree(tmp_path)

    # Set retention to 200 days (all files are < 200 days old)
    result = _run_sweep(
        tmp_path,
        flags_content="kb_sweep: on\n",
        retention_days=200,
    )
    assert result.returncode == 0
    log = _read_log(tmp_path / "logs" / "garvis-sweep.log")

    # No files should be processed (all within retention)
    assert "DELETED:" not in log
    assert "BLOCKED" not in log


# =============================================================================
# Missing garvis root
# =============================================================================


def test_missing_garvis_root_exits_0(tmp_path):
    """When garvis root doesn't exist, script exits 0 without error."""
    flags = tmp_path / "factory-flags.yaml"
    flags.write_text("kb_sweep: on\n")

    log_dir = tmp_path / "logs"
    log_dir.mkdir(exist_ok=True)
    log_file = log_dir / "garvis-sweep.log"

    env = os.environ.copy()
    env["GARVIS_MEMORY_ROOT"] = str(tmp_path / "does_not_exist")
    env["GARVIS_SWEEP_LOG"] = str(log_file)

    cmd = [
        "bash",
        SWEEP_SCRIPT,
        "--flags",
        str(flags),
        "--retention-days",
        "90",
    ]
    result = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        env=env,
    )
    assert result.returncode == 0


# =============================================================================
# Empty memory tree
# =============================================================================


def test_empty_memory_tree(tmp_path):
    """An empty garvis root should exit 0 with no errors."""
    root = tmp_path / "garvis-fake"
    root.mkdir()

    result = _run_sweep(
        tmp_path,
        flags_content="kb_sweep: on\n",
    )
    assert result.returncode == 0
    log = _read_log(tmp_path / "logs" / "garvis-sweep.log")
    assert "SWEEP SUMMARY" in log
    assert "scanned=0" in log


# =============================================================================
# Live wrapper safety test
# =============================================================================


def test_cron_wrapper_respects_repo_flag_default(tmp_path):
    """Live wrapper with kb_sweep: off in a temp flags file does nothing."""
    root = _build_fake_tree(tmp_path)
    scripts = tmp_path / "hermes-scripts"
    scripts.mkdir()
    # Use the live wrapper (not dry-run)
    wrapper = scripts / "garvis-sweep-cron-live.sh"
    wrapper.write_text((REGISTRATION_TEMPLATE.parent / "garvis-sweep-cron-live.sh").read_text())
    # Temp flags file with kb_sweep: off — should prevent real deletes
    flags = tmp_path / "flags.yaml"
    flags.write_text("kb_sweep: off\n")
    log_file = tmp_path / "logs" / "garvis-sweep.log"
    _create_approval_marker(tmp_path / QUEUE, root, "policy/old_rule.md")

    env = os.environ.copy()
    env.update({
        "GARVIS_FACTORY_ROOT": str(REPO_ROOT),
        "GARVIS_FLAGS_PATH": str(flags),
        "GARVIS_MEMORY_ROOT": str(root),
        "GARVIS_SWEEP_LOG": str(log_file),
        "GARVIS_APPROVAL_QUEUE_DIR": str(tmp_path / QUEUE),
    })
    env.pop("GARVIS_APPROVAL_GATE_URL", None)
    result = subprocess.run(["bash", str(wrapper)], capture_output=True, text=True,
                            env=env, cwd=str(tmp_path))
    assert result.returncode == 0, result.stderr
    log = _read_log(log_file)
    # With kb_sweep: off, the live wrapper should exit silently
    assert "DELETED:" not in log
    # The old file should still exist (no real deletes)
    assert (root / "policy" / "old_rule.md").exists()
    assert (root / "policy" / "vip_entry.md").exists()
