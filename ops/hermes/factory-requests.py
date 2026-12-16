#!/usr/bin/env python3
"""factory-requests.py — Hermes request queue for factory work (2026-11-16, the maintainer: "all future
actions go via Hermes only").  Run every 5 min by the Hermes no-agent cron `factory-requests`
(~/.hermes/scripts/factory-requests.sh).  Docs: ~/.hermes/handoffs/OPS-hermes-routing.md,
docs/auto-cap-raise.md.  Repo copy: ops/hermes/factory-requests.py (factory-80); install with
ops/hermes/install-factory-requests.sh (idle check, backup, syntax check, md5).

Grok Bot (or the maintainer) files a request as ~/.hermes/handoffs/requests/<id>.yaml instead of
editing the Mac over ssh.  Requests are DATA ONLY (yaml.safe_load, whitelisted keys per action);
nothing in them is executed as code.  Actions:

  fix_round  — start round N of an existing card on the live runner, then the merge gate.
  create_card — write a new tasks/<card>.md (does not start a round). Optional release: true
                unholds the card if a .hold is present (same as inbox hold-backup).
  release / unhold — move tasks/<card>.hold to tasks/hold-backup/ (idempotent). Does not
                launch work. Queue order still uses the decision inbox
                (factory-inbox.sh submit).
  raise_cap  — bump a card's "Round cap: N" by exactly +1 (from_cap must match the file; a
                request whose to_cap is already in force is a no-op).  Backs up the task file
                first. Optional note is appended to the task body.  Runs even when the factory
                is busy (task-file only).  Also raises the plan-gate cap: a "Plan round cap: N"
                header line goes up by +1; without one, a raise above the plan default (6)
                writes "Plan round cap: <to_cap>" under the Round cap line.
  answer_locks — answer the intake plan gate's open questions (tasks/<card>.locks-needed.md).
                answers: numbered lines ("2. use X"). Backs up the task file (~/factory-backups/),
                appends a "## Decisions (locked)" section (unanswered questions take the
                recommended default, marked "(default)"), and removes only the single-line
                .hold the gate wrote (never an inbox or human hold), so the gate runs once more.
                Task-file only; runs even when the factory is busy.
  deps_install — add a card's approved new dependency on the host, outside the engine sandbox
                (factory/runner/deps_install.py): card, ecosystem (npm|pip|uv|cargo), packages
                (name or name@version; latest stable pinned exactly), approved_by (required).
                Installs with scripts off in the card worktree on card/<card>, verifies only the
                manifest/lockfile changed with exactly the requested new top-level entries,
                commits, pushes the card branch and records jobs/<card>.deps.json.  Waits while
                the kill switch is on or the card has a round running; never starts a round.

Order in every pass (factory-80 race fix): raise_cap first, then create_card / release /
unhold, then fix_round.  The round-cap check of a fix_round is made when it is processed, so a
raise_cap filed together with (or just before) its fix_round always lands first.

A fix_round starts only when ALL hold: kill_switch off; card task exists, not .hold, not merged;
round <= the task's "Round cap: N"; r<N> not started; r<N-1> finished; every `after` condition
met; factory idle (no factory-job.sh / strands / agy process, no live detached runner, no
enabled fj- cron).  Launch = factory-detach.sh (launch-and-exit; immune to the 3600 s limit).

Auto cap raise (factory-80; the maintainer's standing approval of 16 Nov 2026 10:17 PM PST for
autonomous operation, including one-off cap raises within spend caps).  When a card has used
its last round (from a fix_round for round cap+1, or from the scan of finished cards), Hermes
decides by itself (auto_cap_policy):
  * raise  — latest round is CHANGES REQUESTED and the card is converging (BLOCKING/MAJOR count
             not growing) or the failure is mechanical (syntax, rebase, environment), or the
             latest round was empty/broken.  Cap +1 with a task-file backup, an "## Auto cap
             raise" section, a report in handoffs/reports and an "auto-fixed" event; the next
             fix_round is queued (scan) or launched (request).
  * hold   — at most AUTO_MAX_RAISES auto raises per card and never above AUTO_MAX_CAP; when
             they are used up (or the card diverges) the card is held (.hold), a re-scope report
             is written, and only then a "blocked: needs the maintainer" event is posted.
  * refuse — spend / cloud_cell / chotu / security-hold / human-gate cards, or cards that say
             "Do not raise caps", unless an approval is on record (approved_by on the request,
             "Auto cap raise: approved" in the task header, or a handoffs/approvals/<card>* file
             with approved_by: and categories: [cap_raise]).  Posts "blocked: needs the maintainer".
"needs the maintainer" wording is used only for those human decisions.
Rollback for the auto policy alone: FACTORY_AUTO_CAP_RAISE=0 in the cron script's environment.
Prints nothing unless something was accepted/rejected (cron deliver=local, so it never chats).
Rollback: pause/remove the cron; restore this file from ~/.hermes/backups/; pending requests
stay as files.
"""
import glob, json, os, re, shutil, subprocess, sys, time
import yaml

def _init_paths():
    global H, RQ, J, T, LOG, WAITF, REPORTS, AUTOF, REPO
    H = os.environ.get("FACTORY_HERMES_HOME") or os.path.expanduser("~/.hermes")
    REPO = os.environ.get("FACTORY_REPO") or os.path.expanduser("~/code/local-llm-software-factory")
    RQ = os.path.join(H, "handoffs", "requests")
    J = os.path.join(H, "handoffs", "jobs")
    T = os.path.join(H, "handoffs", "tasks")
    REPORTS = os.path.join(H, "handoffs", "reports")
    LOG = os.path.join(RQ, "state", "requests.log")
    WAITF = os.path.join(RQ, "state", "waiting.json")
    AUTOF = os.path.join(RQ, "state", "auto-cap.json")
    for d in ("processed", "rejected", "state"):
        os.makedirs(os.path.join(RQ, d), exist_ok=True)
    os.makedirs(T, exist_ok=True)
    os.makedirs(os.path.join(T, "hold-backup"), exist_ok=True)

_init_paths()
COMMON = {"id", "action", "from", "note", "approved_by"}
KEYS = {
    "fix_round": COMMON | {"card", "round", "engine", "reviewer", "after"},
    "create_card": COMMON | {"card", "title", "body", "release"},
    "release": COMMON | {"card", "cards"},
    "unhold": COMMON | {"card", "cards"},
    "raise_cap": COMMON | {"card", "from_cap", "to_cap"},
    "answer_locks": COMMON | {"card", "answers"},
    "deps_install": COMMON | {"card", "ecosystem", "packages"},
}
# factory-80: raise_cap before everything, fix_round last (race fix).  A deps_install runs before
# fix_round so a round filed together with it builds on the new dependency commit.
ORDER = {"raise_cap": 0, "create_card": 1, "release": 1, "unhold": 1, "answer_locks": 1,
         "deps_install": 1, "fix_round": 2}
MAX_ANSWERS = 16 * 1024
AFTER_KEYS = {"pid_file_gone", "resolved"}
CARD_RE = re.compile(r"factory-[A-Za-z0-9._-]+$")
MAX_BYTES = 64 * 1024
TS = time.strftime("%Y%m%d-%H%M%S")

# --- factory-80 auto cap raise policy -------------------------------------------------------
AUTO_MAX_RAISES = 2           # auto raises per card (manual raise_cap requests do not count)
AUTO_MAX_CAP = 5              # an auto raise never sets a cap above this
AUTO_SCAN_MAX_AGE_S = 24 * 3600  # the scan only looks at cards whose last round ended this recently
AUTO_HEADING = "## Auto cap raise ("
# Card name or title words that make a card a spend / cloud / chotu / security / human-gate card.
EXCLUDED_NAME_RE = re.compile(
    r"spend|budget|billing|paid|gpu|cloud[-_ ]?cell|cloud-trial|chotu|security", re.I)
HUMAN_GATE_RE = re.compile(r"\bHUMAN\b|BUDGET GATE|security[- ]hold")
NO_RAISE_RE = re.compile(r"do not raise (round )?caps?|never raise (round )?caps?|"
                         r"auto cap raise:\s*(no|off|never)", re.I)
APPROVED_RE = re.compile(r"^\s*auto cap raise:\s*approved\b", re.I | re.M)
MECHANICAL_RE = re.compile(
    r"syntax ?error|IndentationError|does not (compile|parse)|py_compile|needs? (a )?rebase|"
    r"rebase (onto|on) (current |origin/)?main|rebase conflict|failed to rebase|merge conflict|"
    r"conflict markers?|ModuleNotFoundError|ImportError|command not found|No space left|ENOSPC|"
    r"out of memory|\bOOM\b|timed out|stall(ed)?\b|network (error|unreachable)|"
    r"empty round|environment (issue|problem|failure)|flaky", re.I)
FINDING_RE = re.compile(r"\b(BLOCKING|MAJOR)\b")
FINDING_SKIP_RE = re.compile(r"BLOCKING\s*/\s*MAJOR|BLOCKING or MAJOR|VERDICT:|"
                             r"\bno (BLOCKING|MAJOR)\b|\b(BLOCKING|MAJOR)\s*[:=]?\s*(none|0)\b", re.I)


def log(msg):
    os.makedirs(os.path.dirname(LOG), exist_ok=True)
    with open(LOG, "a") as f:
        f.write(f"{time.strftime('%F %T %Z')} {msg}\n")

def report(card, ev, msg):
    sh = os.path.join(H, "bin", "factory-report.sh")
    if not os.path.isfile(sh):
        return
    try:
        subprocess.run([sh, card, ev, msg], stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=60)
    except Exception:
        pass

FACTORY_CMD_MARKERS = ("factory-job.sh", "factory-run-round.sh", "factory-merge-pr.sh", "factory-detach",
                      "factory-runners/")

def pid_command(pid):
    try:
        r = subprocess.run(["ps", "-p", str(int(pid)), "-o", "command="],
                           capture_output=True, text=True, timeout=10)
        return r.stdout.strip() if r.returncode == 0 else ""
    except Exception:
        return ""

def alive(pid, name=None):
    """True only if pid exists AND its command line is a factory job (same rule as
    factory-detach.sh): a reused pid now owned by an unrelated process is not a live runner."""
    try:
        os.kill(int(pid), 0)
    except Exception:
        return False
    cmd = pid_command(pid)
    if not cmd:
        return False
    return any(m in cmd for m in FACTORY_CMD_MARKERS) or bool(name and name in cmd)

def pidfile_alive(name):
    p = os.path.join(J, f"{name}.pid")
    try:
        return alive(open(p).read().strip(), name)
    except Exception:
        return False

def ps():
    return subprocess.run(["ps", "-axo", "command="], capture_output=True, text=True).stdout.splitlines()

def maintenance_reason():
    """Hermes maintenance pause (same rule as factory/maintenance/lock.py): the lock counts only
    while its pid is alive and it is younger than FACTORY_MAINTENANCE_LOCK_MAX_S (default 2 h)."""
    p = os.environ.get("FACTORY_MAINTENANCE_LOCK") or os.path.join(H, "handoffs", "state", "maintenance.lock")
    try:
        d = json.load(open(p, encoding="utf-8"))
        pid, started = int(d.get("pid") or 0), float(d.get("started") or 0)
        max_s = float(os.environ.get("FACTORY_MAINTENANCE_LOCK_MAX_S") or 7200)
    except Exception:
        return ""
    if pid <= 0 or time.time() - started >= max_s:
        return ""
    try:
        os.kill(pid, 0)
    except PermissionError:
        pass
    except Exception:
        return ""
    return f"paused: Hermes maintenance ({d.get('job') or 'unknown job'})"

def busy_reason():
    m = maintenance_reason()
    if m:
        return m
    for l in ps():
        if "grep" in l:
            continue
        if re.search(r"/factory-job\.sh ", l) and "factory-wait-for-idle-then" not in l:
            return "factory-job.sh running"
        # A bare interactive `agy` (a person's TUI session) is not a factory engine; factory runs
        # always pass arguments (agy -p ...), so only an agy with arguments counts as busy.
        if "strands_session.py" in l or re.search(r"(^|/)agy\s+\S", l):
            return "local engine running"
        if re.search(r"factory-runners/(unstall-chain\S*\.sh|req-)", l):
            return "detached runner process alive"
    for p in glob.glob(os.path.join(J, "*.pid")):
        n = os.path.basename(p)[:-4]
        if (n.startswith("unstall-chain") or n.startswith("req-")) and pidfile_alive(n):
            return f"detached runner {n} alive"
    try:
        j = json.load(open(os.path.join(H, "cron", "jobs.json")))
        jobs = j["jobs"] if isinstance(j, dict) else j
        for x in jobs:
            if x.get("enabled", True) and str(x.get("name", "")).startswith("fj-"):
                return f"fj cron {x.get('name')} pending"
    except Exception:
        return "cannot read cron jobs.json"
    return ""

def flags():
    try:
        return open(os.path.join(REPO, "config", "factory-flags.yaml")).read()
    except Exception:
        return ""

def kill_switch_on():
    return bool(re.search(r"^kill_switch:\s*on", flags(), re.M))

def status(card, n):
    try:
        return open(os.path.join(J, f"{card}.r{n}.status")).readline().strip()
    except Exception:
        return ""

def rounds(card):
    return sorted(int(m.group(1)) for p in glob.glob(os.path.join(J, f"{card}.r*.status"))
                  if (m := re.search(r"\.r(\d+)\.status$", p)))

def merged(card):
    return (os.path.exists(os.path.join(J, f"{card}.merged"))
            or os.path.exists(os.path.join(T, f"{card}.done")))

def resolved(card):
    if merged(card):
        return True
    if any(f"/factory-job.sh {card} " in l for l in ps()):
        return False
    rs = rounds(card)
    if not rs:
        return False
    st = status(card, max(rs))
    return bool(st) and not st.startswith("running") and (
        os.path.exists(os.path.join(T, f"{card}.failed")) or "CHANGES" in st or st.startswith(("aborted", "failed")))

def card_list(r):
    cards = r.get("cards", r.get("card"))
    if isinstance(cards, str):
        cards = [cards]
    if not isinstance(cards, list) or not cards:
        return None
    return [str(c) for c in cards]

def task_body(card):
    try:
        return open(os.path.join(T, f"{card}.md"), encoding="utf-8").read()
    except Exception:
        return None

def card_cap(card):
    body = task_body(card)
    m = re.search(r"(?<!plan )Round cap:\s*(\d+)", body or "")
    return int(m.group(1)) if m else None

# Plan-gate round cap; keep in step with factory/s0/intake_plan_apply.py (a test checks it).
DEFAULT_PLAN_ROUND_CAP = 6
_PLAN_CAP_RE = re.compile(r"\bPlan round cap:[ \t]*(\d+)")

def _header_end(body):
    m = re.search(r"^##\s", body, re.M)
    return m.start() if m else len(body)

def plan_card_cap(body):
    """The header's "Plan round cap: N", else the plan default (same read as the plan gate)."""
    body = body or ""
    hit = _PLAN_CAP_RE.search(body, 0, _header_end(body))
    return int(hit.group(1)) if hit and int(hit.group(1)) >= 1 else DEFAULT_PLAN_ROUND_CAP

def _raise_plan_cap(body, to_cap):
    """Raise the plan-gate cap with a build cap raise (see raise_cap in the docstring)."""
    hit = _PLAN_CAP_RE.search(body, 0, _header_end(body))
    if hit:
        new = int(hit.group(1)) + 1
        return body[:hit.start(1)] + str(new) + body[hit.end(1):]
    if to_cap <= DEFAULT_PLAN_ROUND_CAP:
        return body
    cap_line = re.search(r"^[^\n]*(?<!plan )Round cap:\s*\d+[^\n]*$", body, re.M)
    if not cap_line:
        return body
    return body[:cap_line.end()] + f"\nPlan round cap: {to_cap}." + body[cap_line.end():]

def validate(r):
    if not isinstance(r, dict):
        return "not a mapping"
    action = r.get("action")
    if action not in KEYS:
        return f"action must be {' / '.join(sorted(KEYS))}"
    bad = set(r) - KEYS[action]
    if bad:
        return f"unknown keys {sorted(bad)}"
    if action == "fix_round":
        return validate_fix_round(r)
    if action == "create_card":
        return validate_create_card(r)
    if action == "raise_cap":
        return validate_raise_cap(r)
    if action == "answer_locks":
        return validate_answer_locks(r)
    if action == "deps_install":
        return validate_deps_install(r)
    return validate_release(r)

def _deps_install():
    """factory/runner/deps_install.py from the deployed checkout."""
    if REPO not in sys.path:
        sys.path.insert(0, REPO)
    from factory.runner import deps_install
    return deps_install

def validate_deps_install(r):
    card = str(r.get("card", ""))
    if not CARD_RE.fullmatch(card) or not os.path.isfile(os.path.join(T, f"{card}.md")):
        return f"unknown card {card!r}"
    return _deps_install().validate(r)

def deps_install_blocked(r):
    """Why a deps_install must wait ('' = run now): kill switch, or the card's round is running."""
    card = r["card"]
    if kill_switch_on():
        return "kill switch on"
    rs = rounds(card)
    if rs and status(card, rs[-1]).startswith("running"):
        return f"{card} r{rs[-1]} is running"
    if any(f"/factory-job.sh {card} " in l for l in ps()):
        return f"{card} job is running"
    return ""

def apply_deps_install(r):
    di = _deps_install()
    ctx = di.Ctx(tasks_dir=T, jobs_dir=J,
                 targets_config=os.environ.get("FACTORY_TARGETS_CONFIG") or os.path.join(REPO, "config", "targets.yaml"),
                 python=sys.executable, report=lambda c, e, m: report(c, e, m))
    return di.apply(r, ctx)

def _intake_locks():
    """factory/s0/intake_locks.py from the deployed checkout (one owner of the file formats)."""
    if REPO not in sys.path:
        sys.path.insert(0, REPO)
    from factory.s0 import intake_locks
    return intake_locks

def validate_answer_locks(r):
    card = str(r.get("card", ""))
    if not CARD_RE.fullmatch(card) or not os.path.isfile(os.path.join(T, f"{card}.md")):
        return f"unknown card {card!r}"
    ans = r.get("answers")
    if not isinstance(ans, str) or not ans.strip():
        return "answers must be a non-empty block of numbered answers"
    if "\x00" in ans or len(ans) > MAX_ANSWERS:
        return "answers must not contain NUL or exceed 16 KB"
    note = r.get("note")
    if note is not None and (not isinstance(note, str) or "\x00" in note):
        return "note must be a string"
    il = _intake_locks()
    path = il.locks_path(T, card)
    if os.path.islink(path) or not os.path.isfile(path):
        return f"no open locks list for {card} ({card}.locks-needed.md)"
    items = il.parse_locks_needed(open(path, encoding="utf-8").read())
    if not items:
        return f"no open locks list for {card} ({card}.locks-needed.md)"
    _, err = il.parse_answers(ans, len(items))
    return err

def apply_answer_locks(r):
    src = f"answer_locks from {r.get('from') or 'request'}"
    if r.get("approved_by"):
        src += f", approved by {r['approved_by']}"
    return _intake_locks().apply_answers(r["card"], T, r["answers"], source=src,
                                         note=r.get("note") or "",
                                         hold_backup_dir=os.path.join(T, "hold-backup"))

def validate_fix_round(r):
    """Static checks only.  The round-cap check runs when the request is processed
    (cap_gate), after this pass's raise_cap requests (factory-80 race fix)."""
    card = str(r.get("card", ""))
    if not CARD_RE.fullmatch(card) or not os.path.isfile(os.path.join(T, f"{card}.md")):
        return f"unknown card {card!r}"
    if not isinstance(r.get("round"), int) or isinstance(r.get("round"), bool) or r["round"] < 2:
        return "round must be an int >= 2"
    if r.get("engine", "claude") not in ("claude", "strands", "hermes", "agy"):
        return "engine must be claude|strands|hermes|agy"
    if r.get("reviewer", "claude") not in ("claude", "agy"):
        return "reviewer must be claude|agy"
    a = r.get("after") or {}
    if not isinstance(a, dict) or set(a) - AFTER_KEYS:
        return "after: only pid_file_gone / resolved"
    for c in ([a["resolved"]] if isinstance(a.get("resolved"), str) else a.get("resolved") or []):
        if not os.path.isfile(os.path.join(T, f"{c}.md")):
            return f"after.resolved: unknown card {c}"
    if card_cap(card) is None:
        return "task has no 'Round cap: N' (fail closed)"
    return ""

def validate_create_card(r):
    card = str(r.get("card", ""))
    if not CARD_RE.fullmatch(card):
        return f"bad card name {card!r}"
    body = r.get("body")
    if not isinstance(body, str) or not body.strip():
        return "body must be a non-empty string"
    if "\x00" in body:
        return "body must not contain NUL"
    if not re.search(r"(?<!plan )Round cap:\s*\d+", body):
        return "body must contain 'Round cap: N' (fail closed)"
    if r.get("release") not in (None, True, False):
        return "release must be a boolean"
    dest = os.path.join(T, f"{card}.md")
    if os.path.isfile(dest):
        return f"card already exists: {card}.md"
    return ""

def validate_release(r):
    cards = card_list(r)
    if not cards:
        return "release/unhold needs card or cards"
    for c in cards:
        if not CARD_RE.fullmatch(c):
            return f"bad card name {c!r}"
        if not os.path.isfile(os.path.join(T, f"{c}.md")):
            return f"unknown card {c!r}"
    return ""

def blocked_now(r):
    card, n = r["card"], r["round"]
    if kill_switch_on():
        return "kill switch on"
    if os.path.exists(os.path.join(T, f"{card}.hold")):
        return "card is held (.hold)"
    a = r.get("after") or {}
    if a.get("pid_file_gone") and pidfile_alive(a["pid_file_gone"]):
        return f"waiting for {a['pid_file_gone']} to finish"
    for c in ([a["resolved"]] if isinstance(a.get("resolved"), str) else a.get("resolved") or []):
        if not resolved(c):
            return f"waiting for {c} to merge or be held"
    prev = status(card, n - 1)
    if not prev or prev.startswith("running"):
        return f"r{n-1} not finished"
    return busy_reason()

def finish(path, dest, extra):
    base = os.path.basename(path)
    target = os.path.join(RQ, dest, base)
    k = 1
    while os.path.exists(target):
        target = os.path.join(RQ, dest, f"{base}.{k}"); k += 1
    shutil.move(path, target)
    if extra:
        open(target + ".result", "w").write(extra + "\n")

def unhold_card(card):
    src = os.path.join(T, f"{card}.hold")
    if not os.path.exists(src):
        return f"{card}: no .hold (already released)"
    bakdir = os.path.join(T, "hold-backup")
    os.makedirs(bakdir, exist_ok=True)
    dest = os.path.join(bakdir, f"{card}.hold.{time.strftime('%Y%m%d-%H%M%S')}")
    k = 1
    while os.path.exists(dest):
        dest = f"{dest}.{k}"; k += 1
    shutil.move(src, dest)
    return f"{card}: moved .hold to {dest}"


def validate_raise_cap(r):
    card = str(r.get("card", ""))
    path = os.path.join(T, f"{card}.md")
    if not CARD_RE.fullmatch(card) or not os.path.isfile(path):
        return f"unknown card {card!r}"
    for k in ("from_cap", "to_cap"):
        if not isinstance(r.get(k), int) or isinstance(r.get(k), bool):
            return "from_cap and to_cap must be ints"
    if r["from_cap"] < 1 or r["to_cap"] < 1:
        return "caps must be >= 1"
    if r["to_cap"] != r["from_cap"] + 1:
        return "raise_cap allows exactly +1 (one more round)"
    cur = card_cap(card)
    if cur is None:
        return "task has no 'Round cap: N' (fail closed)"
    if cur != r["from_cap"] and cur != r["to_cap"]:
        return f"task cap is {cur}, not from_cap {r['from_cap']}"
    return ""

def _backup_task(card):
    path = os.path.join(T, f"{card}.md")
    bakdir = os.path.join(H, "backups")
    os.makedirs(bakdir, exist_ok=True)
    bak = os.path.join(bakdir, f"{card}.md.bak-{time.strftime('%Y%m%d-%H%M%S')}")
    dest, k = bak, 1
    while os.path.exists(dest):
        dest = f"{bak}.{k}"; k += 1
    shutil.copy2(path, dest)
    return dest

def apply_raise_cap(r, heading="Cap raise"):
    card = r["card"]
    path = os.path.join(T, f"{card}.md")
    body = open(path, encoding="utf-8").read()
    if card_cap(card) == r["to_cap"]:
        return f"{card} cap is already {r['to_cap']}; nothing to do"
    dest = _backup_task(card)
    new_body, n = re.subn(r"(?<!plan )Round cap:\s*\d+", f"Round cap: {r['to_cap']}", body, count=1)
    if n != 1:
        raise RuntimeError("failed to rewrite Round cap")
    new_body = _raise_plan_cap(new_body, r["to_cap"])
    note = r.get("note")
    if isinstance(note, str) and note.strip():
        stamp = time.strftime("%F %T %Z")
        new_body = new_body.rstrip() + f"\n\n## {heading} ({stamp})\n\n" + note.strip() + "\n"
    if not new_body.endswith("\n"):
        new_body += "\n"
    part = path + f".{TS}.part"
    with open(part, "w", encoding="utf-8") as f:
        f.write(new_body)
    os.replace(part, path)
    return f"raised {card} cap {r['from_cap']}->{r['to_cap']} (backup {dest})"

def apply_create_card(r):
    card = r["card"]
    body = r["body"]
    if not body.endswith("\n"):
        body += "\n"
    dest = os.path.join(T, f"{card}.md")
    part = dest + f".{TS}.part"
    with open(part, "w", encoding="utf-8") as f:
        f.write(body)
    os.replace(part, dest)
    msgs = [f"created {dest}"]
    if r.get("release") is True:
        msgs.append(unhold_card(card))
    return "; ".join(msgs)

def apply_release(r):
    return "; ".join(unhold_card(c) for c in card_list(r))

# --- factory-80 auto cap raise ---------------------------------------------------------------

def _read(path, limit=256 * 1024):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read(limit)
    except Exception:
        return ""

def _header(body):
    """Title line plus the header lines before the first '## ' section."""
    return re.split(r"\n## ", body or "", maxsplit=1)[0]

def auto_raise_count(body):
    return (body or "").count(AUTO_HEADING)

def _approval_file(card):
    """handoffs/approvals/<card>* with an approved_by: line and a structured categories: /
    approves: line naming cap_raise or all (same format as factory/queue/dep_audit.has_approval)."""
    adir = os.path.join(H, "handoffs", "approvals")
    try:
        names = sorted(os.listdir(adir))
    except OSError:
        return False
    for name in names:
        if not (name == card or name.startswith(f"{card}.") or name.startswith(f"{card}-")):
            continue
        text = _read(os.path.join(adir, name), 16 * 1024)
        if not re.search(r"^approved_by\s*:\s*\S", text, re.M):
            continue
        cats = set()
        for m in re.finditer(r"^(?:categories|approves)\s*:\s*(.*)$", text, re.M | re.I):
            cats.update(t.lower() for t in re.split(r"[\s,\[\]'\"]+", m.group(1)) if t)
        if cats & {"cap_raise", "all"}:
            return True
    return False

def approval_on_record(card, body, approved_by=None):
    """approved_by on the request, 'Auto cap raise: approved' in the task header, or an
    approvals/ file naming cap_raise."""
    return (bool(str(approved_by or "").strip()) or bool(APPROVED_RE.search(_header(body)))
            or _approval_file(card))

def excluded_reason(card, body):
    """Why the card is never auto-raised without an approval on record ('' = not excluded)."""
    title = (body or "").split("\n", 1)[0]
    m = EXCLUDED_NAME_RE.search(card) or EXCLUDED_NAME_RE.search(title)
    if m:
        return f"{m.group(0).lower()} card"
    m = HUMAN_GATE_RE.search(title) or HUMAN_GATE_RE.search(_header(body))
    if m:
        return f"human gate ({m.group(0)})"
    m = NO_RAISE_RE.search(_header(body))
    if m:
        return f"card says '{m.group(0)}'"
    hold = _read(os.path.join(T, f"{card}.hold"))
    if re.search(r"security", hold, re.I):
        return "security-hold card"
    return ""

def count_findings(text):
    """BLOCKING/MAJOR finding lines in a review (heuristic; lines quoting the rubric are skipped)."""
    return sum(1 for l in (text or "").splitlines() if FINDING_RE.search(l) and not FINDING_SKIP_RE.search(l))

def round_kind(st):
    """changes | broken | approve | running | none | other for a round status line."""
    if not st:
        return "none"
    if st.startswith("running"):
        return "running"
    if "hold=" in st:
        return "other"
    toks = st.split()  # whole tokens only: local_advisory=/agy_advisory= are not the round's verdict (factory-121)
    if any(t.startswith("verdict=CHANGES") for t in toks):
        return "changes"
    if "verdict=APPROVE" in toks:
        return "approve"
    if st.startswith(("failed", "aborted")) or "verdict=none" in toks or "empty round" in st:
        return "broken"
    return "other"

def _review(card, n):
    return _read(os.path.join(J, f"{card}.r{n}.review.md"))

def convergence(card, n):
    """(converging, cur, prev) — BLOCKING/MAJOR count of round n vs the last earlier review."""
    cur = count_findings(_review(card, n))
    for k in range(n - 1, 0, -1):
        txt = _review(card, k)
        if txt:
            prev = count_findings(txt)
            return cur <= prev, cur, prev
    return True, cur, None

def auto_cap_policy(card, approved_by=None, n=None):
    """Decide what Hermes does for a card that has used round n (default: its latest round).

    Returns a dict: decision in raise | hold | refuse | wait | none, plus reason, cap, round."""
    body = task_body(card)
    cap = card_cap(card)
    out = {"card": card, "cap": cap, "round": n, "decision": "none", "reason": "", "auto_raises": 0}
    if body is None or cap is None:
        out.update(decision="refuse", reason="task has no 'Round cap: N' (fail closed)")
        return out
    out["auto_raises"] = auto_raise_count(body)
    if merged(card):
        out["reason"] = "card is merged"
        return out
    if os.path.exists(os.path.join(T, f"{card}.hold")):
        if re.search(r"security", _read(os.path.join(T, f"{card}.hold")), re.I) and not approval_on_record(card, body, approved_by):
            out.update(decision="refuse", reason="security-hold card")
        else:
            out.update(decision="wait", reason="card is held (.hold)")
        return out
    if n is None:
        rs = rounds(card)
        n = rs[-1] if rs else 0
        out["round"] = n
    if n < cap:
        out["reason"] = f"r{n} of cap {cap}: rounds left"
        return out
    st = status(card, n)
    kind = round_kind(st)
    out["kind"] = kind
    if kind in ("none", "running"):
        out.update(decision="wait", reason=f"r{n} not finished")
        return out
    if kind not in ("changes", "broken"):
        out["reason"] = f"r{n} status is not CHANGES REQUESTED or a broken round ({st[:80]})"
        return out
    excl = excluded_reason(card, body)
    if excl and not approval_on_record(card, body, approved_by):
        out.update(decision="refuse", reason=f"{excl}; a cap raise needs an approval on record")
        return out
    if out["auto_raises"] >= AUTO_MAX_RAISES or cap + 1 > AUTO_MAX_CAP:
        out.update(decision="hold", reason=(
            f"auto cap raises used up ({out['auto_raises']} of {AUTO_MAX_RAISES}, cap {cap}, "
            f"max {AUTO_MAX_CAP}) and r{n} is still {kind}"))
        return out
    if kind == "broken":
        out.update(decision="raise", reason=f"r{n} was an empty/broken round ({st[:80]}): mechanical")
        return out
    conv, cur, prev = convergence(card, n)
    mech = MECHANICAL_RE.search(_review(card, n))
    out.update(findings=cur, prev_findings=prev)
    if mech:
        out.update(decision="raise", reason=f"r{n} CHANGES REQUESTED, mechanical failure ({mech.group(0)})")
    elif conv:
        out.update(decision="raise", reason=(
            f"r{n} CHANGES REQUESTED, converging (BLOCKING/MAJOR {cur}"
            + (f" vs {prev} before)" if prev is not None else ", first review)")))
    else:
        out.update(decision="hold", reason=(
            f"r{n} CHANGES REQUESTED and diverging (BLOCKING/MAJOR {cur} vs {prev} before)"))
    return out

def _write_report(card, kind, lines):
    os.makedirs(REPORTS, exist_ok=True)
    p = os.path.join(REPORTS, f"{time.strftime('%Y%m%d-%H%M%S')}-{card}-{kind}.md")
    k = 1
    base = p
    while os.path.exists(p):
        p = f"{base[:-3]}.{k}.md"; k += 1
    with open(p + ".part", "w", encoding="utf-8") as f:
        f.write("\n".join(lines).rstrip() + "\n")
    os.replace(p + ".part", p)
    return p

def _history(card):
    out = []
    for n in rounds(card):
        rv = _review(card, n)
        out.append(f"- r{n}: {status(card, n) or '(no status)'}"
                   + (f" — BLOCKING/MAJOR lines: {count_findings(rv)}" if rv else ""))
    return out or ["- (no rounds)"]

def apply_auto_raise(pol):
    card, cap = pol["card"], pol["cap"]
    n = pol["auto_raises"] + 1
    note = (f"Hermes auto cap raise {n} of {AUTO_MAX_RAISES} (factory-80 policy, the maintainer's standing "
            f"approval 16 Nov 2026 10:17 PM PST): {pol['reason']}.")
    msg = apply_raise_cap({"card": card, "from_cap": cap, "to_cap": cap + 1, "note": note},
                          heading="Auto cap raise")
    rep = _write_report(card, "auto-cap-raise", [
        f"# {card}: auto cap raise {cap} -> {cap + 1}", "",
        f"Time: {time.strftime('%F %T %Z')}", f"Decision: raise ({n} of {AUTO_MAX_RAISES} auto raises; "
        f"max cap {AUTO_MAX_CAP})", f"Reason: {pol['reason']}", f"Result: {msg}", "",
        "## Rounds", *_history(card), "",
        "Rollback: restore the task file from the backup named above.",
    ])
    log(f"auto-cap-raise {card}: {msg}; reason: {pol['reason']}; report {rep}")
    report(card, "auto-fixed", f"Hermes auto-raised round cap {cap}->{cap + 1} ({n}/{AUTO_MAX_RAISES}): "
                               f"{pol['reason']}; report {rep}")
    return f"{msg}; report {rep}"

def apply_auto_hold(pol):
    """Hold the card, write the re-scope report, and only then post blocked: needs the maintainer."""
    card = pol["card"]
    hold = os.path.join(T, f"{card}.hold")
    if not os.path.exists(hold):
        with open(hold, "w", encoding="utf-8") as f:
            f.write(f"held by factory-requests auto cap policy {time.strftime('%F %T %Z')}: {pol['reason']}\n")
    rep = _write_report(card, "rescope", [
        f"# {card}: re-scope needed", "",
        f"Time: {time.strftime('%F %T %Z')}",
        f"Round cap: {pol['cap']} (auto raises used: {pol['auto_raises']} of {AUTO_MAX_RAISES}; max cap {AUTO_MAX_CAP})",
        f"Reason: {pol['reason']}", "",
        "## Rounds", *_history(card), "",
        "## Next step (human decision)",
        "Split or re-scope the card, or approve one more round with a raise_cap request (approved_by set).",
        f"Release with an unhold request once decided (the hold is tasks/{card}.hold).",
    ])
    msg = f"blocked: needs the maintainer — {card} held for re-scope: {pol['reason']}; report {rep}"
    log(f"auto-cap-hold {card}: {pol['reason']}; report {rep}")
    report(card, "blocked", msg)
    return msg

def refuse_msg(pol):
    return (f"blocked: needs the maintainer — {pol['card']} used round cap {pol['cap']} and Hermes will not "
            f"auto-raise it: {pol['reason']}")

def _load_auto_state():
    try:
        d = json.load(open(AUTOF))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}

def _save_auto_state(d):
    tmp = AUTOF + ".tmp"
    json.dump(d, open(tmp, "w"), indent=1, sort_keys=True)
    os.replace(tmp, AUTOF)

def _local_builder():
    """engine flag from FACTORY_REPO (the installed checkout), default hermes."""
    try:
        raw = open(os.path.join(REPO, "config", "factory-flags.yaml"), encoding="utf-8").read()
        data = yaml.safe_load(raw) or {}
        v = str(data.get("engine", "hermes")).strip().lower()
        return v if v in ("hermes", "strands") else "hermes"
    except Exception:
        return "hermes"


def _scan_engine(body):
    m = re.search(r"Engine allowlist:\s*([^.\n]+)", _header(body))
    allowed = [e.strip().lower() for e in m.group(1).split(",")] if m else ["claude"]
    prefer_hermes = _local_builder() == "hermes"
    only_strands = bool(allowed) and all(e == "strands" for e in allowed)
    if prefer_hermes and not only_strands:
        if "claude" in allowed:
            return "claude"
        if "hermes" in allowed or "strands" in allowed:
            return "hermes"  # even if the allowlist omits hermes
        return ""  # paid-only allowlist: do not invent a local engine
    for e in ("claude", "strands"):
        if e in allowed:
            return e
    if "hermes" in allowed:
        return "hermes"
    return ""

def auto_scan(pending_cards, now=None):
    """Find finished cards that used their last round and apply the policy.  Writes a fix_round
    request for every raise (picked up in the same pass).  Returns the new request paths."""
    if os.environ.get("FACTORY_AUTO_CAP_RAISE", "1") == "0" or kill_switch_on():
        return []
    now = now or time.time()
    state = _load_auto_state()
    new, changed = [], False
    for p in sorted(glob.glob(os.path.join(T, "factory-*.md"))):
        card = os.path.basename(p)[:-3]
        if card.endswith((".claude-review", ".locks-needed")):
            continue  # not cards
        if not CARD_RE.fullmatch(card) or card in pending_cards or merged(card):
            continue
        if os.path.exists(os.path.join(T, f"{card}.hold")):
            continue
        rs = rounds(card)
        cap = card_cap(card)
        if not rs or cap is None or rs[-1] < cap:
            continue
        n = rs[-1]
        try:
            if now - os.path.getmtime(os.path.join(J, f"{card}.r{n}.status")) > AUTO_SCAN_MAX_AGE_S:
                continue
        except OSError:
            continue
        key = f"r{n}-cap{cap}"
        if state.get(card, {}).get("key") == key:
            continue
        pol = auto_cap_policy(card, n=n)
        d = pol["decision"]
        if d in ("wait", "none"):
            continue
        if d == "raise":
            engine = _scan_engine(task_body(card))
            if not engine:
                pol.update(decision="refuse", reason="engine allowlist has neither claude, hermes, nor strands")
                d = "refuse"
        if d == "raise":
            try:
                msg = apply_auto_raise(pol)
            except Exception as e:
                log(f"auto-cap-raise {card} failed: {type(e).__name__}")
                continue
            rid = f"auto-cap-{card}-r{n + 1}-{TS}"[:120]
            req = {"id": rid, "action": "fix_round", "card": card, "round": n + 1, "engine": engine,
                   "reviewer": "claude", "from": "hermes-auto-cap",
                   "note": f"Queued by the factory-80 auto cap policy: {pol['reason']}. Address every "
                           f"BLOCKING/MAJOR finding in jobs/{card}.r{n}.review.md (if any)."}
            dest = os.path.join(RQ, f"{rid}.yaml")
            with open(dest + ".part", "w", encoding="utf-8") as f:
                yaml.safe_dump(req, f, sort_keys=False)
            os.replace(dest + ".part", dest)
            new.append(dest)
            print(msg)
        elif d == "hold":
            print(apply_auto_hold(pol))
        else:
            m = refuse_msg(pol)
            log(f"auto-cap-refuse {card}: {pol['reason']}")
            report(card, "blocked", m)
            print(m)
        state[card] = {"key": key, "decision": d, "reason": pol["reason"], "ts": time.strftime("%F %T %Z")}
        changed = True
    if changed:
        _save_auto_state(state)
    return new

def cap_gate(r):
    """factory-80: round-cap check at processing time, after this pass's raise_cap requests.

    Returns (verdict, message, event): verdict ok | waiting | rejected."""
    card, n = r["card"], r["round"]
    cap = card_cap(card)
    if cap is None:
        return "rejected", "task has no 'Round cap: N' (fail closed)", "needs-action"
    if n <= cap:
        return "ok", "", ""
    if n > cap + 1:
        return "rejected", (f"round {n} is more than one past the card's round cap {cap}; file the "
                            f"rounds in order (r{cap + 1} first)"), "needs-action"
    if os.environ.get("FACTORY_AUTO_CAP_RAISE", "1") == "0":
        return "rejected", f"round {n} exceeds the card's round cap {cap} (auto cap raise disabled)", "needs-action"
    pol = auto_cap_policy(card, approved_by=r.get("approved_by"), n=n - 1)
    d = pol["decision"]
    if d == "wait":
        return "waiting", f"round {n} is past cap {cap}; auto cap policy waits: {pol['reason']}", ""
    if d == "raise":
        return "ok", apply_auto_raise(pol), ""
    if d == "hold":
        return "rejected", apply_auto_hold(pol), "blocked"
    if d == "refuse":
        m = refuse_msg(pol)
        log(f"auto-cap-refuse {card}: {pol['reason']}")
        report(card, "blocked", m)
        return "rejected", m, "blocked"
    return "rejected", f"round {n} exceeds the card's round cap {cap}: {pol['reason']}", "needs-action"

def write_round_note(r, card, n):
    """Hand a fix_round request's note to the engine: factory-job.sh adds jobs/<card>.r<n>.note to the
    round prompt. Before this the note was only logged, so a "rebase onto main" request never reached the
    coder. An existing note (e.g. a card-sync conflict note) is kept and the request note is appended."""
    note = str(r.get("note") or "").strip()
    if not note:
        return None
    line = f"REQUEST NOTE (from {r.get('from') or 'request'}): {note}"
    path = os.path.join(J, f"{card}.r{n}.note")
    try:
        existing = open(path, encoding="utf-8").read() if os.path.exists(path) else ""
        if line in existing.splitlines():
            return path
        with open(path, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError as e:
        log(f"round note for {card} r{n} not written: {type(e).__name__}")
        return None
    return path

def launch_fix_round(r, name):
    card, n = r["card"], r["round"]
    if status(card, n) or os.path.exists(os.path.join(J, f"{card}.merged")):
        return "processed", f"r{n} already started or card merged; nothing to do", False
    why = blocked_now(r)
    if why:
        return "waiting", why, False
    rid = re.sub(r"[^A-Za-z0-9_.-]", "-", str(r.get("id") or name.rsplit(".", 1)[0]))[:60]
    write_round_note(r, card, n)
    fl = os.path.join(T, f"{card}.failed")
    moved = ""
    if os.path.exists(fl):
        moved = f"{fl}.cleared-by-request-{rid}-{TS}"
        shutil.move(fl, moved)
    rc = subprocess.run([os.path.join(H, "bin", "factory-detach.sh"), f"req-{rid}",
                         os.path.join(H, "bin", "factory-runners", "req-fix-round.sh"),
                         card, r.get("engine", "claude"), str(n), r.get("reviewer", "claude")],
                        capture_output=True, text=True).returncode
    if rc != 0:
        if moved:
            shutil.move(moved, fl)
        return "waiting", f"launch failed rc={rc}; will retry", False
    msg = f"started {card} r{n} engine={r.get('engine','claude')} (detached req-{rid}; log jobs/req-{rid}.detached.log)"
    return "processed", msg, True

def _peek_card(path):
    try:
        if os.path.islink(path) or os.path.getsize(path) > MAX_BYTES:
            return None
        r = yaml.safe_load(open(path, encoding="utf-8"))
        return str(r.get("card")) if isinstance(r, dict) and r.get("card") else None
    except Exception:
        return None

def _request_paths():
    return sorted(glob.glob(os.path.join(RQ, "*.yaml")) + glob.glob(os.path.join(RQ, "*.yml")))

def main():
    _init_paths()
    pending_cards = {c for c in map(_peek_card, _request_paths()) if c}
    try:
        auto_scan(pending_cards)
    except Exception as e:
        log(f"auto-scan error: {type(e).__name__}: {e}")
    loaded = []
    for path in _request_paths():
        name = os.path.basename(path)
        try:
            if os.path.islink(path) or os.path.getsize(path) > MAX_BYTES:
                raise ValueError("symlink or too large")
            r = yaml.safe_load(open(path, encoding="utf-8"))
            err = validate(r)
        except Exception as e:
            r, err = None, f"invalid yaml: {type(e).__name__}"
        loaded.append((path, name, r, err))
    # factory-80 race fix: rejects first, then raise_cap, then create/release, then fix_round.
    loaded.sort(key=lambda x: (-1 if x[3] else ORDER.get(x[2]["action"], 9), x[1]))
    waiting = {}
    launched = False
    for path, name, r, err in loaded:
        if err:
            finish(path, "rejected", err); log(f"rejected {name}: {err}"); print(f"rejected {name}: {err}")
            report((r or {}).get("card", "factory-requests") if isinstance(r, dict) else "factory-requests",
                   "needs-action", f"Hermes request {name} rejected: {err}")
            continue
        action = r["action"]
        if action == "create_card":
            try:
                msg = apply_create_card(r)
            except Exception as e:
                finish(path, "rejected", f"write failed: {type(e).__name__}")
                log(f"rejected {name}: write failed {type(e).__name__}")
                print(f"rejected {name}: write failed")
                continue
            finish(path, "processed", msg); log(f"accepted {name}: {msg}"); print(msg)
            report(r["card"], "queued", f"Hermes request {name}: {msg}")
            continue
        if action in ("release", "unhold"):
            msg = apply_release(r)
            finish(path, "processed", msg); log(f"accepted {name}: {msg}"); print(msg)
            cards = card_list(r)
            report(cards[0] if cards else "factory-requests", "queued", f"Hermes request {name}: {msg}")
            continue
        if action == "answer_locks":
            try:
                msg = apply_answer_locks(r)
            except Exception as e:
                finish(path, "rejected", f"answer_locks failed: {type(e).__name__}: {e}"[:300])
                log(f"rejected {name}: answer_locks failed {type(e).__name__}")
                print(f"rejected {name}: answer_locks failed")
                continue
            finish(path, "processed", msg); log(f"accepted {name}: {msg}"); print(msg)
            report(r["card"], "queued", f"Hermes request {name}: {msg}")
            continue
        if action == "deps_install":
            if merged(r["card"]):
                msg = "card is merged; nothing to do"
                finish(path, "rejected", msg); log(f"rejected {name}: {msg}"); print(f"rejected {name}: {msg}")
                continue
            why = deps_install_blocked(r)
            if why:
                waiting[name] = why
                continue
            try:
                msg = apply_deps_install(r)
            except Exception as e:
                why = str(e) if type(e).__name__ == "Rejected" else f"deps_install failed: {type(e).__name__}"
                why = why[:300]
                finish(path, "rejected", why); log(f"rejected {name}: {why}"); print(f"rejected {name}: {why}")
                report(r["card"], "needs-action", f"Hermes request {name} rejected: {why}")
                continue
            finish(path, "processed", msg); log(f"accepted {name}: {msg}"); print(msg)
            report(r["card"], "queued", f"Hermes request {name}: {msg}")
            continue
        if action == "raise_cap":
            try:
                msg = apply_raise_cap(r)
            except Exception as e:
                finish(path, "rejected", f"write failed: {type(e).__name__}")
                log(f"rejected {name}: write failed {type(e).__name__}")
                print(f"rejected {name}: write failed")
                continue
            finish(path, "processed", msg); log(f"accepted {name}: {msg}"); print(msg)
            report(r["card"], "queued", f"Hermes request {name}: {msg}")
            continue
        # fix_round
        if launched:
            continue
        if status(r["card"], r["round"]) or merged(r["card"]):
            msg = f"r{r['round']} already started or card merged; nothing to do"
            finish(path, "processed", msg); log(f"processed {name}: {msg}")
            continue
        verdict, cmsg, ev = cap_gate(r)
        if verdict == "waiting":
            waiting[name] = cmsg
            continue
        if verdict == "rejected":
            finish(path, "rejected", cmsg); log(f"rejected {name}: {cmsg}"); print(f"rejected {name}: {cmsg}")
            if ev == "needs-action":
                report(r["card"], ev, f"Hermes request {name} rejected: {cmsg}")
            continue  # blocked events were already posted by the auto cap policy
        if cmsg:
            print(cmsg)
        dest, msg, did = launch_fix_round(r, name)
        if dest == "waiting":
            waiting[name] = msg
            log(f"waiting {name}: {msg}") if msg.startswith("launch failed") else None
            continue
        finish(path, "processed", msg); log(f"{'accepted' if did else 'processed'} {name}: {msg}")
        if did:
            print(msg)
            report(r["card"], "started", f"Hermes request {name}: {msg}")
            launched = True
    tmp = WAITF + ".tmp"; json.dump(waiting, open(tmp, "w"), indent=1, sort_keys=True); os.replace(tmp, WAITF)

if __name__ == "__main__":
    main()
