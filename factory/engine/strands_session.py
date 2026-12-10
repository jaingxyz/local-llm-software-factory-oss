"""Strands session runner — one worktree + one prompt file.

Extracted from ~/.strands-pilot/bench_card.py. Runs a SINGLE session against
a local Qwen model (OpenAI-compatible).

When feature flag ``model_registry`` is off (default), calls go directly to
``http://127.0.0.1:8000/v1``.  When the flag is on, the endpoint and model
are resolved from config/model-endpoints.yaml.  Non-loopback URLs are always
refused, and class P (FACTORY_DATA_CLASS=P) requires a local endpoint.

KB read hook (S6/M5): when the worker_kb flag is 'on', preferences are
loaded from the git-backed Markdown knowledge base and appended to the
system prompt.  Cloud engines (agy, cloud) are refused KB access entirely.

Usage:
    python strands_session.py WORKDIR PROMPT_FILE [--dry-run]

Environment:
    SESSION_SECS        — session time cap in seconds (default 2700).
    MAX_TOOL_CALLS       — max tool calls per session (default 160).
    STRANDS_TEMPERATURE  — sampling temperature (default 0.2, cap <= 0.2).
    STRANDS_BASE_URL     — model URL override (must pass the loopback guard).
    STRANDS_MODEL        — model ID override (default: FACTORY_MODEL_ID, registry model, else GET /v1/models).
    FACTORY_MODEL_ID     — factory-119: served model id, shared with the Hermes builder profile.
    FACTORY_DATA_CLASS   — card data class; P forces a local endpoint.
    STRANDS_MAX_TOKENS   — per-turn completion budget (default 16384).
    KB_MEMORY_ROOT       — path to the KB repository (default: external KB dir, factory/external_names.py).

Flags in config/factory-flags.yaml unchanged; cost caps $0; circuit breaker off.
Feature flag: worker_kb (off by default). Rollback: flag off.
Feature flag: model_registry (off by default). Rollback: flag off.
"""
from __future__ import annotations

import os
import sys

# factory-118: run as a script WITHOUT -P, Python puts this file's directory
# (factory/engine/) at sys.path[0], where sibling modules can shadow the stdlib
# (factory/engine/select.py used to shadow `select`, which `subprocess` imports;
# on a stock CPython `select` lives in lib-dynload, so it was shadowed on a fresh
# install but not on hosts whose Python builds `select` in). Drop that entry
# before importing anything else. `os` and `sys` are preloaded at interpreter
# startup, so importing them first cannot be shadowed.
if (
    __name__ == "__main__"
    and sys.path
    and sys.path[0]
    and os.path.realpath(sys.path[0]) == os.path.dirname(os.path.realpath(__file__))
):
    del sys.path[0]

import argparse  # noqa: E402
import hashlib  # noqa: E402
import json  # noqa: E402
import re  # noqa: E402
import subprocess  # noqa: E402
import time  # noqa: E402
from typing import Any, Callable  # noqa: E402

# Run as a script (engines.strands.cmd), the repo root is not on sys.path.
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _REPO_ROOT not in sys.path:
    sys.path.append(_REPO_ROOT)

from factory.model.registry import (  # noqa: E402
    DIRECT_ENDPOINT,
    DIRECT_LOOPBACK_URL,
    Endpoint,
    NonLocalEndpointError,
    is_loopback_url,
    resolve_for_engine,
)


# ---------------------------------------------------------------------------
# Tool-guard regex (same as bench_card.py line 45).
# Refuses push/force/gh/kanban/verify/network/outside paths.
# ---------------------------------------------------------------------------
_BLOCK = re.compile(
    r"git\s+push|"
    r"reset\s+--hard|"
    r"rebase|--force|"
    r"\bgh\b|"
    r"hermes\s+kanban|"
    r"verify(-backend)?\.sh|"
    r"rm\s+-rf\s+[/~]|"
    r"sudo|"
    r"curl\s|"
    r"wget\s|"
    r"launchctl|"
    r"sample-app-app-lanes|"
    r"code/sample-app-app(?![-\w])"
)

_SESSION_SECS = int(os.environ.get("SESSION_SECS", "2700"))
_MAX_TOOL_CALLS = int(os.environ.get("MAX_TOOL_CALLS", "160"))
_MAX_TOKENS = int(os.environ.get("STRANDS_MAX_TOKENS", "16384"))
_MAX_RECOVERIES = 3
_STATE: dict = {"calls": 0, "deadline": float("inf")}
# factory-43h2: largest single model call's input tokens this session (PromptPeakHook); None = unknown.
_PEAK: dict = {"prompt_tokens": None}
_WORKDIR: str = ""

# ---------------------------------------------------------------------------
# Strands conversation token cap (factory-43d).
# ---------------------------------------------------------------------------
# Default ~64k tokens; above it, old tool outputs are trimmed before each model call
# (TokenCapHook), keeping the system prompt, the task and the newest messages.
# <= 0 disables trimming; a non-integer value falls back to the default.
try:
    _raw_strands_token_cap = os.environ.get("STRANDS_TOKEN_CAP", "65536")
    _STRANDS_TOKEN_CAP = int(_raw_strands_token_cap)
except ValueError:
    # Non-integer env value: fall back to default.
    _STRANDS_TOKEN_CAP = 65536

SYSTEM_PROMPT = (
    "You are a senior Python software engineer working autonomously on a "
    "Python codebase using file and shell tools. Work only through tools "
    "(read_file, write_file, edit_file, run_shell); do not reply in prose without using tools. "
    "Inspect, modify, and test the code to complete the task thoroughly. "
    "For edits larger than a few lines, call edit_file with start_line/end_line "
    "(line numbers from read_file) instead of copying long text into `old`."
)

NUDGE_PROMPT = (
    "You must use the tools read_file/edit_file/write_file/run_shell to make the changes; "
    "do not reply in prose."
)

RECOVER_PROMPT = (
    "Your last reply ended without a usable tool call (it was cut off or the call was malformed). "
    "Continue the task now by calling a tool. For large changes use edit_file with "
    "start_line/end_line, or several small edits, rather than rewriting a whole file."
)


# ---------------------------------------------------------------------------
# Worktree state inspection helpers.
# ---------------------------------------------------------------------------
def _git_output(workdir: str, args: list[str]) -> tuple[int, str]:
    """Run git command in workdir and return (returncode, stdout)."""
    try:
        p = subprocess.run(
            ["git"] + args,
            cwd=workdir,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=10,
        )
        return p.returncode, p.stdout.strip()
    except Exception:
        return 1, ""


def _dir_snapshot(workdir: str) -> dict[str, float]:
    """Snapshot non-git files and their modification times in workdir."""
    files: dict[str, float] = {}
    try:
        for root, dirs, fnames in os.walk(workdir):
            for skip in (".git", ".factory", "factory_test_state"):
                if skip in dirs:
                    dirs.remove(skip)
            for fn in fnames:
                fp = os.path.join(root, fn)
                try:
                    files[fp] = os.path.getmtime(fp)
                except OSError:
                    pass
    except Exception:
        pass
    return files


def _capture_worktree_state(workdir: str) -> tuple[str, str, str, dict[str, float]]:
    """Capture (HEAD, porcelain_status, diff_hash, dir_snapshot) for change detection."""
    rc_h, head = _git_output(workdir, ["rev-parse", "HEAD"])
    rc_s, raw_status = _git_output(workdir, ["status", "--porcelain"])
    status_lines = [
        line for line in raw_status.splitlines()
        if line.strip() and "factory_test_state" not in line and ".factory" not in line
    ]
    status = "\n".join(status_lines).strip()
    diff_hash = ""
    if rc_h == 0:
        rc_d, diff_out = _git_output(workdir, ["diff", "HEAD"])
        if rc_d == 0:
            diff_hash = hashlib.sha256(diff_out.encode("utf-8")).hexdigest()
    snap = _dir_snapshot(workdir) if rc_h != 0 else {}
    return (head if rc_h == 0 else "", status if rc_s == 0 else "", diff_hash, snap)


def _worktree_has_changed(
    workdir: str,
    start_head: str,
    start_status: str,
    start_diff_hash: str,
    start_snap: dict[str, float],
) -> bool:
    """Return True if git HEAD, git status, diff hash, or fallback directory files changed."""
    curr_head, curr_status, curr_diff_hash, curr_snap = _capture_worktree_state(workdir)
    if start_head:
        if curr_head != start_head:
            return True
        if curr_status != start_status:
            return True
        if curr_diff_hash != start_diff_hash:
            return True
        return False
    # Non-git fallback
    return curr_snap != start_snap


# ---------------------------------------------------------------------------
# Guard helpers (copied from bench_card.py).
# ---------------------------------------------------------------------------
def guard() -> str | None:
    """Return a refusal string when session caps are exceeded."""
    _STATE["calls"] += 1
    if time.time() > _STATE["deadline"] or _STATE["calls"] > _MAX_TOOL_CALLS:
        return (
            "SESSION LIMIT REACHED (time or tool-call cap). "
            "Stop now: write the handoff note and finish."
        )
    return None


def _record_scope_denial(tool: str, reason: str, target: str) -> None:
    """factory-64: append one refusal to $FACTORY_SCOPE_DENIALS (jsonl) for the card report."""
    dest = os.environ.get("FACTORY_SCOPE_DENIALS")
    if not dest:
        return
    try:
        with open(dest, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"tool": tool, "reason": reason, "target": str(target)[:500],
                                 "ts": time.time()}) + "\n")
    except OSError:
        pass


def inside(path: str, workdir: str | None = None) -> str:
    """Resolve *path* relative to *workdir*; refuse if outside."""
    wd = os.path.realpath(workdir if workdir is not None else _WORKDIR)
    try:
        resolved = os.path.realpath(os.path.join(wd, os.path.expanduser(path)))
    except Exception as e:
        return f"ERROR: could not resolve path {path}: {e}"
    if not (resolved == wd or resolved.startswith(wd + "/")):
        _record_scope_denial("path", "outside-worktree", resolved)
        return f"ERROR: path {path} is outside the work directory"
    return resolved


# ---------------------------------------------------------------------------
# Tool functions (read_file, write_file, edit_file, run_shell).
# ---------------------------------------------------------------------------
def read_file(path: str, offset: int = 0, limit: int = 400) -> str:
    """Read a text file (relative to the work directory).
    Returns numbered lines [offset, offset+limit).
    """
    if (g := guard()):
        return g
    try:
        p = inside(path)
        if p.startswith("ERROR"):
            return p
        with open(p, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except Exception as e:
        return f"ERROR: {e}"
    return "\n".join(f"{i+1:5}|{l}" for i, l in enumerate(lines[offset:offset+limit], offset)) + (f"\n... ({len(lines)} lines total)" if len(lines) > offset + limit else "")


def write_file(path: str, content: str) -> str:
    """Create or overwrite a file inside the work directory with the given full content."""
    if (g := guard()):
        return g
    try:
        p = inside(path)
        if p.startswith("ERROR"):
            return p
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as fh:
            fh.write(content)
        return f"wrote {len(content)} bytes to {path}"
    except Exception as e:
        return f"ERROR: {e}"


_LINE_PREFIX = re.compile(r"^ *\d+\|", re.M)


def _replace_lines(text: str, start: int, end: int, new: str) -> tuple[str | None, str]:
    """Replace 1-based inclusive lines start..end of *text* with *new*."""
    lines = text.splitlines(keepends=True)
    end = end or start
    if start < 1 or end < start - 1 or end > len(lines):
        return None, f"ERROR: line range {start}-{end} is invalid (file has {len(lines)} lines)"
    replaced = lines[start - 1:end]
    if new and not new.endswith("\n") and (end < len(lines) or (replaced and replaced[-1].endswith("\n"))):
        new += "\n"
    return "".join(lines[:start - 1]) + new + "".join(lines[end:]), f"replaced lines {start}-{end}"


def _apply_edit(text: str, old: str, new: str, start_line: int = 0, end_line: int = 0) -> tuple[str | None, str]:
    """Return (new_text, message); new_text is None when the edit cannot be applied."""
    if start_line > 0:
        return _replace_lines(text, start_line, end_line, new)
    if not old:
        return None, "ERROR: give `old` text, or start_line/end_line to replace a line range"
    candidates = [old]
    # Models often paste read_file output verbatim, including the "   12|" gutter.
    if all(_LINE_PREFIX.match(l) for l in old.splitlines() if l.strip()):
        candidates.append(_LINE_PREFIX.sub("", old))
    for cand in candidates:
        n = text.count(cand)
        if n == 1:
            return text.replace(cand, new), "replaced text"
        if n > 1:
            return None, (f"ERROR: `old` found {n} times; it must match exactly once "
                          "(include more context, or use start_line/end_line)")
    # Whitespace-tolerant fallback: match whole lines ignoring trailing whitespace.
    want = [l.rstrip() for l in candidates[-1].strip("\n").splitlines()]
    have = [l.rstrip() for l in text.splitlines()]
    hits = [i for i in range(len(have) - len(want) + 1) if want and have[i:i + len(want)] == want]
    if len(hits) == 1:
        return _replace_lines(text, hits[0] + 1, hits[0] + len(want), new)
    return None, (f"ERROR: `old` found {len(hits)} times; re-read the file and use "
                  "start_line/end_line to replace a line range (or write_file for a whole file)")


def edit_file(path: str, old: str = "", new: str = "", start_line: int = 0, end_line: int = 0) -> str:
    """Edit a file inside the work directory.

    Either replace the single occurrence of `old` with `new`, or, when start_line > 0,
    replace lines start_line..end_line (as numbered by read_file) with `new`.
    Prefer the line-range form for large edits.

    Args:
        path: File path relative to the work directory.
        old: Exact text to replace (ignored when start_line > 0).
        new: Replacement text.
        start_line: First line to replace (1-based); 0 means use `old`.
        end_line: Last line to replace (inclusive); defaults to start_line.
    """
    if (g := guard()):
        return g
    try:
        p = inside(path)
        if p.startswith("ERROR"):
            return p
        with open(p, encoding="utf-8") as fh:
            t = fh.read()
        updated, msg = _apply_edit(t, old, new, start_line, end_line)
        if updated is None:
            return msg
        with open(p, "w", encoding="utf-8") as fh:
            fh.write(updated)
        return f"edited {path} ({msg})"
    except Exception as e:
        return f"ERROR: {e}"


def run_shell(command: str, timeout_s: int = 600) -> str:
    """Run a bash command in the work directory. No network, no git push, no deletes outside it."""
    if (g := guard()):
        return g
    if _BLOCK.search(command):
        _record_scope_denial("run_shell", "blocked-command", command)
        return (
            "REFUSED by harness policy (push/force/gh/kanban/verify.sh/"
            "network/outside paths are not allowed). Use the harness verify command instead."
        )
    from factory.runner import scope_cmd  # factory-109: git rm/mv, chmod only inside the worktree
    if _WORKDIR and (why := scope_cmd.check(command, _WORKDIR, os.path.expanduser("~"))):
        _record_scope_denial("run_shell", f"factory-109 {why}", command)
        return (f"REFUSED by harness policy: {why}. git rm/git mv/chmod +x|-x/git update-index "
                "--chmod are allowed only on paths inside the work directory "
                "(no setuid or world-writable modes).")
    try:
        import signal
        p = subprocess.Popen(
            ["/bin/bash", "-lc", command],
            cwd=_WORKDIR if _WORKDIR else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            start_new_session=True,
        )
        try:
            out, _ = p.communicate(timeout=min(timeout_s, 900))
        except subprocess.TimeoutExpired:
            os.killpg(p.pid, signal.SIGKILL)
            out, _ = p.communicate()
            return "ERROR: command timed out"
        return f"exit={p.returncode}\n" + (out[-6000:] if len(out) > 6000 else out)
    except Exception as e:
        return f"ERROR: {e}"


# ---------------------------------------------------------------------------
# KB read hook — load preferences from the git-backed KB.
# ---------------------------------------------------------------------------

def _load_kb_preferences(workdir: str) -> tuple[str, int]:
    """Load preferences from the KB and return them as a system prompt supplement.

    Only loads when the worker_kb flag is 'on'.  Cloud engines are refused
    KB access entirely (this function is only called by local workers).

    Returns:
        A tuple of (supplement_string, preference_count).  The supplement
        is empty when KB read is disabled or no preferences are found;
        the count is the number of preferences loaded (0 on failure).
    """
    try:
        from factory.flags import FLAGS_PATH
        from factory.kb.client import KBClient
        # Use the canonical flags path from the factory.flags module,
        # which resolves to the repo root's config/factory-flags.yaml.
        # This works correctly for worktrees where the worktree has its
        # own config/ directory.
        flags_path = FLAGS_PATH
        kb_root_env = os.environ.get("KB_MEMORY_ROOT")
        kb_root = kb_root_env if kb_root_env else None

        client = KBClient(
            kb_root=kb_root,
            engine="strands",
            flags_path=flags_path,
        )
        prefs = client.get_preferences()
        if prefs:
            lines = []
            for p in prefs:
                lines.append(f"- {p['filename']}: {p['content']}")
            return "\nYour personal preferences (from KB):\n" + "\n".join(lines), len(prefs)
        return "", 0
    except RuntimeError:
        # worker_kb flag is off — skip quietly (the expected default).
        pass
    except Exception as e:
        # Fail closed (no preferences), but say why so a broken KB is
        # distinguishable from an empty one.
        print(f"KB preferences not loaded: {type(e).__name__}: {e}",
              file=sys.stderr)
    return "", 0


# Tool aliases and export list
_read_file = read_file
_write_file = write_file
_edit_file = edit_file
_run_shell = run_shell
TOOLS = [read_file, write_file, edit_file, run_shell]


# ---------------------------------------------------------------------------
# Model helper — resolved from registry when model_registry=on, else :8000.
# ---------------------------------------------------------------------------

# factory-59: opt-in token-ledger proxy and per-call engine/card/round tags.
_PROMPT_FILE: str | None = None


def _token_proxy_url() -> str | None:
    """FACTORY_TOKEN_PROXY_URL (e.g. http://127.0.0.1:18000/v1) when set and
    loopback; else None.  Unset it to talk to :8000 directly."""
    raw = (os.environ.get("FACTORY_TOKEN_PROXY_URL") or "").strip().rstrip("/")
    return raw if raw and is_loopback_url(raw) else None


def _proxy_alive(url: str, timeout: float = 1.0) -> bool:
    """factory-82: True when something accepts TCP connections at the proxy's host:port.
    The proxy is a convenience for the token ledger; when it is down the round goes
    straight to :8000 instead of failing."""
    import socket
    import urllib.parse
    try:
        u = urllib.parse.urlsplit(url)
        port = u.port or (443 if u.scheme == "https" else 80)
        with socket.create_connection((u.hostname or "127.0.0.1", port), timeout=timeout):
            return True
    except (OSError, ValueError):
        return False


def _live_token_proxy_url() -> str | None:
    """The opted-in proxy URL if it is reachable now, else None (direct :8000)."""
    url = _token_proxy_url()
    if url and not _proxy_alive(url):
        print(f"TOKEN PROXY DOWN: {url} not reachable; using {DIRECT_LOOPBACK_URL} directly "
              "(this round's local tokens are not in the ledger)", file=sys.stderr, flush=True)
        return None
    return url


def _tag_headers() -> dict[str, str]:
    """X-Factory-Engine/Card/Round for every model call (ignored by :8000)."""
    try:
        from factory.metrics.tagging import infer_card_round, tag_headers
    except Exception:
        return {}
    card, rnd = infer_card_round(_PROMPT_FILE)
    return tag_headers("strands", card, rnd)


def _validate_model_url(url: str, registry: bool = False) -> None:
    """Refuse a model base_url this session must not call.

    Flag off (``registry=False``): only DIRECT_LOOPBACK_URL
    (http://127.0.0.1:8000/v1), exactly as before S1, plus the factory-59
    token-ledger proxy when FACTORY_TOKEN_PROXY_URL names a loopback URL.  Registry on: any
    loopback URL; non-loopback hosts are always refused.
    """
    norm = url.strip().rstrip("/")
    if registry:
        if not is_loopback_url(norm):
            raise ValueError(
                f"Model URL '{url}' is not a loopback endpoint. "
                "Strands session only calls local models."
            )
        return
    if norm == _token_proxy_url():
        return  # factory-59 token-ledger proxy (loopback, opt-in via env)
    if norm != DIRECT_LOOPBACK_URL.rstrip("/"):
        raise ValueError(
            f"Model URL '{url}' is not the allowed endpoint "
            f"({DIRECT_LOOPBACK_URL}). Strands session only allows "
            f"{DIRECT_LOOPBACK_URL} while model_registry is off."
        )


def _registry_endpoint() -> Endpoint | None:
    """Return the registry endpoint, or None when the DIRECT path applies.

    DIRECT (flag off, or kill switch refusing a non-local entry) returns
    None.  Registry errors propagate; a non-loopback endpoint, or a
    non-local one for class P (FACTORY_DATA_CLASS=P), raises ValueError.
    """
    try:
        ep = resolve_for_engine(
            data_class=os.environ.get("FACTORY_DATA_CLASS"), loopback_only=True,
        )
    except NonLocalEndpointError as e:
        raise ValueError(str(e)) from e
    return None if ep is DIRECT_ENDPOINT else ep


def _model_url(base_url: str | None = None) -> str:
    """Return the model URL.

    An explicit *base_url* or STRANDS_BASE_URL overrides the default.
    With ``model_registry`` off the default is http://127.0.0.1:8000/v1
    and only that URL is accepted (unchanged).  With the flag on the
    default is the registry endpoint and any loopback URL is accepted.
    """
    ep = _registry_endpoint()
    override = base_url or os.environ.get("STRANDS_BASE_URL")
    if ep is None:
        url = override or _live_token_proxy_url() or DIRECT_LOOPBACK_URL
        _validate_model_url(url)
    else:
        url = override or ep.base_url
        _validate_model_url(url, registry=True)
    return url


def _served_models(base_url: str) -> list:
    """GET <base_url>/models (loopback only; [] on any error). Stubbed in tests (conftest)."""
    from factory.model import served
    return served.fetch_models(base_url, timeout=5.0, user_agent="strands-session")


def _resolve_model_id(base_url: str) -> str:
    """Resolve model_id: STRANDS_MODEL, then FACTORY_MODEL_ID (factory-119: the one setting
    shared with the Hermes builder profile install), then the registry entry (model_registry
    on), then GET /v1/models on the loopback-checked base_url, then the configured default in factory.model.served.

    factory-119: a small model served on a test VM (docs/SETUP.md §3.1) works without a manual
    id. Flag off: the id the server lists is used. Flag on with the registry's default 35B
    entry: when the server answers and lists only a non-35B model, that model's id is used
    instead (sending the 35B id would 404); otherwise the registry model, as before."""
    env_model = os.environ.get("STRANDS_MODEL")
    if env_model:
        return env_model
    from factory.model import served
    override = served.env_override()
    if override is not None:
        return override.model_id
    ep = _registry_endpoint()
    _validate_model_url(base_url, registry=ep is not None)
    if ep is not None and base_url.rstrip("/") == ep.base_url.rstrip("/"):
        if not served.is_default_model(ep.model):
            return ep.model
        entry = served.pick_served(_served_models(base_url))
        if entry is None or served.is_default_model(entry.model_id):
            return ep.model
        print(f"MODEL: registry model {ep.model} is not served at {base_url}; using the served "
              f"model {entry.model_id}", file=sys.stderr, flush=True)
        return entry.model_id
    entry = served.pick_served(_served_models(base_url))
    if entry is None:
        print(f"MODEL: GET {base_url.rstrip('/')}/models gave no model id; using "
              f"{served.DEFAULT_MODEL} (set FACTORY_MODEL_ID to serve another model)",
              file=sys.stderr, flush=True)
        return served.DEFAULT_MODEL
    return entry.model_id


def _get_temperature() -> float:
    """Return sampling temperature <= 0.2 (env STRANDS_TEMPERATURE)."""
    raw = os.environ.get("STRANDS_TEMPERATURE")
    if raw is not None:
        try:
            return min(float(raw), 0.2)
        except ValueError:
            pass
    return 0.2


_OUT_CHARS = {i: chr(i) for i in range(32, 127)} | {9: "\t", 10: "\n"}


def _redact_output(text: str) -> str:
    """Redact credentials from text before logging."""
    env_markers = ("PASS" + "WORD", "SEC" + "RET", "TOK" + "EN", "API_" + "KEY")
    for k, v in os.environ.items():
        if any(p in k.upper() for p in env_markers) and v and len(v) >= 4:
            text = text.replace(v, "[REDACTED]")
    text = re.sub(r"(sk-[a-zA-Z0-9_-]{20,})", "[REDACTED_KEY]", text)
    return "".join(_OUT_CHARS.get(ord(c), "") for c in text)


_sanitize_secrets = _redact_output


def _extract_assistant_text(res: Any) -> str:
    """Extract assistant response text from agent result."""
    if res is None:
        return ""
    if hasattr(res, "message") and isinstance(res.message, dict):
        content = res.message.get("content", [])
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            texts = []
            for item in content:
                if isinstance(item, dict) and "text" in item:
                    texts.append(item["text"])
                elif isinstance(item, str):
                    texts.append(item)
            if texts:
                return "\n".join(texts)
    return str(res)


def _model_params(temperature: float) -> dict:
    """Request params for :8000. Thinking is disabled explicitly rather than left to the
    server's per-request heuristic, so the whole budget goes to the tool call."""
    return {
        "max_tokens": _MAX_TOKENS,
        "temperature": temperature,
        "extra_body": {"chat_template_kwargs": {"enable_thinking": False}},
    }


def _is_cut_off(exc: Exception) -> bool:
    """True for Strands' max-token stop (also raised by the server's repetition guard)."""
    return type(exc).__name__ == "MaxTokensReachedException"


# ---------------------------------------------------------------------------
# Token-cap conversation trimming (factory-43d).
# ---------------------------------------------------------------------------
# Newest messages that are never trimmed (~3 tool round-trips of working context).
_TRIM_KEEP_RECENT = 6
_TRIMMED_NOTE = "[factory token cap: old tool output trimmed ({n} chars)]"


def _estimate_tokens(text_chars: int) -> int:
    """Rough token estimate: ~4 chars per token."""
    return max(1, text_chars // 4)


def _block_chars(block: dict) -> int:
    """Approximate size in chars of one Strands content block."""
    if "text" in block:
        return len(str(block["text"]))
    if "toolUse" in block:
        return len(json.dumps(block["toolUse"].get("input", {}), default=str))
    if "toolResult" in block:
        return sum(_block_chars(c) for c in block["toolResult"].get("content") or [])
    if "json" in block:
        return len(json.dumps(block["json"], default=str))
    return 0


def _messages_chars(messages: list) -> int:
    return sum(_block_chars(b) for m in messages for b in (m.get("content") or []))


def trim_tool_outputs(
    messages: list,
    system_prompt: str = "",
    max_tokens: int | None = None,
    keep_recent: int = _TRIM_KEEP_RECENT,
) -> int:
    """Trim old tool outputs in a Strands message list, in place, to fit *max_tokens*.

    When the estimated size of system prompt + messages exceeds the cap, the content of
    toolResult blocks is replaced by a short note, oldest first, until it fits. Never
    touched: the system prompt, messages[0] (the task), and the newest *keep_recent*
    messages. Messages are never removed, so toolUse/toolResult pairs stay intact. If it
    still does not fit, Strands' own conversation manager handles a real overflow.

    *max_tokens* defaults to STRANDS_TOKEN_CAP; <= 0 disables trimming.
    Returns the number of tool results trimmed.
    """
    cap = _STRANDS_TOKEN_CAP if max_tokens is None else max_tokens
    if cap <= 0:
        return 0
    total = len(system_prompt) + _messages_chars(messages)
    if _estimate_tokens(total) <= cap:
        return 0
    trimmed = 0
    for msg in messages[1:max(1, len(messages) - keep_recent)]:
        for block in msg.get("content") or []:
            tr = block.get("toolResult")
            if not tr:
                continue
            size = _block_chars(block)
            note = _TRIMMED_NOTE.format(n=size)
            if size <= len(note):
                continue
            tr["content"] = [{"text": note}]
            total -= size - len(note)
            trimmed += 1
            if _estimate_tokens(total) <= cap:
                return trimmed
    return trimmed


class TokenCapHook:
    """Strands hook provider: trims old tool outputs before every model call."""

    def __init__(self, max_tokens: int | None = None, system_prompt: str = ""):
        self.max_tokens = _STRANDS_TOKEN_CAP if max_tokens is None else max_tokens
        self.system_prompt = system_prompt

    def register_hooks(self, registry: Any, **kwargs: Any) -> None:
        from strands.hooks import BeforeModelCallEvent
        registry.add_callback(BeforeModelCallEvent, self.on_before_model_call)

    def on_before_model_call(self, event: Any) -> None:
        n = trim_tool_outputs(event.agent.messages, self.system_prompt, self.max_tokens)
        if n:
            print(f"Token cap: trimmed {n} old tool output(s) (cap={self.max_tokens})", file=sys.stderr)


class PromptPeakHook:
    """Strands hook provider (factory-43h2): tracks the largest per-call input tokens.

    Reads ``message["metadata"]["usage"]["inputTokens"]`` of every successful model
    call (AfterModelCallEvent) into ``_PEAK["prompt_tokens"]``; emitted as
    ``prompt_tokens_peak`` on the ``Session complete:`` line.  Never raises.
    """

    def register_hooks(self, registry: Any, **kwargs: Any) -> None:
        from strands.hooks import AfterModelCallEvent
        registry.add_callback(AfterModelCallEvent, self.on_after_model_call)

    def on_after_model_call(self, event: Any) -> None:
        try:
            sr = getattr(event, "stop_response", None)
            n = ((sr.message or {}).get("metadata") or {}).get("usage", {}).get("inputTokens") if sr else None
            if isinstance(n, int) and not isinstance(n, bool) and (
                    _PEAK["prompt_tokens"] is None or n > _PEAK["prompt_tokens"]):
                _PEAK["prompt_tokens"] = n
        except Exception:
            pass


class OverlapPauseHook:
    """Strands hook provider (factory-84, docs/overlap-during-review.md): safe-point pause.

    Before every model call and every tool call, if ``<workdir>/.factory/overlap.pause`` exists
    (written by factory.kanban.overlap when this overlap round must yield to a reviewed card's
    fix round or merge gate) the session checkpoints its messages to
    ``.factory/overlap-checkpoint.json``, writes the ack ``.factory/overlap.paused`` and blocks
    until the pause file is removed. The current model call / tool step always finishes first.
    Never raises; an unreadable state just keeps running.
    """

    POLL_S = 2.0

    def __init__(self, workdir: str | None = None, sleep: Callable[[float], None] = time.sleep):
        self.workdir = workdir
        self.sleep = sleep

    def _dir(self) -> str:
        return os.path.join(self.workdir or _WORKDIR or ".", ".factory")

    def register_hooks(self, registry: Any, **kwargs: Any) -> None:
        from strands.hooks import BeforeModelCallEvent, BeforeToolCallEvent
        registry.add_callback(BeforeModelCallEvent, self.on_safe_point)
        registry.add_callback(BeforeToolCallEvent, self.on_safe_point)

    def on_safe_point(self, event: Any) -> None:
        d = self._dir()
        pause, ack = os.path.join(d, "overlap.pause"), os.path.join(d, "overlap.paused")
        try:
            if not os.path.exists(pause):
                return
            msgs = getattr(getattr(event, "agent", None), "messages", None)
            with open(os.path.join(d, "overlap-checkpoint.json"), "w", encoding="utf-8") as f:
                json.dump({"ts": time.time(), "messages": msgs or []}, f, default=str)
            with open(ack, "w", encoding="utf-8") as f:
                f.write(f"{time.time()}\n")
            print("Overlap: paused at a safe point (session checkpointed)", file=sys.stderr)
            t0 = time.time()
            while os.path.exists(pause):
                self.sleep(self.POLL_S)
            print(f"Overlap: resumed after {int(time.time() - t0)}s", file=sys.stderr)
        except Exception as e:  # never break the session
            print(f"Overlap: pause hook error {type(e).__name__}", file=sys.stderr)
        finally:
            try:
                os.remove(ack)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Conversation compaction (factory-60).
# ---------------------------------------------------------------------------
# SummarizingConversationManager with no summarization_agent summarizes with the
# parent agent's own model (the local :8000 OpenAIModel), so compaction stays $0.
# Host overlay with the same settings: ~/.hermes/python-overlays/factory_compaction_hooks.py;
# rollback: ~/.hermes/scripts/rollback-compaction-20261116-064541.sh.
COMPACTION_WINDOW_TOKENS = 65536
COMPACTION_THRESHOLD = 0.65          # proactive compression at ~42,598 tokens
COMPACTION_PIN_FIRST = 1             # the task spec
COMPACTION_PRESERVE_RECENT = 10
COMPACTION_SUMMARY_RATIO = 0.3
COMPACTION_WINDOW_MESSAGES = 40      # sliding-window fallback only

SUMMARIZE_PROMPT = (
    "You are compacting a software-factory coding session for a local model.\n"
    "Write a concise summary that MUST retain:\n"
    "- The original task / card spec and its constraints\n"
    "- The current goal and what has already been changed (files, commits, decisions)\n"
    "- The latest test failures (failing test names, tracebacks, assertion messages)\n"
    "- Open blockers and review findings still to address\n"
    "Omit verbose successful tool output, repeated file dumps and stale logs. "
    "Do not invent work that was not done."
)


def _build_conversation_manager(force: str | None = None) -> Any:
    """SummarizingConversationManager (local model, proactive at 0.65, task pinned);
    falls back to SlidingWindowConversationManager(should_truncate_results=True) with the
    same threshold and pin when the summarizing manager is unavailable (or force='sliding')."""
    proactive = {"compression_threshold": COMPACTION_THRESHOLD}
    if force != "sliding":
        try:
            from strands.agent.conversation_manager import SummarizingConversationManager
            return SummarizingConversationManager(
                summary_ratio=COMPACTION_SUMMARY_RATIO,
                preserve_recent_messages=COMPACTION_PRESERVE_RECENT,
                summarization_agent=None,  # => the agent's own local :8000 model
                summarization_system_prompt=SUMMARIZE_PROMPT,
                pin_first=COMPACTION_PIN_FIRST,
                proactive_compression=proactive,
            )
        except Exception as e:  # ImportError on older strands, TypeError on old signature
            print(f"Compaction: SummarizingConversationManager unavailable ({e!r}); "
                  "using sliding window", file=sys.stderr)
    from strands.agent.conversation_manager import SlidingWindowConversationManager
    return SlidingWindowConversationManager(
        window_size=COMPACTION_WINDOW_MESSAGES,
        should_truncate_results=True,
        pin_first=COMPACTION_PIN_FIRST,
        proactive_compression=proactive,
    )


def _agent_hooks(system_prompt: str) -> list:
    """TokenCapHook + PromptPeakHook, plus the transient-retry hook (factory-60) unless the
    host overlay already wraps OpenAIModel.stream with its own retry."""
    from factory.engine.strands_retry import TransientRetryHook, host_overlay_retry_active
    hooks: list = [TokenCapHook(system_prompt=system_prompt), PromptPeakHook(), OverlapPauseHook()]
    if host_overlay_retry_active():
        print("Engine retry: host overlay retry active; repo retry hook not attached", file=sys.stderr)
    else:
        hooks.append(TransientRetryHook())
    return hooks


# ---------------------------------------------------------------------------
# Agent factory.
# ---------------------------------------------------------------------------
def _create_agent(model_url: str, model_id: str, temperature: float,
                  system_prompt: str = SYSTEM_PROMPT) -> Any:
    """Build the real Strands Agent."""
    from strands import Agent, tool
    from strands.models.openai import OpenAIModel

    return Agent(
        model=OpenAIModel(
            client_args={
                "base_url": model_url,
                "api_key": "rapid-mlx",
                "timeout": 900,
                "default_headers": _tag_headers(),
            },
            model_id=model_id,
            params=_model_params(temperature),
            context_window_limit=COMPACTION_WINDOW_TOKENS,
        ),
        tools=[tool(t) for t in TOOLS],
        callback_handler=None,
        system_prompt=system_prompt,
        conversation_manager=_build_conversation_manager(),
        hooks=_agent_hooks(system_prompt),
    )


# ---------------------------------------------------------------------------
# CLI entry point.
# ---------------------------------------------------------------------------
def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Strands session runner — one worktree, one prompt file."
    )
    p.add_argument("workdir", help="Path to the worktree (absolute).")
    p.add_argument("prompt_file", help="Path to the prompt file (absolute).")
    p.add_argument("--dry-run", action="store_true",
                   help="Validate args and print config; do not network.")
    return p


def _strands_session(
    workdir: str,
    prompt_file: str,
    agent_factory: Callable[[], Any] | None = None,
) -> int:
    """Run a single Strands session. Returns 0 on success, non-zero on failure."""
    global _WORKDIR, _PROMPT_FILE
    _WORKDIR = os.path.realpath(os.path.expanduser(workdir))
    _PROMPT_FILE = prompt_file

    # Set session caps.
    _STATE.update(calls=0, deadline=time.time() + _SESSION_SECS)
    _PEAK["prompt_tokens"] = None

    # Capture start state for worktree change detection.
    start_head, start_status, start_diff_hash, start_snap = _capture_worktree_state(_WORKDIR)

    # KB read hook: load preferences from the git-backed KB (S6/M5).
    kb_supplement, _pref_count = _load_kb_preferences(_WORKDIR)

    # Build the system prompt to use for this session.
    # When kb_supplement is present, append it; otherwise use the default.
    system_prompt = SYSTEM_PROMPT
    if kb_supplement:
        print(f"KB preferences loaded: {_pref_count} entry(s)")
        system_prompt = SYSTEM_PROMPT + kb_supplement

    if agent_factory is not None:
        agent = agent_factory()
    else:
        # Validate model URL and resolve parameters.
        model_url = _model_url()
        model_id = _resolve_model_id(model_url)
        temperature = _get_temperature()
        agent = _create_agent(model_url, model_id, temperature,
                              system_prompt=system_prompt)

    # Read the prompt file and run the session.
    try:
        with open(prompt_file, encoding="utf-8") as fh:
            prompt = fh.read()
    except Exception as e:
        print(f"ERROR: could not read prompt file: {e}", file=sys.stderr)
        return 1

    def turn(text: str) -> tuple[Any, bool]:
        try:
            return agent(text), False
        except Exception as e:
            if _is_cut_off(e):
                return None, True
            raise

    try:
        res, cut = turn(prompt)

        # Nudge loop: 0 tool calls and no edits -> NUDGE_PROMPT (up to 2 times).
        # Recovery loop: a turn cut off by max_tokens / the server repetition guard, or
        # tool calls but no edits (the server drops malformed tool-call markup and
        # returns finish_reason=stop) -> RECOVER_PROMPT (up to _MAX_RECOVERIES times).
        nudges = recoveries = 0
        last = res
        while time.time() < _STATE["deadline"] and _STATE["calls"] <= _MAX_TOOL_CALLS:
            changed = _worktree_has_changed(_WORKDIR, start_head, start_status, start_diff_hash, start_snap)
            if not cut and _STATE["calls"] == 0 and not changed and nudges < 2:
                nudges += 1
                res, cut = turn(NUDGE_PROMPT)
            elif (cut or (_STATE["calls"] > 0 and not changed)) and recoveries < _MAX_RECOVERIES:
                recoveries += 1
                res, cut = turn(RECOVER_PROMPT)
            else:
                break
            last = res if res is not None else last
        res = last
        if cut:
            print("Session note: final turn was cut off (max_tokens)", file=sys.stderr)

        # Log the final assistant text (first 2000 chars, redacted).
        assistant_text = _extract_assistant_text(res)
        clean_text = _redact_output(assistant_text[:2000])
        print(f"Final assistant text:\n{clean_text}")

        # Summary JSON logging.
        u = getattr(res, "metrics", None)
        usage = getattr(u, "accumulated_usage", {}) if u else {}
        s = {
            "kind": "session",
            "tool_calls": _STATE["calls"],
            "error": None,
            "input_tokens": usage.get("inputTokens") if usage else None,
            "output_tokens": usage.get("outputTokens") if usage else None,
            "prompt_tokens_peak": _PEAK["prompt_tokens"],
        }
        print(f"Session complete: {json.dumps(s)}")

        # Check for empty session: tool_calls == 0 or no file changed in WORKDIR.
        has_changed = _worktree_has_changed(_WORKDIR, start_head, start_status, start_diff_hash, start_snap)
        if _STATE["calls"] == 0 or not has_changed:
            print(
                f"Session failed: empty round (tool_calls={_STATE['calls']}, worktree_changed={has_changed})",
                file=sys.stderr,
            )
            return 5

        if _STATE["calls"] > _MAX_TOOL_CALLS or time.time() > _STATE["deadline"]:
            print("Session cap hit", file=sys.stderr)
            return 2
        return 0
    except Exception as e:
        print(f"Session error: {repr(e)[:500]}", file=sys.stderr)
        return 1


def main(argv: list[str] | None = None) -> int:
    """CLI entry point."""
    parser = _build_parser()
    a = parser.parse_args(argv if argv is not None else sys.argv[1:])

    # Validate arguments: workdir must be a directory, prompt_file must be a file.
    wd = os.path.realpath(os.path.expanduser(a.workdir))
    if not os.path.isdir(wd):
        print(f"ERROR: workdir '{a.workdir}' is not a directory", file=sys.stderr)
        return 1
    pf = os.path.realpath(os.path.expanduser(a.prompt_file))
    if not os.path.isfile(pf):
        print(f"ERROR: prompt file '{a.prompt_file}' not found", file=sys.stderr)
        return 1

    try:
        url = _model_url()
    except Exception as e:
        print(f"ERROR: invalid model configuration: {e}", file=sys.stderr)
        return 1

    if a.dry_run:
        # Validate args, print config, exit 0 — no network, no strands import.
        print(f"workdir:  {wd}")
        print(f"prompt:   {pf}")
        print(f"model:    {url}")
        print(f"tools:    {[t.__name__ for t in TOOLS]}")
        print(f"caps:     SESSION_SECS={_SESSION_SECS}, MAX_TOOL_CALLS={_MAX_TOOL_CALLS}")
        return 0

    return _strands_session(wd, pf)


if __name__ == "__main__":
    raise SystemExit(main())
