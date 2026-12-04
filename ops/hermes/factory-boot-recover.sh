#!/bin/bash
# factory-boot-recover.sh — after a reboot/crash, find rounds whose status still says `running` but whose
# factory-job.sh process is gone; mark them interrupted and relaunch that same round once via new-round.sh.
# Usage: factory-boot-recover.sh [--dry-run]     (run at login by LaunchAgent com.example.factory-boot-recover)
# Rules: never deletes or kills anything; status files are rewritten with the original content kept (prefixed
# `was:`) and a line is appended to the round log + jobs/boot-recover.log. A round is relaunched at most once
# (jobs/<card>.r<N>.boot-recovered marker). Cards with a .hold/.done marker, a SUPERSEDED/HOLD spec header, or a
# held mirror state are marked but not relaunched. At most one relaunch per run, and none while any local agent
# (factory-job.sh / strands_session.py / hermes chat) runs or another card's fj- cron is active (fails closed).
# Stale = no matching process AND (status older than boot time OR log idle >= BOOT_RECOVER_STALE_MIN, default 20).
# Test/ops overrides: FACTORY_JOBS_DIR FACTORY_TASKS_DIR NEW_ROUND HERMES_BIN BOOT_RECOVER_PS BOOT_TIME FACTORY_REPORT
# FACTORY_PYTHON / GARVIS_VENV_PYTHON choose the interpreter (ops/lib/toolchain.sh).
# User bins first, then the caller PATH. Do not put /usr/bin ahead of that PATH:
# without the Command Line Tools, /usr/bin/python3 is a shim that fails and would
# hide a standalone python3. An empty PATH still gets the system directories so
# ps and sysctl resolve; factory_python skips a python3 that does not run.
if [ -n "${PATH:-}" ]; then
  export PATH="$HOME/.local/bin:/opt/homebrew/bin:$PATH"
else
  export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"
fi
_d="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
for _c in "$_d/../lib/toolchain.sh" "$_d/lib/toolchain.sh" "$_d/../ops/lib/toolchain.sh" \
  "${HOME:-}/.hermes/lib/toolchain.sh" "${HOME:-}/code/local-llm-software-factory/ops/lib/toolchain.sh"; do
  [ -f "$_c" ] && . "$_c" && break
done
# factory-116: Hermes CLI resolver (resolve_hermes_bin); same search places as toolchain.sh. Optional here:
# without it HERMES_BIN falls back to `hermes` on PATH below.
for _c in "$_d/../lib/hermes_find.sh" "$_d/lib/hermes_find.sh" "$_d/../ops/lib/hermes_find.sh" \
  "${HOME:-}/.hermes/lib/hermes_find.sh" "${HOME:-}/code/local-llm-software-factory/ops/lib/hermes_find.sh"; do
  [ -f "$_c" ] && . "$_c" && break
done
unset _d _c
if [ -z "${_FACTORY_TOOLCHAIN_LOADED:-}" ]; then
  echo "boot-recover: toolchain.sh not found" >&2
  exit 1
fi
DRY=0
for a in "$@"; do
  case "$a" in
    --dry-run) DRY=1 ;;
    -h|--help) sed -n 2,11p "$0"; exit 0 ;;
    *) echo "Unknown option: $a" >&2; exit 2 ;;
  esac
done
J="${FACTORY_JOBS_DIR:-$HOME/.hermes/handoffs/jobs}"
[ -d "$J" ] || { echo "boot-recover: no jobs dir $J; nothing to do"; exit 0; }
if [ "$DRY" -eq 0 ]; then
  LOCK="$J/boot-recover.lock"
  if ! mkdir "$LOCK.d" 2>/dev/null; then
    [ -n "$(find "$LOCK.d" -maxdepth 0 -mmin +10 2>/dev/null)" ] && rmdir "$LOCK.d" 2>/dev/null && mkdir "$LOCK.d" 2>/dev/null || { echo "boot-recover: another run holds the lock"; exit 0; }
  fi
  trap 'rmdir "$LOCK.d" 2>/dev/null' EXIT
fi
if [ -z "${HERMES_BIN:-}" ]; then
  # factory-116: all known upstream layouts (ops/lib/hermes_find.sh); bare `hermes` if none answers.
  HERMES_BIN="$(resolve_hermes_bin 2>/dev/null)" || HERMES_BIN="hermes"
fi
export DRY J HERMES_BIN
export NEW_ROUND="${NEW_ROUND:-$(cd "$(dirname "$0")" && pwd)/new-round.sh}"
export FACTORY_REPORT="${FACTORY_REPORT:-$HOME/.hermes/bin/factory-report.sh}"
export T="${FACTORY_TASKS_DIR:-$HOME/.hermes/handoffs/tasks}"
PY="$(factory_python)" || { echo "boot-recover: no usable python3 (set FACTORY_PYTHON or GARVIS_VENV_PYTHON)" >&2; exit 1; }
"$PY" - <<'PY'
import glob, json, os, re, shlex, subprocess, sys, time
J, T, DRY = os.environ["J"], os.environ["T"], os.environ["DRY"] == "1"
NEW_ROUND, HERMES, REPORT = os.environ["NEW_ROUND"], os.environ["HERMES_BIN"], os.environ["FACTORY_REPORT"]
STALE_S = float(os.environ.get("BOOT_RECOVER_STALE_MIN", "20")) * 60
MAX_AGE_S = float(os.environ.get("BOOT_RECOVER_MAX_AGE_H", "48")) * 3600
NOW = time.time(); TS = time.strftime("%F %T")
LEDGER = os.path.join(J, "boot-recover.log")

def say(msg):
    print(("[dry-run] " if DRY else "") + msg)
    if not DRY:
        with open(LEDGER, "a") as f: f.write(f"{TS} {msg}\n")

def boot_time():
    if os.environ.get("BOOT_TIME"): return float(os.environ["BOOT_TIME"])
    try:
        out = subprocess.run(["sysctl", "-n", "kern.boottime"], capture_output=True, text=True, timeout=10).stdout
        return float(re.search(r"sec = (\d+)", out).group(1))
    except Exception:
        return 0.0  # unknown: rely on the idle check only

def processes():
    """Command lines of all processes, or None if they cannot be listed (callers fail closed)."""
    cmd = shlex.split(os.environ["BOOT_RECOVER_PS"]) if os.environ.get("BOOT_RECOVER_PS") else ["ps", "-axo", "command="]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
    except Exception:
        return None
    return r.stdout.splitlines() if r.returncode == 0 else None

def active_crons():
    """Names of active Hermes cron jobs, or None on error (fail closed)."""
    try:
        r = subprocess.run([HERMES, "cron", "list"], capture_output=True, text=True, timeout=60)
    except Exception:
        return None
    if r.returncode != 0: return None
    names, active = [], False
    for raw in r.stdout.splitlines():
        s = raw.strip()
        m = re.match(r"^[0-9a-f]+\s+\[(.*?)\]", s, re.I)
        if m:
            st = m.group(1).lower(); active = "active" in st and "inactive" not in st; continue
        m = re.match(r"^Name:\s*(\S+)", s, re.I)
        if m and active: names.append(m.group(1))
    return names

def job_alive(procs, card, rnd):
    if any(f"factory-wt/{card}" in line for line in procs): return True  # orphaned engine still in the worktree
    for line in procs:
        if "factory-job.sh" not in line: continue
        toks = line.split()
        i = next((k for k, t in enumerate(toks) if t.endswith("factory-job.sh")), None)
        if i is not None and toks[i + 1:i + 2] == [card] and (len(toks) <= i + 3 or toks[i + 3] == str(rnd)):
            return True
    return False

def local_agent_running(procs):
    pat = re.compile(r"factory-job\.sh|strands_session\.py|hermes chat")
    return any(pat.search(l) and "factory-boot-recover" not in l for l in procs)

def held(card):
    if any(os.path.exists(os.path.join(T, f"{card}{ext}")) for ext in (".hold", ".done")): return True
    if os.path.exists(os.path.join(J, f"{card}.merged")): return True
    try:
        if re.match(r"#\s*(SUPERSEDED|HOLD)", open(os.path.join(T, f"{card}.md")).readline(), re.I): return True
    except Exception:
        pass
    try:
        st = json.load(open(os.path.join(J, "kanban-sync-state.json"))).get(card, {})
        if st.get("key") == "held": return True
    except Exception:
        pass
    return False

def round_info(card, rnd):
    eng = mode = rev = None
    try:
        for m in re.finditer(r"card=(\S+) engine=(\w+) round=(\d+) mode=([\w-]+)", open(os.path.join(J, f"{card}.r{rnd}.log"), errors="ignore").read()):
            if m.group(1) == card and m.group(3) == str(rnd): eng, mode = m.group(2), m.group(4)
    except Exception:
        pass
    if eng:
        try:
            m = re.search(r"FACTORY_REVIEWER=(\w+)", open(os.path.expanduser(f"~/.hermes/scripts/fj-{card}-{eng}-r{rnd}.sh")).read())
            rev = m.group(1) if m else None
        except Exception:
            pass
    return eng, mode, rev

def report(card, msg):
    if DRY or not os.access(REPORT, os.X_OK): return
    try: subprocess.run([REPORT, card, "needs-action", msg], capture_output=True, timeout=60)
    except Exception: pass

procs = processes()
if procs is None:
    print("boot-recover: cannot list processes; doing nothing (fail closed)"); sys.exit(0)
BOOT = boot_time()
rounds = {}
for f in glob.glob(os.path.join(J, "*.r*.status")):
    m = re.fullmatch(r"(.+)\.r(\d+)\.status", os.path.basename(f))
    if m and int(m.group(2)) >= rounds.get(m.group(1), (0, ""))[0]: rounds[m.group(1)] = (int(m.group(2)), f)

candidates = []  # (card, round, status_path) needing relaunch, oldest first
for card in sorted(rounds):
    rnd, sf = rounds[card]
    try: content = open(sf).read()
    except Exception: continue
    first = content.split("\n", 1)[0].strip()
    marker = os.path.join(J, f"{card}.r{rnd}.boot-recovered")
    if first.startswith(("running", "failed engine=")):  # factory-43a: mid-round engine-failure mark
        if job_alive(procs, card, rnd): continue  # live round: never touched
        log = os.path.join(J, f"{card}.r{rnd}.log")
        last = max(os.path.getmtime(p) for p in (sf, log) if os.path.exists(p))
        if not (last < BOOT or NOW - last >= STALE_S): continue  # maybe just starting; leave it
        why = "status predates boot" if last < BOOT else f"idle {int((NOW - last) / 60)}m, no process"
        if not DRY:
            body = "".join(f"was: {l}\n" for l in content.rstrip("\n").split("\n"))
            tmp = sf + ".tmp"
            with open(tmp, "w") as fh: fh.write(f"interrupted boot-recover {TS} ({why})\n{body}")
            os.replace(tmp, sf)
            with open(log, "a") as fh: fh.write(f"BOOT-RECOVER: round marked interrupted ({why}) {TS}\n")
        say(f"{card} r{rnd}: marked interrupted ({why})")
    elif first.startswith("interrupted boot-recover"):
        last = os.path.getmtime(sf)  # marked earlier, relaunch was deferred
    else:
        continue
    if os.path.exists(marker): continue  # relaunched once already
    if held(card):
        say(f"{card} r{rnd}: held card; not relaunched"); continue
    if NOW - last > MAX_AGE_S:
        say(f"{card} r{rnd}: last activity older than {int(MAX_AGE_S / 3600)}h; not relaunched"); continue
    candidates.append((card, rnd, sf))

if not candidates: sys.exit(0)
crons = active_crons()
agent = local_agent_running(procs)
for i, (card, rnd, sf) in enumerate(candidates):
    others = [c for c in crons or [] if c.startswith("fj-") and not c.startswith(f"fj-{card}-")]
    why = ("one relaunch per run (one local agent at a time)" if i > 0 else
           "cannot read hermes cron list" if crons is None else
           f"active cron {others[0]}" if others else
           "a local agent is running" if agent else None)
    if why:
        say(f"{card} r{rnd}: relaunch deferred ({why}); rerun factory-boot-recover.sh later"); continue
    eng, mode, rev = round_info(card, rnd)
    if not eng:
        say(f"{card} r{rnd}: engine unknown (no log header); not relaunched")
        report(card, f"r{rnd} interrupted by reboot/crash; engine unknown, relaunch by hand"); continue
    cmd = [NEW_ROUND, card, eng, str(rnd)] + (["--reviewer", rev] if rev in ("agy", "claude") else []) + (["--review-only"] if mode == "review-only" else [])
    if DRY:
        say(f"{card} r{rnd}: would relaunch: {' '.join(cmd)}"); continue
    with open(os.path.join(J, f"{card}.r{rnd}.boot-recovered"), "w") as fh: fh.write(f"{TS} {' '.join(cmd)}\n")
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=120); rc, err = r.returncode, (r.stderr or r.stdout).strip()[-300:]
    except Exception as e:
        rc, err = -1, str(e)[:300]
    with open(os.path.join(J, f"{card}.r{rnd}.boot-recovered"), "a") as fh: fh.write(f"rc={rc}\n")
    if rc == 0:
        say(f"{card} r{rnd}: relaunched via new-round.sh (engine={eng})")
    else:
        say(f"{card} r{rnd}: relaunch FAILED rc={rc}: {err}")
        report(card, f"r{rnd} interrupted by reboot/crash; boot-recover relaunch failed rc={rc} (see jobs/boot-recover.log)")
PY
