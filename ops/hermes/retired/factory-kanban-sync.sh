#!/bin/bash
# RETIRED by factory-61 (docs/kanban-control-plane.md). Hermes Kanban is now the control plane: the orchestrator
# tick claims cards and factory-job.sh heartbeats / requests review / blocks; this one-way mirror (building->ready)
# would clobber a live claim. Not installed and not called by factory-report.sh any more. Kept only for rollback
# (python -m factory.kanban.lane_migrate rollback restores the live hook). It refuses to run while the
# kanban_claim_lane flag is on, so it can never fight the claim lane.
_flags="${FACTORY_FLAGS:-${HOME:-}/code/local-llm-software-factory/config/factory-flags.yaml}"
if grep -qE '^kanban_claim_lane:[[:space:]]*on([[:space:]]|$)' "$_flags" 2>/dev/null; then
  echo "factory-kanban-sync.sh: retired (kanban_claim_lane on); not mirroring" >&2
  exit 0
fi
unset _flags
# factory-kanban-sync.sh — idempotent mirror of factory card status onto Hermes kanban board `software-factory`.
# Read-only on factory data/repo. Mirror tasks use inert assignee "factory-mirror" (not a profile) and only
# never spawn: the dispatcher skips non-profile assignees (one skipped_nonspawnable event, no worker).
# Columns: held->scheduled (parked, not dispatchable), queued/building->ready (todo auto-promotes to ready;
# running needs a real claim so is never used), review states->review, stuck->blocked, merged/superseded->done.
# A tasks/<card>.done marker counts as merged. Done tasks are never reopened (skipped silently). The CLI has
# no non-agent way out of triage (only `specify`/`decompose`, which run an LLM), so triage is reported once —
# except a merged card in triage, which is moved to done by a narrow SQL update on the board DB (Card 28).
# Churn fix (Card 28): Hermes routes a task to triage when it is re-blocked after an unblock with the same
# block kind (BLOCK_RECURRENCE_LIMIT=2). Mirror tasks never dispatch, so a factory card that goes
# stuck -> retried -> stuck is not an unblock loop; the sync zeroes block_recurrences on its own mirror tasks
# right before it blocks them. The board DB is backed up (sqlite backup API) to
# ~/factory-backups/kanban-sync/ before the first write of each run (newest 48 kept); no backup -> no writes.
export PATH="$HOME/.local/bin:/opt/homebrew/bin:$PATH"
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
import json, os, re, subprocess, glob, time, sqlite3, sys
GIT=os.environ.get("FACTORY_GIT") or "git"
H=os.path.expanduser("~"); T=f"{H}/.hermes/handoffs/tasks"; J=f"{H}/.hermes/handoffs/jobs"
R=f"{H}/code/local-llm-software-factory"; BOARD="software-factory"; ASSIGNEE="factory-mirror"
STATE=f"{J}/kanban-sync-state.json"; REPO_URL="https://github.com/jaingxyz/local-llm-software-factory"
DB=os.environ.get("FACTORY_KANBAN_DB") or f"{H}/.hermes/kanban/boards/{BOARD}/kanban.db"
BK=f"{H}/factory-backups/kanban-sync"; KEEP=48; _backed=[]
def backup():
    """Copy the board DB once per run before the first write; exit (no writes) if that fails."""
    if _backed or not os.path.exists(DB): return
    try:
        os.makedirs(BK,exist_ok=True); dst=f"{BK}/kanban.db.{time.strftime('%Y%m%d-%H%M%S')}.{os.getpid()}.bak"
        src=sqlite3.connect(f"file:{DB}?mode=ro",uri=True,timeout=30); out=sqlite3.connect(dst)
        with out: src.backup(out)
        src.close(); out.close()
        for old in sorted(glob.glob(f"{BK}/kanban.db.*.bak"))[:-KEEP]: os.remove(old)  # only our own backups
    except Exception as e:
        print("kanban db backup failed; not writing:",type(e).__name__); sys.exit(0)
    _backed.append(dst)
def hk(*a):
    if a[0] not in ("show","list"): backup()
    return subprocess.run(["hermes","kanban","--board",BOARD,*a],capture_output=True,text=True,timeout=60)
def sql(stmt,args):
    """Narrow write on our own mirror task; returns rows changed (0 when the DB or a column is missing)."""
    if not os.path.exists(DB): return 0
    backup()
    try:
        con=sqlite3.connect(DB,timeout=30)
        with con: n=con.execute(stmt,args).rowcount
        con.close(); return n
    except sqlite3.Error as e:
        print("kanban db write failed:",type(e).__name__); return 0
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
state=json.load(open(STATE)) if os.path.exists(STATE) else {}
lst=hk("list","--archived","--json"); existing={}
try:
    for t in json.loads(lst.stdout or "[]"):
        if isinstance(t,dict) and t.get("status")!="archived": existing.setdefault(t.get("title"),t)
except Exception: pass
for c in cards:
    key,desc=status(c); s=state.get(c,{}); tid=s.get("id") or (existing.get(c) or {}).get("id")
    body=f"STATUS: {desc}\nCard spec: ~/.hermes/handoffs/tasks/{c}.md\nMirror only — managed by factory-kanban-sync.sh; never dispatched.\nUpdated {time.strftime('%F %T')}"
    if not tid:
        r=hk("create",c,"--body",body,"--assignee",ASSIGNEE,"--initial-status","blocked","--idempotency-key",f"factory-card:{c}","--created-by","factory-kanban-sync","--json")
        try: tid=json.loads(r.stdout).get("id")
        except Exception: m=re.search(r"\bt_[0-9a-f]+\b",r.stdout); tid=m.group(0) if m else None
        if not tid: print("create failed",c,r.stderr[:200]); continue
    col=COL.get(key,"blocked"); actual=(existing.get(c) or {}).get("status")
    if actual=="done" and col!="done": state[c]={**s,"id":tid}; continue  # never reopen; stay quiet
    if s.get("key")!=key or s.get("desc")!=desc:
        hk("edit",tid,"--body",body); hk("comment",tid,f"status -> {desc}")
    warned=False
    if s.get("col")!=col or actual!=col:
        got=move(tid,col,desc)
        if got=="done" and col!="done": state[c]={**s,"id":tid}; continue
        if got=="triage":
            warned=True
            if not s.get("triage_warned"): print("cannot leave triage:",c)
        elif got!=col: print("move incomplete",c,got,"->",col)
    state[c]={"id":tid,"key":key,"desc":desc,"col":col,**({"triage_warned":True} if warned else {})}
    print(f"{c:45s} [{col}] {desc}")
json.dump(state,open(STATE+".tmp","w"),indent=1); os.replace(STATE+".tmp",STATE)
PY
