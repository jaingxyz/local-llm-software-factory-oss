"""Wired-memory peak sampler for one factory round (factory-43h2).

Runs in the background next to the engine (started by factory-job.sh just before
ENGINE START, killed in fin()).  Every ``--interval`` seconds (default 5) it reads
``vm_stat`` "Pages wired down" and, whenever the peak grows, atomically rewrites
``--out`` (``$S.wired.json``)::

    {"wired_peak_bytes": <int>, "wired_peak_gib": <float>, "samples": <int>, "ts": <float>}

It exits on its own once ``--pid`` (the job shell) is gone.  Read-only: runs
``vm_stat`` only, no sysctl, no writes outside ``--out``.  Never raises: a failed
sample is skipped, so the worst case is no file and a null ``wired_peak_gib``.

Usage: python -m factory.selftune.wired_sampler --pid PID --out PATH [--interval 5]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from typing import Callable, Optional

GIB = 1024 ** 3


def parse_vm_stat(text: str, name: str = "Pages wired down") -> tuple[int, int]:
    """Return (page_size, pages for *name*) from ``vm_stat`` output.

    Shared with bench/s0-slots.py (same regexes).  Missing page size => 0, so the
    caller can treat the sample as unusable; missing counter => 0 pages.
    """
    m = re.search(r"page size of (\d+)", text)
    page = int(m.group(1)) if m else 0
    m = re.search(rf"{re.escape(name)}:\s+(\d+)", text)
    return page, (int(m.group(1)) if m else 0)


def sample_wired_bytes() -> Optional[int]:
    """One ``vm_stat`` read -> wired bytes, or None if vm_stat failed/unparseable."""
    try:
        out = subprocess.run(["vm_stat"], capture_output=True, text=True, timeout=10).stdout
    except Exception:
        return None
    page, wired = parse_vm_stat(out)
    return page * wired if page and wired else None


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def write_peak(path: str, peak_bytes: int, samples: int) -> None:
    """Atomically replace *path* (tmp file in the same dir + os.replace)."""
    tmp = f"{path}.tmp.{os.getpid()}"
    try:
        with open(tmp, "w") as f:
            json.dump({"wired_peak_bytes": peak_bytes,
                       "wired_peak_gib": round(peak_bytes / GIB, 3),
                       "samples": samples, "ts": time.time()}, f)
        os.replace(tmp, path)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def run(pid: int, out: str, interval: float = 5.0,
        sample: Callable[[], Optional[int]] = sample_wired_bytes,
        alive: Callable[[int], bool] = pid_alive,
        sleep: Callable[[float], None] = time.sleep) -> Optional[int]:
    """Sample until *pid* is gone; return the peak wired bytes (None if no sample)."""
    peak: Optional[int] = None
    samples = 0
    while alive(pid):
        b = sample()
        if b is not None:
            samples += 1
            if peak is None or b > peak:
                peak = b
                write_peak(out, peak, samples)
        sleep(interval)
    return peak


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Wired-memory peak sampler (factory-43h2)")
    p.add_argument("--pid", type=int, required=True, help="Job PID; exit when it is gone")
    p.add_argument("--out", required=True, help="Peak JSON path ($S.wired.json)")
    p.add_argument("--interval", type=float, default=5.0)
    try:
        a = p.parse_args(argv)
    except SystemExit:
        return 0
    try:
        run(a.pid, a.out, a.interval)
    except KeyboardInterrupt:
        pass
    except Exception as e:  # never fail the job
        print(f"wired_sampler: {e!r}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
