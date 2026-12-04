"""Self-tuning digest: the "Self-tuning recommendations" section (factory-43h4).

Builds a markdown section with, per engine: recommended cap + source, the cap
actually in force, n, approve rate, OOM rate and why, plus the engine
preference ranking from ``tuner.learn()``.

The section goes into the factory digest when one exists (``$FACTORY_DIGEST``
or ``<state>/factory-digest.md``); otherwise into
``<state>/self-tuning-digest.md``.  ``<state>`` is ``$HERMES_HOME/state``
unless an explicit state dir is passed.  The section is replaced in place,
every other section is kept.  No webhook, no network.

Public API:
  - ``engine_static_caps()``: the caps engines actually use today.
  - ``engine_rates(rows, window=200)``: per-engine total/approve/OOM rates.
  - ``build_section(recommendations, rows, applied_caps=None)``
  - ``digest_target(state_dir=None)``: path the section is written to.
  - ``write_digest_section(recommendations, rows=(), state_dir=None)``
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from factory.selftune.paths import hermes_home
from factory.selftune.tuner import EngineRecommendation, _is_approved, _is_oom

SECTION_HEADING = "## Self-tuning recommendations"
DEFAULT_WINDOW = 200  # same window as tuner.learn()


# ---------------------------------------------------------------------------
# Caps in force
# ---------------------------------------------------------------------------

def _strands_token_cap() -> int:
    """STRANDS_TOKEN_CAP exactly as factory/engine/strands_session.py parses it.

    Not imported from strands_session: that module pulls in the Strands SDK.
    tests/test_selftune_shadow.py checks the two stay equal.
    """
    try:
        return int(os.environ.get("STRANDS_TOKEN_CAP", "65536"))
    except ValueError:
        return 65536


def engine_static_caps() -> Dict[str, int]:
    """Prompt-token caps the engines actually enforce today, keyed by engine.

    Only strands has a configured cap (factory-43d TokenCapHook,
    ``STRANDS_TOKEN_CAP``; <= 0 disables it).  hermes, agy and claude have no
    prompt-token cap, so they are absent and ``learn()`` reports
    ``cap_source="none"`` for them until enough samples exist.
    """
    cap = _strands_token_cap()
    return {"strands": cap} if cap > 0 else {}


# ---------------------------------------------------------------------------
# Rates
# ---------------------------------------------------------------------------

def engine_rates(
    rows: Sequence[Dict[str, Any]], window: int = DEFAULT_WINDOW
) -> Dict[str, Dict[str, Any]]:
    """Per-engine ``{total, approved, oom, approve_rate, oom_rate}`` over the
    last *window* rows, with the tuner's own outcome rules
    (``_is_approved`` / ``_is_oom``).  Rates are ``None`` when total is 0."""
    sliced = list(rows)[-window:] if window > 0 else list(rows)
    out: Dict[str, Dict[str, Any]] = {}
    for row in sliced:
        eng = row.get("engine")
        if not eng:
            continue
        st = out.setdefault(eng, {"total": 0, "approved": 0, "oom": 0})
        st["total"] += 1
        if _is_oom(row):
            st["oom"] += 1
        elif _is_approved(row):
            st["approved"] += 1
    for st in out.values():
        st["approve_rate"] = round(st["approved"] / st["total"], 3)
        st["oom_rate"] = round(st["oom"] / st["total"], 3)
    return out


def _pct(rate: Optional[float]) -> str:
    return "n/a" if rate is None else f"{rate * 100:.0f}%"


# ---------------------------------------------------------------------------
# Section
# ---------------------------------------------------------------------------

def build_section(
    recommendations: List[EngineRecommendation],
    rows: Sequence[Dict[str, Any]] = (),
    applied_caps: Optional[Dict[str, int]] = None,
    tuned_caps: Optional[Dict[str, int]] = None,
) -> str:
    """Return the "Self-tuning recommendations" markdown section.

    *tuned_caps* is None in shadow; with ``self_tuning: on`` it is the caps the
    apply path put in force (``{}`` = static caps).
    """
    applied = engine_static_caps() if applied_caps is None else applied_caps
    rates = engine_rates(rows)
    lines: List[str] = [SECTION_HEADING, ""]
    if not recommendations:
        lines += ["No recommendations (no telemetry and no configured caps).", ""]
        return "\n".join(lines)

    if tuned_caps is None:
        lines.append("Shadow only: nothing below is applied (`self_tuning: shadow`).")
    else:
        tuned = ", ".join(f"{e}={c}" for e, c in sorted(tuned_caps.items())) or "none (static caps)"
        lines.append(f"`self_tuning: on`: tuned caps in force: {tuned}. "
                     "Rollback: set `self_tuning: shadow`.")
    lines.append("")
    ranked = [r.engine for r in recommendations if r.cap_source == "learned"]
    low = [r.engine for r in recommendations if r.cap_source != "learned"]
    pref = " > ".join(ranked) if ranked else "none yet (no engine has enough samples)"
    lines.append(f"**Engine preference**: {pref}")
    if low:
        lines.append(f"(low-sample, unranked: {', '.join(low)})")
    lines.append("")
    lines.append("| engine | cap | source | in force | n | approve | OOM | why |")
    lines.append("|---|---|---|---|---|---|---|---|")
    for r in recommendations:
        st = rates.get(r.engine, {})
        total = st.get("total", 0)
        cap = "-" if r.cap is None else str(r.cap)
        cur = applied.get(r.engine)
        cur_s = "none" if cur is None else str(cur)
        why = r.why.replace("|", "\\|")
        lines.append(
            f"| {r.engine} | {cap} | {r.cap_source} | {cur_s} | {r.n} "
            f"| {_pct(st.get('approve_rate'))} ({st.get('approved', 0)}/{total}) "
            f"| {_pct(st.get('oom_rate'))} ({st.get('oom', 0)}/{total}) | {why} |"
        )
    lines.append("")
    return "\n".join(lines)


def digest_target(state_dir: Optional[str] = None) -> Path:
    """The existing factory digest if there is one, else the self-tuning digest."""
    sd = Path(state_dir) if state_dir else hermes_home() / "state"
    env = os.environ.get("FACTORY_DIGEST")
    for cand in ([Path(env)] if env else []) + [sd / "factory-digest.md"]:
        if cand.is_file():
            return cand
    return sd / "self-tuning-digest.md"


def replace_section(existing: str, section: str) -> str:
    """Replace our section in *existing* (keeping every other section), or append it."""
    idx = existing.find(SECTION_HEADING)
    if idx == -1:
        if not existing.strip():
            return section
        return existing.rstrip("\n") + "\n\n" + section
    rest = existing[idx:]
    nxt = rest.find("\n## ", 1)
    tail = "" if nxt == -1 else rest[nxt + 1:]
    body = section if section.endswith("\n") else section + "\n"
    return existing[:idx] + body + ("\n" + tail if tail else "")


def write_digest_section(
    recommendations: List[EngineRecommendation],
    rows: Sequence[Dict[str, Any]] = (),
    *,
    state_dir: Optional[str] = None,
    applied_caps: Optional[Dict[str, int]] = None,
    tuned_caps: Optional[Dict[str, int]] = None,
) -> Optional[Path]:
    """Write (replace in place) the section; return the path, or None on error.

    Never raises on I/O errors: the runner must not fail because of the digest.
    """
    try:
        path = digest_target(state_dir)
        section = build_section(recommendations, rows, applied_caps, tuned_caps)
        existing = path.read_text(encoding="utf-8") if path.exists() else ""
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(replace_section(existing, section), encoding="utf-8")
        os.replace(tmp, path)
        return path
    except (OSError, TypeError, ValueError):
        return None
