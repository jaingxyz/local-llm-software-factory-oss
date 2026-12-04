"""In-memory fake of the `hermes kanban` CLI (+ cron/pgrep) for factory-61 pull-lane tests.

Status rules follow hermes_cli/kanban_db.py as far as the factory uses them:
* `claim <task_id> --ttl N` is the only way into `running` (atomic CAS on `ready`; a card
  slug is not a task id).  No other verb, and no `create`, may produce `running`.
* `heartbeat` only on a running task; `request-review` / `complete` of a running task need `--force`.
* `block` only from running/ready; an untyped re-block after an unblock counts as a recurrence
  and the second one routes to `triage` (BLOCK_RECURRENCE_LIMIT=2); only `complete` resets it.
  `triage` has no CLI way out except an LLM (`specify`); the lane releases it through Hermes's
  own `specify_triage_task` (triage -> todo -> ready), modelled by the `-c` snippet below.
* `release_stale_claims(now)` mimics the dispatcher: an expired claim is reclaimed unless the
  recorded worker PID is alive and the last heartbeat is fresh (< 1h).
No network, no live board, no cron.
"""
from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Set

HB_MAX_STALE = 3600
BLOCK_RECURRENCE_LIMIT = 2


def _p(rc: int = 0, out: str = "", err: str = "") -> SimpleNamespace:
    return SimpleNamespace(returncode=rc, stdout=out, stderr=err)


class FakeHermes:
    def __init__(self, now: float = 1_000_000.0) -> None:
        self.now = now
        self.tasks: Dict[str, Dict[str, Any]] = {}
        self.runs: Dict[str, List[Dict[str, Any]]] = {}
        self.calls: List[List[str]] = []
        self.crons = ""            # `hermes cron list` stdout
        self.agent_running = False  # pgrep result
        self.alive_pids: Set[int] = set()
        self.fail_verbs: Set[str] = set()
        self._n = 0

    # -- fixtures -------------------------------------------------------------------------
    def add(self, title: str, status: str = "ready", priority: int = 0,
            assignee: str = "factory-worker", **extra: Any) -> str:
        assert status != "running", "fixtures must claim, not write running"
        self._n += 1
        tid = f"t_{self._n:08x}"
        self.tasks[tid] = {"id": tid, "title": title, "status": status, "priority": priority,
                           "assignee": assignee, "created_at": self._n, "claim_lock": None,
                           "claim_expires": None, "worker_pid": None, "current_run_id": None,
                           "last_heartbeat_at": None, "events": [], "block_recurrences": 0, **extra}
        return tid

    def by_title(self, title: str) -> Dict[str, Any]:
        return next(t for t in self.tasks.values() if t["title"] == title)

    def verbs(self, verb: str) -> List[List[str]]:
        return [c for c in self.calls if len(c) > 4 and c[:2] == ["hermes", "kanban"] and c[4] == verb]

    # -- dispatcher stale-claim pass --------------------------------------------------------
    def release_stale_claims(self) -> List[str]:
        out = []
        for t in self.tasks.values():
            if t["status"] != "running" or t["claim_expires"] is None or t["claim_expires"] > self.now:
                continue
            hb = t["last_heartbeat_at"]
            alive = t["worker_pid"] in self.alive_pids
            if alive and hb is not None and self.now - hb <= HB_MAX_STALE:
                t["claim_expires"] = self.now + 900
                continue
            self._end_run(t, "reclaimed")
            t["status"] = "ready"
            out.append(t["id"])
        return out

    # -- runner ---------------------------------------------------------------------------
    def __call__(self, cmd: List[str]) -> SimpleNamespace:
        self.calls.append(list(cmd))
        if cmd[:1] == ["pgrep"]:
            return _p(0, "4242\n") if self.agent_running else _p(1)
        if cmd[:2] == ["ps", "-eo"]:
            return _p(0, "  PID  PPID ARGS\n4242 1 bash factory-job.sh other 1\n")
        if cmd[:3] == ["hermes", "cron", "list"]:
            return _p(0, self.crons)
        if cmd[:3] == ["hermes", "cron", "pause"]:
            return _p(0, "paused")
        if len(cmd) > 2 and cmd[1] == "-c" and "adopt_worker_pid" in cmd[2]:
            return self._register_pid(cmd[4], int(cmd[5]))
        if len(cmd) > 2 and cmd[1] == "-c" and "specify_triage_task" in cmd[2]:
            return self._specify(cmd[4])
        if cmd[:4] == ["hermes", "kanban", "boards", "list"]:
            return _p(0, "default\nsoftware-factory\n")
        if cmd[:2] != ["hermes", "kanban"]:
            return _p(0, "ok")
        a = cmd[4:] if cmd[2:3] == ["--board"] else cmd[2:]
        verb = a[0]
        if verb in self.fail_verbs:
            return _p(1, "", f"{verb} failed")
        return getattr(self, "_" + verb.replace("-", "_"), self._unknown)(a[1:])

    def _unknown(self, a: List[str]) -> SimpleNamespace:
        return _p(2, "", "unknown verb")

    def _task(self, tid: str) -> Optional[Dict[str, Any]]:
        return self.tasks.get(tid)

    def _ev(self, t: Dict[str, Any], kind: str, **payload: Any) -> None:
        t["events"].append({"kind": kind, **payload})

    def _end_run(self, t: Dict[str, Any], outcome: str) -> None:
        for r in self.runs.get(t["id"], []):
            if r["outcome"] is None:
                r["outcome"] = outcome
        t.update(claim_lock=None, claim_expires=None, worker_pid=None, current_run_id=None)

    def _list(self, a: List[str]) -> SimpleNamespace:
        rows = [{k: v for k, v in t.items() if k not in ("events", "claim_lock", "worker_pid",
                                                          "claim_expires", "last_heartbeat_at",
                                                          "current_run_id")}
                for t in self.tasks.values()]
        rows.sort(key=lambda t: (-t["priority"], t["created_at"]))
        return _p(0, json.dumps(rows))

    def _show(self, a: List[str]) -> SimpleNamespace:
        t = self._task(a[0])
        if t is None:
            return _p(1, "", "no such task")
        return _p(0, json.dumps({"task": {k: v for k, v in t.items() if k != "events"}}))

    def _create(self, a: List[str]) -> SimpleNamespace:
        status = a[a.index("--initial-status") + 1] if "--initial-status" in a else "ready"
        if status == "running":
            return _p(1, "", "unclaimed running rejected: use claim")
        assignee = a[a.index("--assignee") + 1] if "--assignee" in a else ""
        tid = self.add(a[0], status=status, assignee=assignee)
        return _p(0, json.dumps({"id": tid}))

    def _claim(self, a: List[str]) -> SimpleNamespace:
        tid = a[0]
        ttl = int(a[a.index("--ttl") + 1]) if "--ttl" in a else 900
        t = self._task(tid)
        if t is None:
            return _p(1, "", f"no such task: {tid}")
        if t["status"] != "ready":
            return _p(1, "", f"cannot claim {tid}: status={t['status']} lock={t['claim_lock']}")
        run_id = sum(len(r) for r in self.runs.values()) + 1
        self.runs.setdefault(tid, []).append({"id": run_id, "ttl": ttl, "outcome": None,
                                              "heartbeats": 0, "worker_pid": None})
        t.update(status="running", claim_lock="host:999", claim_expires=self.now + ttl,
                 current_run_id=run_id, worker_pid=None)
        self._ev(t, "claimed", ttl=ttl)
        return _p(0, f"Claimed {tid}\nWorkspace: /tmp/x")

    def _register_pid(self, tid: str, pid: int) -> SimpleNamespace:
        t = self._task(tid)
        if t is None or t["status"] != "running":
            return _p(2)
        if t["worker_pid"] is None:
            t["worker_pid"] = pid
            self.runs[tid][-1]["worker_pid"] = pid
            self._ev(t, "worker_registered", pid=pid)
        return _p(0)

    def _heartbeat(self, a: List[str]) -> SimpleNamespace:
        t = self._task(a[0])
        if t is None or t["status"] != "running":
            return _p(1, "", "not running")
        t["last_heartbeat_at"] = self.now
        self.runs[a[0]][-1]["heartbeats"] += 1
        self._ev(t, "heartbeat", note=a[a.index("--note") + 1] if "--note" in a else "")
        return _p(0)

    def _move(self, a: List[str], allowed, dest, outcome=None, need_force=False, **ev):
        t = self._task(a[0])
        if t is None or t["status"] not in allowed:
            return _p(1, "", "bad source status")
        if need_force and t["status"] == "running" and "--force" not in a:
            return _p(1, "", "live claim: --force required")
        if t["status"] == "running":
            self._end_run(t, outcome or dest)
        t["status"] = dest
        self._ev(t, dest, **ev)
        return _p(0)

    def _request_review(self, a):
        return self._move(a, ("running", "ready"), "review", "review_requested", need_force=True,
                          summary=a[a.index("--summary") + 1] if "--summary" in a else "")

    def _complete(self, a):
        res = self._move(a, ("running", "ready", "blocked", "review"), "done", "completed", need_force=True,
                         result=a[a.index("--result") + 1] if "--result" in a else "")
        if res.returncode == 0:
            self.tasks[a[0]]["block_recurrences"] = 0
        return res

    def _block(self, a):
        t = self._task(a[0])
        if t is None or t["status"] not in ("running", "ready"):
            return _p(1, "", "bad source status")
        rec = t["block_recurrences"] + 1
        res = self._move(a, ("running", "ready"), "blocked", "blocked", reason=" ".join(a[1:]))
        t["block_recurrences"] = rec
        if rec >= BLOCK_RECURRENCE_LIMIT:
            t["status"] = "triage"
            self._ev(t, "block_loop_detected", recurrences=rec)
        return res

    def _specify(self, tid: str) -> SimpleNamespace:
        t = self._task(tid)
        if t is None or t["status"] != "triage":
            return _p(2)
        t["status"] = "ready"  # todo -> ready via recompute_ready (no parents)
        self._ev(t, "specified")
        return _p(0)

    def _schedule(self, a):
        return self._move(a, ("todo", "ready", "running", "blocked"), "scheduled", reason=" ".join(a[1:]))

    def _unblock(self, a):
        return self._move(a, ("blocked", "scheduled"), "ready")

    def _reopen_review(self, a):
        return self._move(a, ("review",), "ready")

    def _promote(self, a):
        return self._move(a, ("todo", "blocked"), "ready")

    def _reclaim(self, a):
        return self._move(a, ("running",), "ready", "reclaimed")

    def _assign(self, a):
        t = self._task(a[0])
        if t is None or t["status"] == "running":
            return _p(1, "", "cannot reassign running")
        t["assignee"] = a[1]
        return _p(0)

    def _edit(self, a):
        t = self._task(a[0])
        if t is None:
            return _p(1)
        if "--body" in a:
            t["body"] = a[a.index("--body") + 1]
        return _p(0)

    def _comment(self, a):
        return _p(0)
