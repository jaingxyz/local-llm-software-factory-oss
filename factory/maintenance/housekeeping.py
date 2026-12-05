"""Weekly housekeeping (factory-139-weekly-maintenance-b): log/backup rotation, dependency audit, status.

Runs inside ``python -m factory.maintenance.weekly`` under the same ``jobs/weekly-maintenance.lock.d`` lock,
after the branch/worktree prune. Dry-run unless ``--apply``.

Rotation (never deletes: eligible entries are MOVED to an archive directory inside the same tree)
  * logs: top-level ``*.log`` files in ``jobs/``; archive ``jobs/archive/``. Age floor 14 days, cap 2 GiB.
  * backups: top-level entries of ``~/factory-backups``; archive ``~/factory-backups/_weekly-archive/``.
    Age floor 30 days, cap 5 GiB. Age comes from a ``YYYYmmdd[-HHMMSS]`` stamp in the name when present,
    else from the newest mtime inside (lstat, never the directory's own mtime).
  * Never moved: anything modified within the last 24 hours (both passes); the newest entry of each group
    (logs: card-prefix group, unprefixed logs form one ``other`` group; backups: subject = name without
    the stamp) and the overall newest backup; the pinned keep-list (``KEEP_GLOBS``) and any name referenced
    from lessons/skills text; in-flight cards (queued/waiting/held/running, read with the -a protection
    loader; unreadable state => nothing is rotated); symlinks; ``NEVER_TOUCH`` names (Hermes config, model
    files, hold-backups). A symlinked root is refused. Sizes use lstat and never follow symlinks.
  * Age pass first, then the size-cap pass archives the oldest remaining eligible entries until the live
    total is within the cap. The plan is written to ``jobs/weekly-maintenance/rotate-<ts>-....txt`` before
    anything moves. The archive itself is never pruned; free disk by deleting from it by hand.

Dependency audit (read-only; no installs, no upgrades)
  * offline: every requirement line in ``requirements*.txt`` must be pinned with ``==``.
  * online: ``pip-audit -r <file> --no-deps --disable-pip --format json`` when pip-audit is already
    installed. It sends package names and versions to the OSV/PyPI vulnerability services (read-only, $0).
    Missing tool or network failure => the online check is reported as SKIPPED, never as 0 findings.
  * findings (apply only): a task card ``tasks/factory-weekly-dep-audit-<YYYYmmdd>.md`` plus an inbox
    ``release`` decision (appends it at the END of the queue; never ``priority``). The same finding set is
    filed once. Dry-run only reports what it would file.

Status: ``jobs/weekly-maintenance-status.json`` (never ``dep-audit.json``) plus one ``factory-report.sh``
line (event ``weekly-maintenance``; the summary starts with ``dry-run:`` or ``apply:``). There is no
existing dashboard status hook for maintenance jobs, so nothing else is written (not ``docs/STATUS.md``).
"""
from __future__ import annotations

import fnmatch
import hashlib
import importlib.util
import json
import os
import re
import secrets
import shutil
import stat
import sys
import tempfile
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

DAY = 86400
GIB = 1024 ** 3
LOG_MAX_AGE_DAYS = 14
BACKUP_MAX_AGE_DAYS = 30
LOG_CAP_BYTES = 2 * GIB
BACKUP_CAP_BYTES = 5 * GIB
RECENT_FLOOR_S = DAY  # hard floor: never rotate anything modified within 24 hours
LOG_ARCHIVE = "archive"
BACKUP_ARCHIVE = "_weekly-archive"
STATUS_FILE = "weekly-maintenance-status.json"
REPORT_CARD = "factory-weekly-maintenance"
CARD_PREFIX = "factory-weekly-dep-audit"
SOURCE = "weekly-maintenance"
# Lesson evidence (factory-smoke-hermes-114 smoke logs of 2026-11-29): pinned, never rotated.
KEEP_GLOBS = ("factory-smoke-hermes-114*", "factory-smoke-hermes-114b.detached.log")
# Never rotated even if found in a tree: Hermes config, model files, the hold-backups directory.
NEVER_TOUCH = ("config.yaml", "config.yml", "*.safetensors", "*.gguf", "models", "hold-backups*",
               "dep-audit.json")
KEEP_REF_MAX_BYTES = 20 * 1024 * 1024
_STAMP_RE = re.compile(r"(?<!\d)(\d{8})(?:[-_T]?(\d{6}))?(?!\d)")
_CARD_PREFIX_RE = re.compile(r"^([A-Za-z][A-Za-z0-9]*-\d+[A-Za-z0-9-]*)\.")
# Round logs: <card>.r<N>.<ext> (card ids need not contain digits, e.g. factory-agy-escalation-engine).
_ROUND_LOG_RE = re.compile(r"^(.+?)\.r\d+(?:\.|$)")
# Detached wrapper logs: fj-<card>[-<engine>]-r<N>.detached.log (factory/runner/wrappers.py).
_FJ_LOG_RE = re.compile(r"^fj-(.+?)(?:-(?:hermes|claude|agy|strands))?-r\d+(?:\.|$)")
_REQ_NAME_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)(\[[^\]]*\])?\s*(.*)$")

Runner = Callable[[List[str]], Any]
AuditRun = Callable[[List[str]], Tuple[int, str, str]]


# ---------------------------------------------------------------- filesystem helpers

def lsize(path: str) -> int:
    """Total size with lstat; never follows a symlink (a symlink counts as its own size)."""
    st = os.lstat(path)
    if not stat.S_ISDIR(st.st_mode):
        return st.st_size
    total = st.st_size
    for root, dirs, files in os.walk(path, followlinks=False):
        for n in dirs + files:
            try:
                total += os.lstat(os.path.join(root, n)).st_size
            except OSError:
                pass
    return total


def newest_mtime(path: str) -> float:
    """File: its lstat mtime. Directory: newest lstat mtime INSIDE it (its own mtime only if empty)."""
    st = os.lstat(path)
    if not stat.S_ISDIR(st.st_mode):
        return st.st_mtime
    best: Optional[float] = None
    for root, dirs, files in os.walk(path, followlinks=False):
        for n in dirs + files:
            try:
                m = os.lstat(os.path.join(root, n)).st_mtime
            except OSError:
                continue
            best = m if best is None else max(best, m)
    return st.st_mtime if best is None else best


def name_stamp(name: str) -> Optional[float]:
    m = _STAMP_RE.search(name)
    if not m:
        return None
    try:
        return time.mktime(time.strptime(m.group(1) + (m.group(2) or "000000"), "%Y%m%d%H%M%S"))
    except ValueError:
        return None


def backup_subject(name: str) -> str:
    s = _STAMP_RE.sub("", name, count=1)
    s = re.sub(r"[-_.]{2,}", lambda m: m.group(0)[0], s).strip("-_.")
    return s or "(unnamed)"


def log_group(name: str) -> str:
    """Card id of a card log (fj- wrapper log, ``<card>.r<N>.*``, or ``<card-with-digits>.*``); else ``other``."""
    for rx in (_FJ_LOG_RE, _ROUND_LOG_RE, _CARD_PREFIX_RE):
        m = rx.match(name)
        if m:
            return m.group(1)
    return "other"


def _matches(name: str, globs: Sequence[str]) -> bool:
    return any(fnmatch.fnmatchcase(name, g) for g in globs)


def load_keep_refs(dirs: Sequence[str]) -> str:
    """Concatenated lessons/skills text (``*.md``/``*.txt``/``*.yaml``/``*.json``/``*.jsonl``).

    Raises OSError if a dir is unreadable (fail closed)."""
    chunks: List[str] = []
    budget = KEEP_REF_MAX_BYTES
    for d in dirs:
        if not d or not os.path.isdir(d):
            continue
        os.listdir(d)  # raise if unreadable: fail closed
        for root, _dirs, files in os.walk(d, followlinks=False):
            for n in sorted(files):
                if not n.endswith((".md", ".txt", ".yaml", ".yml", ".json", ".jsonl")) or budget <= 0:
                    continue
                with open(os.path.join(root, n), encoding="utf-8", errors="replace") as f:
                    text = f.read(budget)
                budget -= len(text)
                chunks.append(text)
    return "\n".join(chunks)


# ---------------------------------------------------------------- rotation

@dataclass
class Entry:
    name: str
    path: str
    group: str
    age_ts: float   # timestamp the age is measured from
    mtime: float    # newest modification (24-hour floor)
    size: int
    reason: str = ""  # why it is kept ("" = eligible)


@dataclass
class TreeResult:
    tree: str
    status: str = "ok"
    moved: List[str] = field(default_factory=list)
    moved_bytes: int = 0
    kept_newest_bytes: int = 0
    total_before: int = 0
    total_after: int = 0
    over_cap: bool = False
    skips: Dict[str, int] = field(default_factory=dict)

    def as_dict(self) -> Dict[str, Any]:
        return {"tree": self.tree, "status": self.status, "moved": len(self.moved), "moved_bytes": self.moved_bytes,
                "kept_newest_bytes": self.kept_newest_bytes, "total_before": self.total_before,
                "total_after": self.total_after, "over_cap": self.over_cap, "skips": dict(self.skips)}


def _scan(root: str, kind: str, archive: str, keep_text: str, inflight: Set[str], now: float,
          res: TreeResult) -> List[Entry]:
    entries: List[Entry] = []
    for name in sorted(os.listdir(root)):
        path = os.path.join(root, name)
        try:
            st = os.lstat(path)
        except OSError:
            continue
        if name == archive:
            continue
        if kind == "logs" and (not name.endswith(".log") or not stat.S_ISREG(st.st_mode)):
            continue
        if kind == "backups" and name.startswith("."):
            continue
        if stat.S_ISLNK(st.st_mode):
            res.skips["symlink"] = res.skips.get("symlink", 0) + 1
            continue
        if kind == "logs":
            group, age_ts, mtime = log_group(name), st.st_mtime, st.st_mtime
        else:
            group = backup_subject(name)
            mtime = newest_mtime(path)
            age_ts = name_stamp(name) or mtime
        e = Entry(name, path, group, age_ts, mtime, lsize(path))
        if _matches(name, NEVER_TOUCH):
            e.reason = "never touch"
        elif _matches(name, KEEP_GLOBS) or (keep_text and name in keep_text):
            e.reason = "keep-list"
        elif any(c and c in name for c in inflight):
            e.reason = "in-flight"
        elif now - mtime < RECENT_FLOOR_S:
            e.reason = "modified <24h"
        entries.append(e)
    return entries


def plan_rotation(entries: List[Entry], max_age_days: int, cap: int, now: float, kind: str,
                  res: TreeResult) -> List[Entry]:
    """Mark keeps, then pick the age-pass and size-cap-pass victims (oldest first)."""
    newest: Dict[str, Entry] = {}
    for e in entries:
        if e.group not in newest or e.age_ts > newest[e.group].age_ts:
            newest[e.group] = e
    for e in newest.values():
        if not e.reason:
            e.reason = "newest of group"
    if kind == "backups" and entries:
        top = max(entries, key=lambda x: x.age_ts)
        if not top.reason or top.reason == "newest of group":
            top.reason = "newest backup"
    floor = now - max_age_days * DAY
    for e in entries:
        if e.reason in ("newest of group", "newest backup") and e.age_ts < floor:
            res.kept_newest_bytes += e.size
    for e in entries:
        if e.reason:
            res.skips[e.reason] = res.skips.get(e.reason, 0) + 1
    eligible = sorted((e for e in entries if not e.reason), key=lambda x: x.age_ts)
    victims = [e for e in eligible if e.age_ts < floor]
    total = sum(e.size for e in entries)
    res.total_before = total
    remaining = total - sum(e.size for e in victims)
    chosen = {e.path for e in victims}
    for e in eligible:
        if remaining <= cap:
            break
        if e.path not in chosen:
            chosen.add(e.path)
            victims.append(e)
            remaining -= e.size
    res.over_cap = remaining > cap
    res.total_after = remaining
    return victims


def _unique(dest_dir: str, name: str) -> str:
    dest = os.path.join(dest_dir, name)
    n = 1
    while os.path.lexists(dest):
        dest = os.path.join(dest_dir, f"{name}.{n}")
        n += 1
    return dest


def write_plan(jobs_dir: str, apply: bool, victims: Dict[str, List[Entry]]) -> str:
    d = os.path.join(jobs_dir, "weekly-maintenance")
    os.makedirs(d, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    path = os.path.join(d, f"rotate-{stamp}-{os.getpid()}-{secrets.token_hex(4)}.txt")
    lines = [f"# factory weekly rotation plan {stamp} mode={'apply' if apply else 'dry-run'}",
             "# restore: mv <archive path> <original path>"]
    for tree, vs in victims.items():
        for e in vs:
            lines.append(f"{tree} {e.path} {e.size} {time.strftime('%F', time.localtime(e.age_ts))}")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, ("\n".join(lines) + "\n").encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)
    return path


def rotate(jobs_dir: str, backups_dir: str, *, apply: bool, inflight: Optional[Set[str]],
           keep_ref_dirs: Sequence[str], now: Optional[float] = None, log_cap: int = LOG_CAP_BYTES,
           backup_cap: int = BACKUP_CAP_BYTES, log_days: int = LOG_MAX_AGE_DAYS,
           backup_days: int = BACKUP_MAX_AGE_DAYS) -> Tuple[List[TreeResult], List[str], Optional[str]]:
    """Returns (per-tree results, report lines, plan file). ``inflight=None`` => protection unknown."""
    now = time.time() if now is None else now
    lines: List[str] = []
    results = [TreeResult("logs"), TreeResult("backups")]
    if inflight is None:
        for r in results:
            r.status = "skipped: running state unknown"
        lines.append("rotation skipped: running state unknown; nothing moved")
        return results, lines, None
    try:
        keep_text = load_keep_refs(keep_ref_dirs)
    except OSError as e:
        for r in results:
            r.status = "skipped: keep-list unreadable"
        lines.append(f"rotation skipped: lessons/skills unreadable ({e}); nothing moved")
        return results, lines, None
    specs = [(results[0], jobs_dir, LOG_ARCHIVE, log_days, log_cap),
             (results[1], backups_dir, BACKUP_ARCHIVE, backup_days, backup_cap)]
    victims: Dict[str, List[Entry]] = {}
    for res, root, archive, days, cap in specs:
        if os.path.islink(root):
            res.status = "skipped: symlinked root refused"
            lines.append(f"rotation {res.tree}: {root} is a symlink; refused")
            continue
        if not os.path.isdir(root):
            res.status = "skipped: missing"
            lines.append(f"rotation {res.tree}: {root} missing; nothing to do")
            continue
        entries = _scan(root, res.tree, archive, keep_text, inflight, now, res)
        victims[res.tree] = plan_rotation(entries, days, cap, now, res.tree, res)
    plan = None
    if any(victims.values()):
        try:
            plan = write_plan(jobs_dir, apply, victims)
        except OSError as e:
            lines.append(f"error: rotation plan could not be written ({e}); nothing moved")
            for r in results:
                r.status = "error: plan not written"
            return results, lines, None
        lines.append(f"rotation plan: {plan}")
    for res, root, archive, _days, _cap in specs:
        for e in victims.get(res.tree, []):
            if not apply:
                lines.append(f"would archive {res.tree} {e.name} ({e.size} bytes)")
                res.moved.append(e.name)
                res.moved_bytes += e.size
                continue
            dest_dir = os.path.join(root, archive)
            try:
                if os.path.islink(dest_dir):
                    raise OSError("archive dir is a symlink")
                os.makedirs(dest_dir, exist_ok=True)
                if os.path.islink(e.path):
                    raise OSError("became a symlink")
                os.rename(e.path, _unique(dest_dir, e.name))
            except OSError as err:
                res.skips["move failed"] = res.skips.get("move failed", 0) + 1
                lines.append(f"skip (move failed): {res.tree} {e.name}: {err}")
                continue
            res.moved.append(e.name)
            res.moved_bytes += e.size
            lines.append(f"archived {res.tree} {e.name} ({e.size} bytes)")
        if res.status == "ok":
            verb = "archived" if apply else "would archive"
            lines.append(f"rotation {res.tree}: {verb} {len(res.moved)} ({res.moved_bytes} bytes); "
                         f"kept {res.kept_newest_bytes} bytes as newest of their group; "
                         f"total {res.total_before} -> {res.total_after} bytes"
                         + ("; STILL OVER CAP" if res.over_cap else ""))
    return results, lines, plan


# ---------------------------------------------------------------- dependency audit

def requirement_files(repo: str) -> List[str]:
    return [p for p in (os.path.join(repo, n) for n in ("requirements.txt", "requirements-dev.txt"))
            if os.path.isfile(p)]


def offline_findings(paths: Sequence[str]) -> List[Dict[str, str]]:
    out: List[Dict[str, str]] = []
    for p in paths:
        with open(p, encoding="utf-8") as f:
            for raw in f:
                line = raw.split("#", 1)[0].strip()
                if not line or line.startswith("-"):
                    continue
                m = _REQ_NAME_RE.match(line)
                spec = m.group(3).split(";", 1)[0].strip() if m else ""
                if not m or not re.fullmatch(r"==\s*[^,*\s]+", spec):
                    out.append({"kind": "unpinned", "package": m.group(1) if m else line,
                                "detail": f"{os.path.basename(p)}: '{line}' is not pinned with =="})
    return out


def pip_audit_cmd() -> Optional[List[str]]:
    if importlib.util.find_spec("pip_audit") is not None:
        return [sys.executable, "-m", "pip_audit"]
    exe = shutil.which("pip-audit")
    return [exe] if exe else None


def _default_audit_run(cmd: List[str]) -> Tuple[int, str, str]:
    from factory.maintenance.weekly import default_run
    return default_run(cmd, None, 300)


def audit(repo: str, *, run: Optional[AuditRun] = None,
          tool: Optional[List[str]] = None, find_tool: Optional[Callable[[], Optional[List[str]]]] = None
          ) -> Dict[str, Any]:
    """Read-only audit. ``online`` is ``ran`` or ``skipped: <why>`` (a skip is never 0 findings)."""
    run = run or _default_audit_run
    files = requirement_files(repo)
    res: Dict[str, Any] = {"files": [os.path.basename(p) for p in files], "findings": [], "online": "",
                           "offline": "ran"}
    if not files:
        res["online"] = res["offline"] = "skipped: no requirements files"
        return res
    res["findings"].extend(offline_findings(files))
    cmd = tool if tool is not None else (find_tool or pip_audit_cmd)()
    if not cmd:
        res["online"] = ("skipped: pip-audit not installed (no install attempted); "
                         "only the offline pin check ran")
        return res
    for p in files:
        rc, out, err = run(cmd + ["-r", p, "--no-deps", "--disable-pip", "--format", "json",
                                  "--progress-spinner", "off"])
        try:
            data = json.loads(out) if out.strip() else None
        except ValueError:
            data = None
        deps = data.get("dependencies") if isinstance(data, dict) else None
        if rc not in (0, 1) or not isinstance(deps, list):
            res["online"] = (f"skipped: pip-audit failed on {os.path.basename(p)} (rc={rc}; network "
                             f"unavailable?): {(err or out).strip()[:160]}")
            return res
        for d in deps:
            for v in (d.get("vulns") or []) if isinstance(d, dict) else []:
                fixes = ", ".join(v.get("fix_versions") or []) or "none listed"
                res["findings"].append({"kind": "vulnerability", "package": str(d.get("name")),
                                        "detail": f"{d.get('name')}=={d.get('version')}: {v.get('id')} "
                                                  f"(fix: {fixes})"})
    res["online"] = "ran"
    return res


def findings_hash(findings: List[Dict[str, str]]) -> str:
    return hashlib.sha256(json.dumps(sorted(f["detail"] for f in findings)).encode()).hexdigest()[:16]


def card_text(card: str, findings: List[Dict[str, str]], online: str) -> str:
    rows = "\n".join(f"- {f['kind']}: {f['detail']}" for f in findings)
    return (f"# {card} — dependency/security audit findings from the weekly maintenance run\n"
            "Repo: local-llm-software-factory. Data class: O. Engine allowlist: strands, hermes, agy, claude. "
            "Reviewer: claude. Base: main. Round cap: 3.\n"
            "Engine: hermes (fallback: claude).\n\n"
            "## Context\n"
            "Filed by the weekly maintenance job (factory/maintenance/housekeeping.py). The audit is read-only; "
            f"nothing was upgraded. Online vulnerability lookup: {online}.\n\n"
            f"## Findings\n{rows}\n\n"
            "## Scope\n"
            "- Pin or upgrade only the packages listed above in requirements*.txt; keep the suite green.\n"
            "- $0. No other dependency changes.\n")


def file_followup(findings: List[Dict[str, str]], online: str, tasks_dir: str, inbox_dir: str,
                  last_hash: str) -> Tuple[Optional[str], Optional[str], str]:
    """Write the card and drop an inbox ``release`` (end of queue). Returns (card, decision, note)."""
    from factory.inbox.schema import validate_file
    from factory.queue.dep_audit import _atomic_drop

    h = findings_hash(findings)
    if h == last_hash:
        return None, None, "same findings already filed; not refiled"
    card = f"{CARD_PREFIX}-{time.strftime('%Y%m%d')}"
    card_path = os.path.join(tasks_dir, f"{card}.md")
    if os.path.lexists(card_path):
        return None, None, f"card {card} already exists; not refiled"
    os.makedirs(tasks_dir, exist_ok=True)
    _atomic_drop(tasks_dir, f"{card}.md", card_text(card, findings, online))
    name = f"{SOURCE}-{time.strftime('%Y%m%d-%H%M%S')}-release-{card}.yaml"
    body = (f"release: [{card}]\norder: listed\nfrom: {SOURCE}\n"
            f"note: {json.dumps(f'{len(findings)} dependency audit finding(s)')}\n")
    with tempfile.TemporaryDirectory(prefix="weekly-maint-") as scratch:
        probe = os.path.join(scratch, name)
        with open(probe, "w", encoding="utf-8") as f:
            f.write(body)
        why = validate_file(probe, tasks_dir)
    if why:
        return card, None, f"card written but release rejected: {why}"
    return card, _atomic_drop(inbox_dir, name, body), "filed"


# ---------------------------------------------------------------- status

def _send(event: str, summary: str, runner: Optional[Runner]) -> None:
    from factory.kanban.orchestrator import send_report

    send_report(REPORT_CARD, event, summary[:900], runner=runner)


def _atomic_json(path: str, data: Dict[str, Any]) -> None:
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".weekly-status-")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, sort_keys=True)
    os.replace(tmp, path)


def _read_status(path: str) -> Dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def run_housekeeping(rep: Any, *, repo: str, jobs_dir: str, tasks_dir: str, inbox_dir: str, backups_dir: str,
                     keep_ref_dirs: Sequence[str], apply: bool, report_runner: Optional[Runner] = None,
                     audit_run: Optional[AuditRun] = None, audit_tool: Optional[List[str]] = None,
                     find_tool: Optional[Callable[[], Optional[List[str]]]] = None,
                     now: Optional[float] = None, **caps: Any) -> Dict[str, Any]:
    """Rotation, audit, status. ``rep`` is the weekly ``Report`` (lines are appended to it)."""
    from factory.maintenance.weekly import ProtectionUnknown, load_protection

    try:
        inflight: Optional[Set[str]] = load_protection(jobs_dir, tasks_dir, inbox_dir)
    except ProtectionUnknown as e:
        rep.say(f"rotation: running state unknown ({e})")
        inflight = None
    results, lines, plan = rotate(jobs_dir, backups_dir, apply=apply, inflight=inflight,
                                  keep_ref_dirs=keep_ref_dirs, now=now, **caps)
    for ln in lines:
        rep.say(ln)
    if any(r.status.startswith("error") for r in results):
        rep.errors.append("rotation plan not written")

    status_path = os.path.join(jobs_dir, STATUS_FILE)
    prev = _read_status(status_path)
    aud = audit(repo, run=audit_run, tool=audit_tool, find_tool=find_tool)
    filed: Dict[str, Any] = {"card": None, "decision": None, "note": "no findings"}
    last_hash = str(prev.get("audit", {}).get("filed_hash", "")) if isinstance(prev.get("audit"), dict) else ""
    if aud["findings"]:
        if apply:
            try:
                card, decision, note = file_followup(aud["findings"], aud["online"], tasks_dir, inbox_dir, last_hash)
            except OSError as e:
                card, decision, note = None, None, f"filing failed: {e}"
            filed = {"card": card, "decision": decision, "note": note}
        else:
            filed["note"] = f"dry-run: would file a follow-up card with {len(aud['findings'])} finding(s)"
    rep.say(f"audit: offline={aud['offline']}; online={aud['online']}; findings={len(aud['findings'])}; "
            f"{filed['note']}" + (f" ({filed['card']})" if filed["card"] else ""))
    for f in aud["findings"][:20]:
        rep.say(f"audit finding: {f['kind']}: {f['detail']}")

    mode = "apply" if apply else "dry-run"
    filed_hash = findings_hash(aud["findings"]) if filed.get("decision") else last_hash
    status = {
        "ts": time.strftime("%F %T"), "mode": mode, "rotation_plan": plan,
        "rotation": [r.as_dict() for r in results],
        "prune": {"removed_worktrees": len(rep.removed_worktrees), "deleted_branches": len(rep.deleted_branches),
                  "deleted_remote": len(rep.deleted_remote), "errors": list(rep.errors)},
        "audit": {"offline": aud["offline"], "online": aud["online"], "findings": len(aud["findings"]),
                  "filed_card": filed["card"], "filed_decision": filed["decision"], "note": filed["note"],
                  "filed_hash": filed_hash},
    }
    try:
        _atomic_json(status_path, status)
        rep.say(f"status: {status_path}")
    except OSError as e:
        rep.say(f"status file not written: {e}")
    lg, bk = results
    verb = "archived" if apply else "would archive"
    summary = (f"{mode}: pruned worktrees={len(rep.removed_worktrees)} branches={len(rep.deleted_branches)} "
               f"remote={len(rep.deleted_remote)}; {verb} logs={len(lg.moved)} backups={len(bk.moved)} "
               f"({lg.moved_bytes + bk.moved_bytes} bytes); audit online={aud['online'][:60]} "
               f"findings={len(aud['findings'])}; {filed['note'][:80]}")
    _send("weekly-maintenance", summary, report_runner)  # summary starts with the mode (dry-run / apply)
    return status
