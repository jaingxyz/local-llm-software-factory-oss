"""Per-engine cap tuner and engine-policy interface (factory-43h3).

Pure learner: ``learn(rows, static_caps, min_samples=5, pct=90, margin=0.10,
window=200)`` reads telemetry rows, computes per-engine caps from successful
prompt-token peaks, and returns a list of ``EngineRecommendation`` objects.

EnginePolicy interface:
  - ``EnginePolicy`` abstract base (rank, recommend).
  - ``RulesPolicy`` default implementation (uses tuner.learn).
  - ``BanditPolicy`` L1b epsilon-greedy shadow bandit (factory-48b).

No I/O, no LLM calls — pure data transformation.
"""
from __future__ import annotations

import math
import random
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple


# ---------------------------------------------------------------------------
# Data types
# ---------------------------------------------------------------------------

@dataclass
class EngineRecommendation:
    """One recommendation for a single engine."""

    engine: str
    cap: Optional[int]  # None when cap_source == "none"
    why: str
    n: int  # number of successful samples used
    cap_source: str  # "learned" | "static" | "none"


@dataclass
class _EngineStats:
    """Aggregated stats for one engine."""

    engine: str
    total: int = 0
    success: int = 0
    oom: int = 0
    success_tokens: List[int] = field(default_factory=list)
    oom_tokens: List[int] = field(default_factory=list)
    durations: List[float] = field(default_factory=list)
    insufficient: bool = False


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def learn(
    rows: Sequence[Dict[str, Any]],
    static_caps: Dict[str, int],
    min_samples: int = 5,
    pct: float = 90.0,
    margin: float = 0.10,
    window: int = 200,
) -> List[EngineRecommendation]:
    """Compute per-engine cap recommendations from telemetry rows.

    Parameters
    ----------
    rows :
        Telemetry rows (schema v1 from ``telemetry.py``).  Only the last
        *window* rows are considered.
    static_caps :
        Fallback caps keyed by engine name (used when < *min_samples*
        successful samples exist).
    min_samples :
        Minimum successful samples needed to produce a learned cap.
    pct :
        Percentile (0-100) of successful prompt-token peaks to use.
    margin :
        Safety margin subtracted from the percentile cap (0.10 = 10 %).
    window :
        Only the last *window* rows (rows are oldest first) are considered.

    Returns
    -------
    List[EngineRecommendation]
        One recommendation per engine seen in *rows* or listed in
        *static_caps*, sorted by approval rate (desc), OOM rate (asc),
        median duration (asc).  Engines with insufficient samples appear
        last in *static_caps* key order, then unknown engines by name.

    A row is a success when ``verdict`` is ``APPROVE`` (case-insensitive) and
    it is not an OOM; it is an OOM when ``crash_class`` contains ``oom``
    (``"oom"`` from the 43b classifier, or ``"... (oom)"`` from
    ``classify_failure``), whatever the ``status``.
    """
    # 1. Slice to the last *window* rows.
    sliced = rows[-window:] if len(rows) > window else rows

    # 2. Aggregate per-engine stats.
    stats_map: Dict[str, _EngineStats] = {
        eng: _EngineStats(engine=eng) for eng in static_caps
    }
    for row in sliced:
        eng = row.get("engine")
        if not eng:
            continue
        if eng not in stats_map:
            stats_map[eng] = _EngineStats(engine=eng)
        st = stats_map[eng]
        st.total += 1

        pt = row.get("prompt_tokens_peak")
        dur = row.get("duration_s")

        if isinstance(dur, (int, float)):
            st.durations.append(float(dur))

        # Determine outcome (real vocabulary: factory-job.sh / hooks.py).
        has_peak = isinstance(pt, int) and not isinstance(pt, bool)
        if _is_oom(row):
            st.oom += 1
            if has_peak:
                st.oom_tokens.append(pt)
        elif _is_approved(row):
            st.success += 1
            if has_peak:
                st.success_tokens.append(pt)

    # Mark engines with insufficient samples.
    for st in stats_map.values():
        st.insufficient = len(st.success_tokens) < min_samples

    # 3. Rank engines: sufficient ones by approval rate desc, OOM rate asc,
    #    median duration asc; insufficient ones appended in static_caps order.
    sufficient = []
    insufficient_list: List[_EngineStats] = []
    for st in stats_map.values():
        if st.insufficient:
            insufficient_list.append(st)
        else:
            sufficient.append(st)

    def _rank_key(st: _EngineStats) -> tuple:
        approval = st.success / st.total if st.total else 0.0
        oom_rate = st.oom / st.total if st.total else 0.0
        med_dur = _median(st.durations) if st.durations else 0.0
        return (
            -approval,
            oom_rate,
            med_dur,
            st.engine,  # tie-break by name
        )

    sufficient.sort(key=_rank_key)

    # Append insufficient engines in static_caps key order, unknown ones after.
    static_order = {eng: i for i, eng in enumerate(static_caps)}
    insufficient_sorted = sorted(
        insufficient_list,
        key=lambda st: (static_order.get(st.engine, len(static_order)), st.engine),
    )

    ranked = sufficient + insufficient_sorted

    # 4. Build recommendations.
    recommendations: List[EngineRecommendation] = []
    for st in ranked:
        if st.insufficient:
            # Fallback to static cap; no cap at all when none is configured.
            cap = static_caps.get(st.engine)
            reason = (f"only {len(st.success_tokens)} successful samples, "
                      f"need {min_samples}")
            recommendations.append(
                EngineRecommendation(
                    engine=st.engine,
                    cap=cap,
                    why=f"static cap ({reason})" if cap is not None
                        else f"no cap ({reason}, no static cap)",
                    n=len(st.success_tokens),
                    cap_source="static" if cap is not None else "none",
                )
            )
        else:
            rec = _compute_learned_cap(
                st.engine,
                st.success_tokens, st.oom_tokens, pct, margin, min_samples
            )
            recommendations.append(rec)

    return recommendations


def _compute_learned_cap(
    engine: str,
    success_tokens: List[int],
    oom_tokens: List[int],
    pct: float,
    margin: float,
    min_samples: int,
) -> EngineRecommendation:
    """Compute a learned cap from success/oom token peaks.

    Cap = nearest-rank p90 of successful prompt-token peaks * (1 - margin),
    floored to 1024, clamped below 0.9 * lowest OOM'd peak.
    """
    if not success_tokens:
        # Should not happen (insufficient check above), but handle gracefully.
        return EngineRecommendation(
            engine=engine, cap=0, why="no successful samples", n=0, cap_source="learned"
        )

    p90 = _percentile(success_tokens, pct)
    margined = int(math.floor(p90 * (1.0 - margin)))

    # Floor to 1024.
    floored = margined < 1024
    raw_cap = max(margined, 1024)

    # Clamp below 0.9 * lowest OOM'd peak (if any OOMs exist).
    clamped = False
    if oom_tokens:
        lowest_oom = min(oom_tokens)
        clamp_floor = int(math.floor(0.9 * lowest_oom))
        if raw_cap > clamp_floor:
            raw_cap = clamp_floor
            clamped = True

    why = f"p{pct:g}={p90} * (1-{margin * 100:g}%) = {margined}"
    if floored:
        why += " (floored to 1024)"
    if clamped:
        why += f" (clamped to 0.9*{lowest_oom}={clamp_floor})"
    why += f", n={len(success_tokens)}"

    return EngineRecommendation(
        engine=engine,
        cap=raw_cap,
        why=why,
        n=len(success_tokens),
        cap_source="learned",
    )


# ---------------------------------------------------------------------------
# Utility helpers (pure, no I/O)
# ---------------------------------------------------------------------------

def _is_oom(row: Dict[str, Any]) -> bool:
    """True when the row's ``crash_class`` marks an OOM, whatever the status."""
    return "oom" in str(row.get("crash_class") or "").lower()


def _is_approved(row: Dict[str, Any]) -> bool:
    """True when the reviewer approved the round (``verdict == APPROVE``)."""
    return str(row.get("verdict") or "").strip().upper() == "APPROVE"


def _percentile(values: List[int], pct: float) -> int:
    """Nearest-rank percentile of *values* at *pct* (0-100).

    Uses the nearest-rank method: rank = ceil(pct/100 * N), 1-indexed.
    """
    if not values:
        return 0
    sorted_vals = sorted(values)
    n = len(sorted_vals)
    rank = int(math.ceil(pct / 100.0 * n))
    rank = max(1, min(rank, n))  # clamp to [1, n]
    return sorted_vals[rank - 1]


def _median(values: List[float]) -> float:
    """Median of *values*; 0.0 when empty."""
    if not values:
        return 0.0
    s = sorted(values)
    n = len(s)
    if n % 2 == 1:
        return s[n // 2]
    return (s[n // 2 - 1] + s[n // 2]) / 2.0


# ---------------------------------------------------------------------------
# EnginePolicy interface
# ---------------------------------------------------------------------------

class EnginePolicy:
    """Abstract interface for engine selection policies."""

    @property
    def name(self) -> str:
        raise NotImplementedError

    def rank(self, rows: Sequence[Dict[str, Any]]) -> List[str]:
        """Return engine names ranked by preference (most preferred first)."""
        raise NotImplementedError

    def recommend(self, rows: Sequence[Dict[str, Any]]) -> List[EngineRecommendation]:
        """Return per-engine cap recommendations."""
        raise NotImplementedError


class RulesPolicy(EnginePolicy):
    """Default policy: uses ``learn()`` with configurable parameters."""

    def __init__(
        self,
        min_samples: int = 5,
        pct: float = 90.0,
        margin: float = 0.10,
        window: int = 200,
        static_caps: Optional[Dict[str, int]] = None,
    ) -> None:
        self.min_samples = min_samples
        self.pct = pct
        self.margin = margin
        self.window = window
        self.static_caps = static_caps or {}

    @property
    def name(self) -> str:
        return "rules"

    def rank(self, rows: Sequence[Dict[str, Any]]) -> List[str]:
        """Return engine names ranked by preference."""
        recs = self.recommend(rows)
        return [r.engine for r in recs]

    def recommend(
        self, rows: Sequence[Dict[str, Any]]
    ) -> List[EngineRecommendation]:
        """Compute recommendations using ``learn()``."""
        recs = learn(
            rows,
            self.static_caps,
            min_samples=self.min_samples,
            pct=self.pct,
            margin=self.margin,
            window=self.window,
        )
        return recs


# ---------------------------------------------------------------------------
# L1b contextual bandit (factory-48b): shadow only
# ---------------------------------------------------------------------------

#: Engines the bandit may score (card engine allowlist).
BANDIT_ARMS: Tuple[str, ...] = ("hermes", "strands", "agy", "claude")
#: Engines that share the local :8000 server (excluded when headroom ok=False).
BANDIT_LOCAL_ENGINES: Tuple[str, ...] = ("hermes", "strands")
#: Engines that can spend paid budget (Antigravity AI-credit overage,
#: cost-caps.yaml ``paid_paths.antigravity_ai_credits_overage``).  Claude via
#: the local CLI is an included subscription, not a paid path.
BANDIT_PAID_ENGINES: Tuple[str, ...] = ("agy",)
_CLASS_O = ("o", "class-o", "class_o")
_ENGINE_ALIASES = {"antigravity": "agy"}


def _canon_engine(engine: Any) -> str:
    e = str(engine or "").strip().lower()
    return _ENGINE_ALIASES.get(e, e)


def is_class_o(data_class: Any) -> bool:
    """True only for an explicit class-O spelling.  Fail-closed: anything else
    (P, empty, missing, typo) is treated as class-P."""
    return str(data_class or "").strip().lower() in _CLASS_O


def _row_success(row: Dict[str, Any]) -> bool:
    """Reward for one labeled L0 row (same rule as the S5 decider's _is_success)."""
    rc = row.get("tests_rc")
    verdict = str(row.get("claude_verdict") or "").upper()
    if rc is not None and rc != 0:
        return False
    if verdict in ("CHANGES_REQUESTED", "REJECT", "REJECTED", "FAIL", "FAILED"):
        return False
    if verdict in ("APPROVE", "APPROVED", "MERGE", "PASS", "OK"):
        return True
    return rc == 0


@dataclass(frozen=True)
class BanditContext:
    """Routing context the bandit filters on (one per card round)."""

    data_class: Optional[str]
    breaker_states: Dict[str, str] = field(default_factory=dict)
    killed: bool = False
    paid_budget_usd: float = 0.0
    antigravity_enabled: bool = False
    headroom_ok: Optional[bool] = None


@dataclass(frozen=True)
class ArmStats:
    """Labeled-row counts for one arm."""

    engine: str
    n: int
    successes: int

    @property
    def mean(self) -> float:
        """Laplace-smoothed success rate: an unseen arm scores 0.5."""
        return (self.successes + 1) / (self.n + 2)


@dataclass(frozen=True)
class BanditChoice:
    """One shadow pick.  ``engine`` is None when no arm survives the filters."""

    engine: Optional[str]
    pool: Tuple[str, ...]
    excluded: Dict[str, str]
    explored: bool
    filtered: Optional[str]  # None | "class-P" | "empty-pool"
    reason: str


class BanditPolicy(EnginePolicy):
    """Pure-Python epsilon-greedy contextual bandit (factory-48b, plan v3 §12.6 L1b).

    Why not Vowpal Wabbit: four arms and a few hundred labeled rows do not
    justify a compiled dependency; a smoothed epsilon-greedy over L0 labeled
    rows (``factory.learn.decisions.join_to_labeled``) is enough for a shadow
    soak, needs no training job and is deterministic under a seeded RNG.

    Context enters as hard filters on the arm pool (``eligible``), in order:

      1. data class: only explicit class-O cards participate; class-P (and
         anything not explicitly O) gets no pick.  Only class-O history rows
         are learned from.
      2. kill switch: pool limited to local routes (``killswitch.LOCAL_ROUTES``).
      3. budget: paid engines (``BANDIT_PAID_ENGINES``) need ``paid_budget_usd > 0``.
      4. antigravity flag off => no agy (decider rule 3).
      5. breaker open or half_open => engine excluded.
      6. headroom ok=False => local coders excluded (decider rule 7).

    Pure: no I/O, no flag reads.  The ``bandit`` flag is enforced by the
    caller (``factory.learn.bandit_shadow``); this class never routes.
    """

    def __init__(self, epsilon: float = 0.10,
                 arms: Sequence[str] = BANDIT_ARMS) -> None:
        self.epsilon = max(0.0, min(1.0, float(epsilon)))
        self.arms: Tuple[str, ...] = tuple(dict.fromkeys(_canon_engine(a) for a in arms))

    @property
    def name(self) -> str:
        return "bandit"

    # -- learning --------------------------------------------------------

    def stats(self, rows: Sequence[Dict[str, Any]]) -> Dict[str, ArmStats]:
        """Per-arm counts from labeled L0 rows; non-class-O rows are ignored."""
        n: Dict[str, int] = {a: 0 for a in self.arms}
        ok: Dict[str, int] = {a: 0 for a in self.arms}
        for row in rows:
            if not isinstance(row, dict) or not is_class_o(row.get("data_class")):
                continue
            eng = _canon_engine(row.get("engine"))
            if eng not in n:
                continue
            n[eng] += 1
            ok[eng] += 1 if _row_success(row) else 0
        return {a: ArmStats(a, n[a], ok[a]) for a in self.arms}

    def rank(self, rows: Sequence[Dict[str, Any]]) -> List[str]:
        """Arms by smoothed success rate desc (ties keep arm order)."""
        st = self.stats(rows)
        return sorted(self.arms, key=lambda a: -st[a].mean)

    def recommend(self, rows: Sequence[Dict[str, Any]]) -> List[EngineRecommendation]:
        """Ranked arms; the bandit never proposes a cap (``cap_source='none'``)."""
        st = self.stats(rows)
        return [
            EngineRecommendation(
                engine=a, cap=None, n=st[a].n, cap_source="none",
                why=f"bandit mean={st[a].mean:.3f} ({st[a].successes}/{st[a].n})",
            )
            for a in self.rank(rows)
        ]

    # -- context filters + pick -----------------------------------------

    def eligible(self, ctx: BanditContext) -> Tuple[Tuple[str, ...], Dict[str, str], Optional[str]]:
        """Return ``(pool, excluded {engine: why}, filtered)`` for *ctx*."""
        if not is_class_o(ctx.data_class):
            return (), {a: "class-P" for a in self.arms}, "class-P"
        from factory.s0.killswitch import LOCAL_ROUTES

        breakers = {_canon_engine(k): str(v) for k, v in (ctx.breaker_states or {}).items()}
        pool: List[str] = []
        excluded: Dict[str, str] = {}
        for a in self.arms:
            if ctx.killed and a not in LOCAL_ROUTES:
                excluded[a] = "kill switch"
            elif a in BANDIT_PAID_ENGINES and not ctx.paid_budget_usd > 0:
                excluded[a] = "budget $0"
            elif a == "agy" and not ctx.antigravity_enabled:
                excluded[a] = "antigravity off"
            elif breakers.get(a) in ("open", "half_open"):
                excluded[a] = f"breaker {breakers[a]}"
            elif ctx.headroom_ok is False and a in BANDIT_LOCAL_ENGINES:
                excluded[a] = "headroom insufficient"
            else:
                pool.append(a)
        return tuple(pool), excluded, (None if pool else "empty-pool")

    def choose(self, rows: Sequence[Dict[str, Any]], ctx: BanditContext,
               rng: Optional[random.Random] = None) -> BanditChoice:
        """Epsilon-greedy pick over the filtered pool (shadow only)."""
        pool, excluded, filtered = self.eligible(ctx)
        if filtered:
            return BanditChoice(None, pool, excluded, False, filtered,
                                f"no pick: {filtered}")
        rng = rng or random.Random()
        st = self.stats(rows)
        if rng.random() < self.epsilon:
            pick = pool[rng.randrange(len(pool))]
            return BanditChoice(pick, pool, excluded, True, None,
                                f"explore (epsilon={self.epsilon}): {pick}")
        pick = max(pool, key=lambda a: (st[a].mean, -pool.index(a)))
        return BanditChoice(
            pick, pool, excluded, False, None,
            f"greedy: {pick} mean={st[pick].mean:.3f} ({st[pick].successes}/{st[pick].n})",
        )

