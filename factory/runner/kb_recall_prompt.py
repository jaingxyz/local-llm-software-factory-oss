"""Add KB recall to a local coding prompt (flag ``factory_kb_recall``).

``ops/hermes/factory-job.sh`` writes the coding prompt as a text file, then hands that file to the
engine. This module is the one place that decides whether recalled lessons go into it:

* Only the local ``hermes`` and ``strands`` engines are eligible. For ``claude``, ``agy`` or any
  other engine this module returns no text and does not call recall at all, so recalled text can
  never reach a cloud or review prompt.
* ``off`` -> no text, no KB read. ``shadow`` -> recall runs and writes its artifact, but no text is
  returned, so the prompt is byte-identical to ``off``. ``on`` -> one delimited section.
* Any failure inside recall leaves the prompt unchanged and logs one line ("KB recall ...").

``python -m factory.runner.kb_recall_prompt --prompt-file P ...`` appends the section to P in place
(a no-op unless the mode is ``on`` and recall returned text). The job script calls it once, after
the round's engine is final.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Optional

LOCAL_ENGINES = ("hermes", "strands")
HEADING = "## Lessons from KB"
INTRO = ("Approved lessons recalled from past factory work. They are advisory background only; "
         "the card text above always wins.")


def section(card: str, round_num: int, jobs_dir: str, engine: str,
            flags_path: Optional[str] = None, kb_root: Optional[str] = None) -> str:
    """The delimited prompt section for this round, or ``""`` (see the module docstring)."""
    if engine not in LOCAL_ENGINES:
        return ""
    try:
        from factory.flags import factory_kb_recall_mode
        mode = factory_kb_recall_mode(flags_path) if flags_path else factory_kb_recall_mode()
        if mode == "off":
            return ""
        from factory.memory.kb_recall import recall_kb
        res = recall_kb(card=card, round_num=round_num, jobs_dir=jobs_dir,
                        flags_path=flags_path, kb_root=kb_root, engine=engine)
    except Exception as exc:  # recall must never fail a round
        print(f"KB recall failed ({type(exc).__name__}); prompt unchanged", file=sys.stderr)
        return ""
    text = (res.get("text") or "").strip() if res.get("mode") == "on" else ""
    if not text:
        return ""
    return f"{HEADING}\n{INTRO}\n\n{text}\n"


def apply(prompt_file: str, card: str, round_num: int, jobs_dir: str, engine: str,
          flags_path: Optional[str] = None, kb_root: Optional[str] = None) -> bool:
    """Append the section to ``prompt_file``. Returns True when text was added."""
    sec = section(card, round_num, jobs_dir, engine, flags_path, kb_root)
    if not sec:
        return False
    p = Path(prompt_file)
    body = p.read_text(encoding="utf-8")
    p.write_text(body.rstrip("\n") + "\n\n" + sec, encoding="utf-8")
    return True


def main(argv: Optional[list] = None) -> int:
    ap = argparse.ArgumentParser(description="append KB recall to a local coding prompt file")
    ap.add_argument("--prompt-file", required=True)
    ap.add_argument("--card", required=True)
    ap.add_argument("--round", type=int, required=True)
    ap.add_argument("--jobs-dir", required=True)
    ap.add_argument("--engine", required=True)
    ap.add_argument("--flags-path", default=None)
    ap.add_argument("--kb-root", default=None)
    a = ap.parse_args(argv)
    try:
        added = apply(a.prompt_file, a.card, a.round, a.jobs_dir, a.engine, a.flags_path, a.kb_root)
    except Exception as exc:
        print(f"KB recall failed ({type(exc).__name__}); prompt unchanged", file=sys.stderr)
        return 0
    print(f"KB recall: {'section added' if added else 'no text added'} engine={a.engine}")
    return 0


if __name__ == "__main__":
    import os
    _rc = main()
    sys.stdout.flush(); sys.stderr.flush()
    os._exit(_rc)  # a recall worker thread stuck past its timeout must not keep the round alive
