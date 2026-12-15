"""Pause the metrics collector and factory jobs while weekly LoRA trains (factory-99).

The weekly job (factory/tuning/job.py) holds this pause for the whole
``mlx_lm.lora`` ladder and releases it in a ``finally`` (train, skip or
failure).  While it is held:

* ``python -m factory.metrics.collector refresh`` (the dashboard's background
  refresh) exits 0 without collecting; the snapshot is left as it was;
* ``python -m factory.runner.memory_degrade tick`` returns 6, so
  scripts/factory-kanban-orchestrator.sh starts nothing this tick;
* ``python -m factory.runner.memory_degrade gate`` (factory-job.sh's entry gate)
  returns 6 (status ``deferred: memory paused``) and records the round here as
  pending; ``release`` re-queues every pending round.

Nothing here stops the Hermes dashboard, the MLX server on :8000 or a VM.

The pause is a JSON file (``$FACTORY_LORA_PAUSE_FILE``, default
``$HERMES_HOME/logs/lora-state/training-pause.json``), read under an flock.  It
counts as held only while its owner pid is alive and it is younger than
``STALE_S``, so a crashed or hung job cannot hold the factory forever.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional

PAUSE_ENV = "FACTORY_LORA_PAUSE_FILE"
STALE_S = 6 * 3600
_LOCK = threading.Lock()


def pause_path() -> Path:
    raw = os.environ.get(PAUSE_ENV)
    if raw:
        return Path(raw).expanduser()
    home = Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes"))
    return home / "logs" / "lora-state" / "training-pause.json"


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


class TrainingPause:
    def __init__(self, path: Optional[Path] = None,
                 pid_alive: Callable[[int], bool] = _pid_alive,
                 now: Callable[[], float] = time.time) -> None:
        self.path = Path(path) if path else pause_path()
        self._alive = pid_alive
        self._now = now

    @contextlib.contextmanager
    def lock(self) -> Iterator[None]:
        with _LOCK:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(self.path) + ".lock", os.O_RDWR | os.O_CREAT, 0o644)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                yield
            finally:
                os.close(fd)

    def load(self) -> Dict[str, Any]:
        try:
            d = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(d, dict):
                d.setdefault("pending", [])
                return d
        except (OSError, ValueError):
            pass
        return {"active": False, "pending": []}

    def _save(self, d: Dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + f".tmp{os.getpid()}")
        tmp.write_text(json.dumps(d, sort_keys=True, indent=1), encoding="utf-8")
        os.replace(tmp, self.path)

    def _live(self, d: Dict[str, Any]) -> bool:
        if not d.get("active"):
            return False
        try:
            pid, since = int(d.get("pid") or 0), float(d.get("since") or 0)
        except (TypeError, ValueError):
            return False
        return self._alive(pid) and self._now() - since < STALE_S

    def held(self) -> Optional[Dict[str, Any]]:
        """The pause record while a live training job holds it, else None."""
        d = self.load()
        return d if self._live(d) else None

    def acquire(self, reason: str, adapter_id: str = "", pid: Optional[int] = None) -> Dict[str, Any]:
        """Take the pause (keeps any pending rounds a stale record still lists). Raises OSError."""
        with self.lock():
            d = self.load()
            d.update(active=True, pid=pid or os.getpid(), since=self._now(), reason=reason,
                     adapter_id=adapter_id, released=None)
            self._save(d)
        return d

    def release(self, requeue: Optional[Callable[[Dict[str, Any]], bool]] = None) -> List[Dict[str, Any]]:
        """Clear the pause and re-queue pending rounds. Returns the re-queued items."""
        with self.lock():
            d = self.load()
            pending = list(d.get("pending") or [])
            d.update(active=False, released=self._now(), pending=[])
            self._save(d)
        done, left = [], []
        for item in pending:
            try:
                ok = bool(requeue(item)) if requeue else False
            except Exception:
                ok = False
            (done if ok else left).append(item)
        if left:
            with self.lock():
                d = self.load()
                d["pending"] = list(d.get("pending") or []) + left
                self._save(d)
        return done

    def release_stale(self, requeue: Optional[Callable[[Dict[str, Any]], bool]] = None) -> bool:
        """Release a pause still marked active whose owner is gone (a crashed or killed job).
        A pause a live job holds is left alone. True when it released."""
        d = self.load()
        if not d.get("active") or self._live(d):
            return False
        if requeue is None:
            from factory.runner import memory_degrade
            requeue = memory_degrade.queue_round
        self.release(requeue=requeue)
        return True

    def defer_round(self, card: str, rnd: int, engine: str, reviewer: Optional[str] = None) -> bool:
        """factory-job.sh gate: True (and recorded as pending) while training holds the pause."""
        if self.held() is None:  # common case: no lock, nothing written
            return False
        with self.lock():
            d = self.load()
            if not self._live(d):
                return False
            key = (card, int(rnd))
            if not any((p.get("card"), int(p.get("round", -1))) == key for p in d["pending"]):
                d["pending"].append({"card": card, "round": int(rnd), "engine": engine,
                                     "reviewer": reviewer or "claude", "kind": "rerun", "ts": self._now()})
            self._save(d)
        return True


def describe(d: Dict[str, Any]) -> str:
    since = d.get("since")
    when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(since))) if since else "?"
    return f"LoRA training in progress (pid {d.get('pid')}, since {when}, {d.get('adapter_id') or '-'})"


def main(argv: Optional[List[str]] = None) -> int:
    """``python -m factory.runner.lora_pause release-stale`` (ops/tuning/lora-cron.sh exit trap)."""
    import sys

    args = list(sys.argv[1:] if argv is None else argv)
    if args != ["release-stale"]:
        print("usage: python -m factory.runner.lora_pause release-stale", file=sys.stderr)
        return 1
    try:
        released = TrainingPause().release_stale()
    except OSError as e:
        print(f"LORA PAUSE release check failed: {e}", file=sys.stderr)
        return 1
    print("LORA PAUSE released (owner gone)" if released else "LORA PAUSE not held by a dead job")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
