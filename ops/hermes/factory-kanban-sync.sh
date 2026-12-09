#!/bin/bash
# MAINTAINED copy of factory-kanban-sync.sh (factory-75). The retired mirror at
# ops/hermes/retired/factory-kanban-sync.sh is the factory-61 variant — not installed,
# not called by factory-report.sh. This maintained copy is the source of truth.
#
# Hermes Kanban is now the control plane: the orchestrator tick claims cards and
# factory-job.sh heartbeats / requests review / blocks; this one-way mirror (building->ready)
# would clobber a live claim. It refuses to run while the kanban_claim_lane flag is on,
# so it can never fight the claim lane.
#
# backup() (factory-75): each attempt opens the source with mode=ro and, if that raises
# sqlite3.OperationalError, falls back in the same attempt to a normal
# sqlite3.connect(DB, timeout=30). Up to 5 attempts, backoff 0.5s/1s/2s/4s between them.
# Every failure logs type + str(e) + a short traceback to kanban-sync.log and unlinks the
# 0-byte/partial dest. A copy without a tasks table is a schema problem: logged, not retried.
# No backup -> no writes.
#
# Install path (single source): while kanban_claim_lane is off, factory-report.sh copies
# ${FACTORY_REPO:-~/code/local-llm-software-factory}/ops/hermes/factory-kanban-sync.sh over
# ~/.hermes/bin/factory-kanban-sync.sh whenever they differ, then runs it. ops/install.sh and
# Ansible deliberately do not install it. So after merge, the next report (with the factory
# checkout on main) replaces any host emergency patch; no manual cp is needed.
export PATH="$HOME/.local/bin:/opt/homebrew/bin:$PATH"
# factory-75: check kanban_claim_lane at the shell level (same as retired copy).
# Only factory-report.sh calls this script; it checks the flag before calling.
# This guard is a safety net for any direct invocation.
_flags="${FACTORY_FLAGS:-${HOME:-}/code/local-llm-software-factory/config/factory-flags.yaml}"
if grep -qE '^kanban_claim_lane:[[:space:]]*on([[:space:]]|$)' "$_flags" 2>/dev/null; then
  echo "factory-kanban-sync.sh: kanban_claim_lane is on; not mirroring" >&2
  exit 0
fi
unset _flags
# Python/Git resolution: ops/lib/toolchain.sh (FACTORY_PYTHON, GARVIS_VENV_PYTHON, FACTORY_GIT).
_d="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
for _c in "$_d/../lib/toolchain.sh" "$_d/../../lib/toolchain.sh" "$_d/lib/toolchain.sh" "$_d/../ops/lib/toolchain.sh" \
  "${HOME:-}/.hermes/lib/toolchain.sh" "${HOME:-}/code/local-llm-software-factory/ops/lib/toolchain.sh"; do
  [ -f "$_c" ] && . "$_c" && break
done
unset _d _c
if [ -z "${_FACTORY_TOOLCHAIN_LOADED:-}" ]; then
  echo "$0: toolchain.sh not found" >&2
  exit 1
fi
if _g="$(factory_git)"; then export FACTORY_GIT="$_g"; fi
PY="$(factory_python)" || { echo "kanban-sync: no usable python3 (set FACTORY_PYTHON or GARVIS_VENV_PYTHON)" >&2; exit 1; }
LOCK="$HOME/.hermes/handoffs/jobs/kanban-sync.lock"
mkdir -p "$HOME/.hermes/handoffs/jobs"
if ! mkdir "$LOCK.d" 2>/dev/null; then
  [ -n "$(find "$LOCK.d" -maxdepth 0 -mmin +10 2>/dev/null)" ] && rmdir "$LOCK.d" 2>/dev/null && mkdir "$LOCK.d" 2>/dev/null || exit 0
fi
trap 'rmdir "$LOCK.d" 2>/dev/null' EXIT
"$PY" - "$@" <<'PY'
import json, os, re, subprocess, glob, time, sqlite3, sys, traceback, shutil
GIT=os.environ.get("FACTORY_GIT") or "git"
H=os.path.expanduser("~"); T=f"{H}/.hermes/handoffs/tasks"; J=f"{H}/.hermes/handoffs/jobs"
R=os.environ.get("FACTORY_REPO") or f"{H}/code/local-llm-software-factory"
BOARD=os.environ.get("FACTORY_KANBAN_BOARD") or "software-factory"; ASSIGNEE="factory-mirror"
STATE=f"{J}/kanban-sync-state.json"; REPO_URL="https://github.com/jaingxyz/local-llm-software-factory"
for _root in (os.environ.get("FACTORY_REPO"), R, *(os.environ.get("PYTHONPATH") or "").split(os.pathsep)):
    if _root and os.path.isdir(os.path.join(_root, "factory", "kanban")) and _root not in sys.path:
        sys.path.insert(0, _root)
        break
from factory.kanban.card_text import (
    card_body, card_id_from_task, display_title, heading_and_summary,
    index_by_card_id, is_lineage_board, plain_status, pr_url, repo_url_from_task,
)
DB=os.environ.get("FACTORY_KANBAN_DB") or f"{H}/.hermes/kanban/boards/{BOARD}/kanban.db"
BK=f"{H}/factory-backups/kanban-sync"; KEEP=48; _backed=[]
LOGFILE=f"{J}/kanban-sync.log"
def _log(msg):
    """Append a line to kanban-sync.log (non-blocking, best-effort)."""
    try:
        os.makedirs(os.path.dirname(LOGFILE), exist_ok=True)
        with open(LOGFILE, "a") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")
    except Exception:
        pass  # logging failure must never stop the sync
class _BackupFatal(Exception):
    """Non-retryable backup failure (e.g. the copy lacks the tasks table: bad schema, not a lock)."""
def _short_tb():
    return traceback.format_exc(limit=-3).rstrip()  # header + innermost 3 frames + exception line
def _unlink_dst(dst):
    try:
        if os.path.exists(dst): os.unlink(dst)  # 0-byte or partial copy; never leave it behind
    except Exception:
        pass
def _copy_once(dst, readonly):
    """One backup copy from DB into dst; read-only URI open or a normal timeout connection."""
    src = out = verify = None
    try:
        if readonly:
            src = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=30)
        else:
            src = sqlite3.connect(DB, timeout=30)
        out = sqlite3.connect(dst)
        with out:
            src.backup(out)
        out.close(); out = None
        if os.path.getsize(dst) == 0:
            raise sqlite3.OperationalError("backup produced 0-byte file")
        verify = sqlite3.connect(f"file:{dst}?mode=ro", uri=True)
        try:
            verify.execute("SELECT count(*) FROM tasks").fetchone()
        except sqlite3.OperationalError as e:
            if "no such table" in str(e):
                raise _BackupFatal(f"backup copy has no tasks table ({e}); schema problem, not retrying") from e
            raise
    finally:
        for c in (verify, out, src):
            if c is not None:
                try: c.close()
                except Exception: pass
BACKUP_ATTEMPTS = 5
def backup():
    """Copy the board DB once per run before the first write; exit (no writes) if that fails.

    Each attempt opens the source read-only (file:...?mode=ro); if that raises
    sqlite3.OperationalError it falls back, in the same attempt, to a normal
    sqlite3.connect(DB, timeout=30). Up to BACKUP_ATTEMPTS attempts with exponential
    backoff (0.5s, 1s, 2s, 4s). Every failure logs type, str(e) and a short traceback to
    kanban-sync.log and unlinks the (0-byte/partial) dest. A missing tasks table in the copy
    is a schema problem and is not retried. No backup -> no writes (sys.exit(0)).
    """
    if _backed or not os.path.exists(DB):
        return
    os.makedirs(BK, exist_ok=True)
    dst = f"{BK}/kanban.db.{time.strftime('%Y%m%d-%H%M%S')}.{os.getpid()}.bak"
    backoff = 0.5
    for attempt in range(1, BACKUP_ATTEMPTS + 1):
        for readonly in (True, False):
            mode = "mode=ro" if readonly else "normal connection"
            try:
                _copy_once(dst, readonly)
            except sqlite3.OperationalError as e:
                _log(f"kanban db backup attempt {attempt}/{BACKUP_ATTEMPTS} ({mode}) failed: "
                     f"{type(e).__name__}: {e}\n{_short_tb()}")
                _unlink_dst(dst)
                continue  # mode=ro failed -> fall back to a normal connection; normal failed -> back off
            except Exception as e:
                _log(f"kanban db backup failed ({mode}), not retrying; not writing: "
                     f"{type(e).__name__}: {e}\n{_short_tb()}")
                _unlink_dst(dst)
                sys.exit(0)
            if attempt > 1 or not readonly:
                _log(f"kanban db backup ok on attempt {attempt}/{BACKUP_ATTEMPTS} ({mode}): {dst}")
            for old in sorted(glob.glob(f"{BK}/kanban.db.*.bak"))[:-KEEP]:
                os.remove(old)  # only our own backups
            _backed.append(dst)
            return
        if attempt < BACKUP_ATTEMPTS:
            time.sleep(backoff)
            backoff *= 2
    _log(f"kanban db backup failed after {BACKUP_ATTEMPTS} attempts; not writing")
    sys.exit(0)
def hk(*a):
    if a[0] not in ("show","list"): backup()
    return subprocess.run(["hermes","kanban","--board",BOARD,*a],capture_output=True,text=True,timeout=60)
def render(c,key,desc):
    md=""
    try: md=open(f"{T}/{c}.md",errors="ignore").read()
    except Exception: pass
    _,summary=heading_and_summary(md)
    url=pr_url(repo_url_from_task(md, REPO_URL), merged.get(c), desc)
    title=display_title(c, md)
    body=card_body(c, status_line=plain_status(key, desc), summary=summary, pr=url)
    return title, body
def list_board_slugs():
    r=subprocess.run(["hermes","kanban","boards","list","--json"],capture_output=True,text=True,timeout=60)
    try:
        data=json.loads(r.stdout or "null")
        slugs=[]
        if isinstance(data, list):
            for item in data:
                if isinstance(item, str): slugs.append(item)
                elif isinstance(item, dict):
                    slugs.append(item.get("slug") or item.get("id") or item.get("name"))
        elif isinstance(data, dict):
            for item in data.get("boards") or data.get("items") or []:
                if isinstance(item, dict):
                    slugs.append(item.get("slug") or item.get("id") or item.get("name"))
        slugs=[s for s in slugs if s]
        if slugs: return slugs
    except Exception:
        pass
    r=subprocess.run(["hermes","kanban","boards","list"],capture_output=True,text=True,timeout=60)
    slugs=[]
    for line in (r.stdout or "").splitlines():
        raw=line.strip().lstrip("●").strip()
        if not raw or raw.upper().startswith("SLUG") or raw.lower().startswith(("current board","switch ")):
            continue
        slug=raw.split()[0]
        if slug and slug not in ("NAME","COUNTS"): slugs.append(slug)
    return slugs
def backup_foreign(board):
    db=f"{H}/.hermes/kanban/boards/{board}/kanban.db"
    if not os.path.exists(db): return True
    try:
        os.makedirs(BK, exist_ok=True)
        dst=f"{BK}/kanban-{board}.db.{time.strftime('%Y%m%d-%H%M%S')}.{os.getpid()}.bak"
        shutil.copy2(db, dst)
        return os.path.getsize(dst)>0
    except Exception as e:
        _log(f"foreign board backup failed {board}: {type(e).__name__}: {e}")
        return False
def sql(stmt,args):
    """Narrow write on our own mirror task; returns rows changed (0 when the DB or a column is missing)."""
    if not os.path.exists(DB): return 0
    backup()
    try:
        con=sqlite3.connect(DB,timeout=30)
        with con: n=con.execute(stmt,args).rowcount
        con.close(); return n
    except sqlite3.Error as e:
        _log(f"kanban db write failed: {type(e).__name__}: {e}")
        return 0
def reset_block_loop(tid):
    sql("UPDATE tasks SET block_recurrences=0 WHERE id=? AND assignee=? AND status IN ('ready','running') AND block_recurrences>0",(tid,ASSIGNEE))
def triage_to_done(tid,desc):
    now=int(time.time())
    n=sql("UPDATE tasks SET status='done',result=?,completed_at=?,claim_lock=NULL,claim_expires=NULL,worker_pid=NULL,"
          "block_kind=NULL,block_recurrences=0 WHERE id=? AND assignee=? AND status='triage'",(desc,now,tid,ASSIGNEE))
    if n:
        sql("INSERT INTO task_events (task_id,run_id,kind,payload,created_at) VALUES (?,NULL,'completed',?,?)",
            (tid,json.dumps({"by":"factory-kanban-sync","from":"triage","result":desc}),now))
        hk("comment",tid,f"status -> {desc} (merged; moved out of triage by factory-kanban-sync)")
    return n==1
if BOARD not in subprocess.run(["hermes","kanban","boards","list"],capture_output=True,text=True,timeout=60).stdout:
    subprocess.run(["hermes","kanban","boards","create",BOARD,"--name","Software factory","--description","Read-only mirror of local-llm-software-factory cards (synced by ~/.hermes/bin/factory-kanban-sync.sh; never dispatched)"],capture_output=True,text=True,timeout=60)
merged={}
for ref in ("origin/main","main","origin/factory/s0-guardrails","factory/s0-guardrails"):
    out=subprocess.run([GIT,"-C",R,"log","--merges","--format=%s",ref],capture_output=True,text=True).stdout
    for m in re.finditer(r"Merge pull request #(\d+) from \S+/card/(\S+)",out): merged.setdefault(m.group(2),int(m.group(1)))
cards=sorted(os.path.basename(p)[:-3] for p in glob.glob(f"{T}/factory-*.md") if re.fullmatch(r"factory-[^.]+\.md",os.path.basename(p)))
COL={"merged":"done","superseded":"done","held":"scheduled","queued":"ready","building":"ready",
     "in-review":"review","approved":"review","changes-requested":"review","blocked":"blocked","stuck":"blocked"}
def cur(tid):
    try: return json.loads(hk("show",tid,"--json").stdout)["task"]["status"]
    except Exception: return None
def move(tid,target,desc):
    for _ in range(5):
        st=cur(tid)
        if st==target or st is None: return st
        if st=="done": return st  # never reopen done
        if st=="triage":  # triage only exits via agent verbs, except merged cards (direct DB update)
            return "done" if target=="done" and triage_to_done(tid,desc) else st
        if st!="ready":  # route everything through ready
            if st in ("blocked","scheduled"): hk("unblock",tid,"--reason",f"sync -> {target}")
            elif st=="todo": hk("promote",tid,f"sync -> {target}")
            elif st=="review": hk("reopen-review",tid,"--reason",f"sync -> {target}")
            else: return st
            continue
        if target=="done": hk("complete",tid,"--result",desc)
        elif target=="blocked": reset_block_loop(tid); hk("block",tid,f"status -> {desc}")
        elif target=="scheduled": hk("schedule",tid,f"status -> {desc}")
        elif target=="review": hk("request-review",tid,"--summary",f"status -> {desc}","--force")
    return cur(tid)
def status(c):
    try:
        if open(f"{T}/{c}.md").readline().upper().startswith("# SUPERSEDED"): return "superseded", "superseded (see card spec)"
    except Exception: pass
    if c in merged: n=merged[c]; return "merged", f"merged PR #{n} {REPO_URL}/pull/{n}"
    if os.path.exists(f"{J}/{c}.merged"):
        return "merged", f"merged ({c}.merged marker)"
    if os.path.exists(f"{T}/{c}.done"):
        try: first=open(f"{T}/{c}.done",errors="ignore").readline().strip()
        except Exception: first=""
        return "merged", f"merged ({first or '.done marker'})"
    rounds=sorted((int(m.group(1)),f) for f in glob.glob(f"{J}/{c}.r*.status") if (m:=re.search(r"\.r(\d+)\.status$",f)))
    if os.path.exists(f"{T}/{c}.hold"): return "held", "held (.hold marker)" + (f"; last round r{rounds[-1][0]}" if rounds else "")
    if os.path.exists(f"{T}/{c}.failed"): return "blocked", "blocked/stuck (.failed marker)"
    if not rounds: return "queued", "queued (no rounds yet)"
    n,f=rounds[-1]; st=open(f).read().strip(); log=f[:-7]+".log"
    lg=open(log,errors="ignore").read() if os.path.exists(log) else ""
    em=re.findall(r"engine=(\w+)",st) or re.findall(r"card=\S+ engine=(\w+)",lg); eng=em[-1] if em else "?"
    if st.startswith(("running","failed engine=")):  # factory-43a: mid-round engine-failure mark
        if "TESTS rc=" in lg or "ENGINE EXIT" in lg: return "in-review", f"in review (r{n}, engine={eng})"
        return "building", f"building (engine={eng}, round r{n})"
    if st.startswith("aborted"): return "stuck", f"blocked/stuck r{n} ({st})"
    v=re.search(r"verdict=(.*)$",st); v=v.group(1) if v else "none"
    if v=="APPROVE": return "approved", f"approved r{n} (engine={eng}); awaiting merge"
    if v=="CHANGES REQUESTED":
        if n<4: return "changes-requested", f"changes requested r{n} (engine={eng}); fix round r{n+1} queued"
        return "stuck", f"changes requested r{n}, no more auto rounds"
    return "stuck", f"r{n} {st}"
QUEUE=os.path.join(os.path.dirname(T),"inbox","state","queue.json")
def load_queue():
    try:
        data=json.load(open(QUEUE))
        return [e for e in data.get("cards",[]) if isinstance(e,dict) and isinstance(e.get("card"),str)]
    except Exception:
        return []
QUEUE_ENTRIES=load_queue()
QUEUE_BY_CARD={e["card"]:e for e in QUEUE_ENTRIES}
def predecessor_done(card):
    # a predecessor is done if superseded, merged (git / .merged / .done)
    if status(card)[0]=="superseded": return True
    if card in merged: return True
    if os.path.exists(f"{J}/{card}.merged"): return True
    if os.path.exists(f"{T}/{card}.done"): return True
    return False
def waiting_on_after(card):
    # waiting only on the explicit after-chain, not on any earlier queue entry
    e=QUEUE_BY_CARD.get(card)
    if not e: return None
    after=e.get("after")
    if not after: return None
    seen=set()
    cur=after
    while cur and cur not in seen:
        if not predecessor_done(cur):
            return after
        seen.add(cur)
        cur=(QUEUE_BY_CARD.get(cur) or {}).get("after")
    return None
def earlier_slot_holder(card):
    """Earlier queue card that still owns the single factory slot (in flight or the runnable head)."""
    if card not in QUEUE_BY_CARD: return None
    for e in QUEUE_ENTRIES:
        c2=e["card"]
        if c2==card: break
        if predecessor_done(c2): continue
        key,_=status(c2)
        if key in ("building","in-review","approved","changes-requested") or queue_runnable(c2):
            return c2
    return None
def queue_runnable(card):
    # runnable: in the queue, after-chain done or missing, no hold/failed, not already merged
    if card not in QUEUE_BY_CARD: return False
    if predecessor_done(card): return False
    if os.path.exists(f"{T}/{card}.hold") or os.path.exists(f"{T}/{card}.failed"): return False
    if waiting_on_after(card): return False
    if status(card)[0] in ("stuck","blocked","held"): return False  # out of rounds / aborted: cannot start
    return True
def is_plan_backlog(task):
    # title prefix, or the exact backlog-parent key when the list payload includes it
    if not task: return False
    title=task.get("title") or ""
    if title.upper().startswith("PLAN BACKLOG"): return True
    if task.get("idempotency_key")=="plan-lineup-20261201:backlog-parent": return True
    return False
ACTIVE_KEYS=("building","in-review","approved","changes-requested")
def stall_head():
    """First not-merged, not-held queue card, only when nothing is in flight and nothing is runnable."""
    if not QUEUE_ENTRIES: return None
    any_active=False
    any_runnable=False
    head=None
    for e in QUEUE_ENTRIES:
        c=e["card"]
        if predecessor_done(c) or os.path.exists(f"{T}/{c}.hold"):
            continue
        if head is None:
            head=c
        key,_=status(c)
        if key in ACTIVE_KEYS:
            any_active=True
        if queue_runnable(c):
            any_runnable=True
    if any_active or any_runnable:
        return None
    return head
_STALL_CARD=stall_head()
_STALL_DESC="queue stalled: nothing runnable and nothing building"
state=json.load(open(STATE)) if os.path.exists(STATE) else {}
lst=hk("list","--archived","--json"); existing={}
try:
    listed=[t for t in json.loads(lst.stdout or "[]") if isinstance(t,dict) and t.get("status")!="archived"]
    for t in listed: existing.setdefault(t.get("title"),t)
    for cid,t in index_by_card_id(listed).items(): existing.setdefault(cid,t)
except Exception: pass
for c in cards:
    key,desc=status(c); s=state.get(c,{}); tid=s.get("id") or (existing.get(c) or {}).get("id")
    # factory-140: queued cards waiting on an unmet predecessor are scheduled, not ready
    if key=="queued":
        wait_on=waiting_on_after(c) or earlier_slot_holder(c)
        if wait_on:
            key="held"; desc=f"queued, waiting on {wait_on}"
    if c==_STALL_CARD:
        key="queued"; desc=_STALL_DESC
    title,body=render(c,key,desc)
    if not tid:
        r=hk("create",title,"--body",body,"--assignee",ASSIGNEE,"--initial-status","blocked","--idempotency-key",f"factory-card:{c}","--created-by","factory-kanban-sync","--json")
        try: tid=json.loads(r.stdout).get("id")
        except Exception: m=re.search(r"\bt_[0-9a-f]+\b",r.stdout); tid=m.group(0) if m else None
        if not tid: print("create failed",c,r.stderr[:200]); continue
    col=COL.get(key,"blocked"); actual=(existing.get(c) or {}).get("status")
    if actual=="done" and col!="done": state[c]={**s,"id":tid}; continue  # never reopen; stay quiet
    if s.get("key")!=key or s.get("desc")!=desc or s.get("title")!=title or s.get("body")!=body:
        hk("edit",tid,"--title",title,"--body",body)
        if s.get("key")!=key or s.get("desc")!=desc:
            hk("comment",tid,f"status -> {desc}")
    warned=False
    if s.get("col")!=col or actual!=col:
        got=move(tid,col,desc)
        if got=="done" and col!="done": state[c]={**s,"id":tid}; continue
        if got=="triage":
            warned=True
            if not s.get("triage_warned"): print("cannot leave triage:",c)
        elif got!=col: print("move incomplete",c,got,"->",col)
    state[c]={"id":tid,"key":key,"desc":desc,"col":col,"title":title,"body":body,**({"triage_warned":True} if warned else {})}
    print(f"{c:45s} [{col}] {desc}")
# factory-140: plan-backlog holder is not a factory-*.md card; handle it directly.
for _title,_task in existing.items():
    if isinstance(_task,dict) and is_plan_backlog(_task):
        _tid=_task.get("id"); _st=_task.get("status")
        # blocked (stuck_in_blocked) or ready (left by an interrupted run) -> scheduled.
        # move() with target "scheduled" never calls complete; other states are left alone.
        if _tid and _st in ("blocked","ready"):
            _st=move(_tid,"scheduled","plan backlog (stays unfinished)")
        if _st=="scheduled":
            print(f"PLAN BACKLOG {_tid} [scheduled] plan backlog (stays unfinished)")
# Other factory boards (not lineage): refresh status/summary/PR on cards that
# already reference a factory card id. Do not create cards or change a title
# that is already plain language.
for board in list_board_slugs():
    if board==BOARD or is_lineage_board(board) or board=="default":
        continue
    if not backup_foreign(board):
        print("skip board, no backup:",board); continue
    r=subprocess.run(["hermes","kanban","--board",board,"list","--archived","--json"],capture_output=True,text=True,timeout=60)
    try:
        ftasks=[t for t in json.loads(r.stdout or "[]") if isinstance(t,dict) and t.get("status")!="archived"]
    except Exception:
        continue
    for task in ftasks:
        cid=card_id_from_task(task)
        if not cid or not os.path.exists(f"{T}/{cid}.md"):
            continue
        key,desc=status(cid)
        if key=="queued":
            wait_on=waiting_on_after(cid) or earlier_slot_holder(cid)
            if wait_on:
                key="held"; desc=f"queued, waiting on {wait_on}"
        _title,body=render(cid,key,desc)
        tid=task.get("id")
        if not tid or (task.get("body") or "")==body:
            continue
        subprocess.run(["hermes","kanban","--board",board,"edit",tid,"--body",body],capture_output=True,text=True,timeout=60)
        print(f"{board:20s} {cid:45s} body updated")
json.dump(state,open(STATE+".tmp","w"),indent=1); os.replace(STATE+".tmp",STATE)
PY
