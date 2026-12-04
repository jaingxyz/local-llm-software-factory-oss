"""S7 divergence report: Python dispatcher vs Rust controller decisions.

Reads shadow rows (``state/controller/shadow.jsonl``; schema in
docs/cell-controller.md), pairs each Python row (no ``writer`` key) with the
Rust row (``"writer": "rust"``) for the same tick, and reports the agreement
rate plus every divergence with both decisions and both inputs hashes.
``breaker_states`` is shown beside the decisions and never counts as one.
``burst_status`` is on Rust rows only and never counts as one either.

Pairing:

* one shared log (``--shadow``): rows are walked in file order and each Rust
  row pairs with the latest unpaired Python row before it.  Both writers take
  ``tick_id`` from the log's line count, so tick ids never match across
  writers in a shared log; order is the pairing key.
* two logs (``--python`` + ``--rust``): rows pair by position.

Read-only: never writes anything.  Usage::

    python -m factory.kanban.divergence_report [--shadow PATH] [--json]
    python -m factory.kanban.divergence_report --python A.jsonl --rust B.jsonl
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any, Dict, Iterable, List, Optional, Tuple

from factory.flags import REPO_ROOT

DEFAULT_SHADOW = os.path.join(REPO_ROOT, "state", "controller", "shadow.jsonl")

# Fields that make up a slot decision.  ``reason`` is free text and
# ``inputs_hash`` is not byte-compatible across writers, so neither counts.
# ``breaker_states`` is a mirror, not a decision: see ``breaker_mismatches``.
# ``burst_status`` is observability only: the stub always refuses.
DECISION_FIELDS = ("slots_total", "slots_used", "slots_free", "next_card", "status")

Row = Dict[str, Any]


def read_rows(path: str) -> List[Row]:
    """Parse a JSONL shadow log; missing file → [], bad lines are skipped."""
    rows: List[Row] = []
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                # factory-62 parallel_slots rows share the file but are not dispatcher slot decisions.
                if isinstance(row, dict) and row.get("row_type") != "parallel_slots":
                    rows.append(row)
    except FileNotFoundError:
        pass
    return rows


def is_rust(row: Row) -> bool:
    return row.get("writer") == "rust"


def decision(row: Row) -> Dict[str, Any]:
    return {k: row.get(k) for k in DECISION_FIELDS}


def breaker_mismatches(pairs: List[Tuple[Row, Row]]) -> List[Dict[str, Any]]:
    """Pairs whose breaker mirrors differ; rows from before factory-45c have none."""
    return [
        {
            "python_tick_id": py.get("tick_id"),
            "rust_tick_id": rs.get("tick_id"),
            "python": py["breaker_states"],
            "rust": rs["breaker_states"],
        }
        for py, rs in pairs
        if "breaker_states" in py and "breaker_states" in rs
        and py["breaker_states"] != rs["breaker_states"]
    ]


def pair_shared(rows: Iterable[Row]) -> Tuple[List[Tuple[Row, Row]], List[Row], List[Row]]:
    """Pair rows of one shared log by order -> (pairs, unpaired_py, unpaired_rust)."""
    pairs: List[Tuple[Row, Row]] = []
    unpaired_py: List[Row] = []
    unpaired_rust: List[Row] = []
    pending: Optional[Row] = None
    for row in rows:
        if is_rust(row):
            if pending is None:
                unpaired_rust.append(row)
            else:
                pairs.append((pending, row))
                pending = None
        else:
            if pending is not None:
                unpaired_py.append(pending)
            pending = row
    if pending is not None:
        unpaired_py.append(pending)
    return pairs, unpaired_py, unpaired_rust


def pair_separate(py_rows: List[Row], rust_rows: List[Row]) -> Tuple[List[Tuple[Row, Row]], List[Row], List[Row]]:
    """Pair two logs by position -> (pairs, unpaired_py, unpaired_rust)."""
    n = min(len(py_rows), len(rust_rows))
    return list(zip(py_rows[:n], rust_rows[:n])), py_rows[n:], rust_rows[n:]


def build_report(
    pairs: List[Tuple[Row, Row]],
    unpaired_py: Optional[List[Row]] = None,
    unpaired_rust: Optional[List[Row]] = None,
) -> Dict[str, Any]:
    divergences = []
    for py, rs in pairs:
        dp, dr = decision(py), decision(rs)
        fields = [k for k in DECISION_FIELDS if dp[k] != dr[k]]
        if fields:
            divergences.append({
                "python_tick_id": py.get("tick_id"),
                "rust_tick_id": rs.get("tick_id"),
                "fields": fields,
                "python": dp,
                "rust": dr,
                "python_inputs_hash": py.get("inputs_hash"),
                "rust_inputs_hash": rs.get("inputs_hash"),
            })
    total = len(pairs)
    agreed = total - len(divergences)
    return {
        "pairs": total,
        "agreed": agreed,
        # No pairs → nothing to disagree about, but say so via pairs == 0.
        "agreement_rate": (agreed / total) if total else None,
        "divergences": divergences,
        # Latest Rust mirror; {} when no paired row carries one.
        "breaker_states": pairs[-1][1].get("breaker_states", {}) if pairs else {},
        "breaker_mismatches": breaker_mismatches(pairs),
        "unpaired_python": len(unpaired_py or []),
        "unpaired_rust": len(unpaired_rust or []),
    }


def format_report(report: Dict[str, Any]) -> str:
    rate = report["agreement_rate"]
    rate_s = "n/a" if rate is None else f"{rate * 100:.1f}%"
    lines = [
        f"pairs: {report['pairs']}  agreed: {report['agreed']}  agreement: {rate_s}",
        f"unpaired: python={report['unpaired_python']} rust={report['unpaired_rust']}",
        f"divergences: {len(report['divergences'])}",
    ]
    for d in report["divergences"]:
        lines.append(
            f"- tick py={d['python_tick_id']} rust={d['rust_tick_id']} "
            f"fields={','.join(d['fields'])}"
        )
        lines.append(f"    python: {json.dumps(d['python'], sort_keys=True)} "
                     f"inputs_hash={d['python_inputs_hash']}")
        lines.append(f"    rust:   {json.dumps(d['rust'], sort_keys=True)} "
                     f"inputs_hash={d['rust_inputs_hash']}")
    lines.append(f"breaker_states: {json.dumps(report['breaker_states'], sort_keys=True)}")
    lines.append(f"breaker_mismatches: {len(report['breaker_mismatches'])}")
    for m in report["breaker_mismatches"]:
        lines.append(
            f"- tick py={m['python_tick_id']} rust={m['rust_tick_id']} "
            f"python={json.dumps(m['python'], sort_keys=True)} "
            f"rust={json.dumps(m['rust'], sort_keys=True)}"
        )
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--shadow", default=DEFAULT_SHADOW, help="shared shadow.jsonl")
    ap.add_argument("--python", help="Python-only shadow log (pair with --rust)")
    ap.add_argument("--rust", help="Rust-only shadow log (pair with --python)")
    ap.add_argument("--json", action="store_true", help="print JSON")
    args = ap.parse_args(argv)
    if bool(args.python) != bool(args.rust):
        ap.error("--python and --rust must be given together")
    if args.python:
        pairs, upy, urs = pair_separate(read_rows(args.python), read_rows(args.rust))
    else:
        pairs, upy, urs = pair_shared(read_rows(args.shadow))
    report = build_report(pairs, upy, urs)
    print(json.dumps(report, indent=2, sort_keys=True) if args.json else format_report(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
