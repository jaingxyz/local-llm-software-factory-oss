"""Factory learning loop — advisor.

Recommends engine, expected rounds, and up to 8 approved lessons (highest evidence first).
- Respects allowlist: agy, hermes, strands
- Class-P rule: never agy for class P
- With too little data (<3 similar cards), falls back to current defaults
- Injects only approved lessons
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional, Set, Union

from factory.flags import REPO_ROOT, get_flag
from factory.learn.history import (
    CardOutcome,
    _classify_card_kind,
    default_jobs_dir,
    default_tasks_dir,
    parse_history,
)
from factory.learn.lessons import MAX_INJECTED_LESSONS, get_approved_lessons, load_lessons

ENGINE_ALLOWLIST = ["hermes", "strands", "claude"]
MIN_SIMILAR_CARDS = 3


@dataclass
class Advice:
    """Routing and lesson advisory for a factory card."""
    card: str
    recommended_engine: str
    expected_rounds: float
    lessons: List[str] = field(default_factory=list)
    data_class: str = "class-O"
    card_kind: str = "general"
    fallback: bool = False
    reason: str = ""
    prompt_addition: str = ""
    # factory-110: ids of the injected lessons, logged in the advice row so the
    # record-outcome auto-approve/retire rules can tell which cards received which lesson.
    lesson_ids: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _format_lessons_prompt(lessons: List[str]) -> str:
    """Format approved lessons under the 'Lessons from past cards' header."""
    if not lessons:
        return ""
    lines = ["## Lessons from past cards"]
    for l in lessons:
        lines.append(f"- {l}")
    return "\n".join(lines)


def advise(
    card: str,
    data_class: Optional[str] = None,
    card_kind: Optional[str] = None,
    history: Optional[Union[Dict[str, CardOutcome], List[CardOutcome]]] = None,
    lessons_path: Optional[str] = None,
    jobs_dir: Optional[str] = None,
    tasks_dir: Optional[str] = None,
    flags_path: Optional[str] = None,
    state_dir: Optional[str] = None,
    decisions_path: Optional[str] = None,
) -> Advice:
    """Generate routing and lesson advice for a card."""
    jobs_dir = jobs_dir or default_jobs_dir()
    tasks_dir = tasks_dir or default_tasks_dir()
    state_dir = state_dir or os.path.join(REPO_ROOT, "state", "learn")
    lessons_path = lessons_path or os.path.join(state_dir, "lessons.json")
    decisions_path = decisions_path or os.path.join(state_dir, "decisions.jsonl")

    # 1. Determine data class
    if not data_class and os.path.exists(decisions_path):
        try:
            with open(decisions_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    row = json.loads(line)
                    if row.get("card") == card and row.get("data_class"):
                        dc = str(row.get("data_class", ""))
                        if "p" in dc.lower():
                            data_class = "class-P"
                            break
                        elif not data_class:
                            data_class = dc
        except Exception:
            pass

    if not data_class:
        # Check task spec
        task_file = os.path.join(tasks_dir, f"{card}.md")
        if os.path.exists(task_file):
            try:
                with open(task_file, "r", encoding="utf-8") as f:
                    content = f.read()
                if re.search(r"\bdata\s+class\s*:\s*p\b", content, re.IGNORECASE):
                    data_class = "class-P"
                elif re.search(r"\bdata\s+class\s*:\s*o\b", content, re.IGNORECASE):
                    data_class = "class-O"
            except Exception:
                pass

    if not data_class:
        try:
            from factory.runner.preflight import _get_data_class
            candidate_wt = os.path.expanduser(f"~/code/factory-wt/{card}")
            if os.path.isdir(candidate_wt):
                data_class = _get_data_class(candidate_wt)
        except Exception:
            pass

    is_class_p = bool(data_class and ("class-p" in data_class.lower() or data_class.strip().upper() == "P"))
    norm_data_class = "class-P" if is_class_p else "class-O"

    # 2. Determine allowed engines
    allowed_engines = [e for e in ENGINE_ALLOWLIST if not (is_class_p and e in ("agy", "claude"))]

    # 3. Default fallback values
    default_engine = get_flag("engine", "hermes", flags_path, allowed=("hermes", "strands"))
    if is_class_p and default_engine == "agy":
        default_engine = "strands"
    if default_engine not in allowed_engines:
        default_engine = allowed_engines[0]
    default_rounds = 2.0

    # 4. Load history and determine card kind
    if history is None:
        history_map = parse_history(
            jobs_dir=jobs_dir,
            decisions_path=decisions_path,
            tasks_dir=tasks_dir,
            state_dir=state_dir,
        )
        history_list = list(history_map.values())
    elif isinstance(history, dict):
        history_list = list(history.values())
    else:
        history_list = list(history)

    if not card_kind:
        # Check if card is already known or classify
        matched = [h for h in history_list if h.card == card]
        if matched and matched[0].card_kind:
            card_kind = matched[0].card_kind
        else:
            card_kind = _classify_card_kind(card, [], [])

    # Filter similar cards by kind with engine outcome (excluding the current card itself)
    similar_cards = [
        h for h in history_list
        if h.card != card and h.card_kind == card_kind and bool(h.engine_per_round)
    ]

    # 5. Evaluate if sufficient data exists (< 3 cards => fallback)
    if len(similar_cards) < MIN_SIMILAR_CARDS:
        recommended_engine = default_engine
        expected_rounds = default_rounds
        fallback = True
        reason = f"insufficient data ({len(similar_cards)} < {MIN_SIMILAR_CARDS} similar cards); falling back to defaults"
    else:
        # Load kind statistics from lessons.json or compute directly
        lessons_data = load_lessons(lessons_path)
        kind_stats = lessons_data.get("by_kind", {}).get(card_kind, {})

        best_engine = default_engine
        best_score = -1.0
        best_med_rounds = default_rounds
        found_viable = False

        for eng in allowed_engines:
            stats = kind_stats.get(eng)
            if stats and stats.get("total", 0) > 0:
                s_rate = stats.get("success_rate", 0.0)
                m_rounds = stats.get("median_rounds") or default_rounds
                # Tie-breaker: prefer higher success rate, then lower median rounds
                score = s_rate * 100.0 - m_rounds
                if score > best_score:
                    best_score = score
                    best_engine = eng
                    best_med_rounds = m_rounds
                    found_viable = True

        if found_viable:
            recommended_engine = best_engine
            expected_rounds = float(best_med_rounds)
            fallback = False
            reason = f"recommended based on {len(similar_cards)} similar cards of kind '{card_kind}'"
        else:
            recommended_engine = default_engine
            expected_rounds = default_rounds
            fallback = True
            reason = f"no viable engine stats for kind '{card_kind}'; using defaults"

    # Strictly enforce class-P safety constraint
    if is_class_p and recommended_engine == "agy":
        recommended_engine = "strands"

    # 6. Approved lessons: at most 8, highest evidence first (get_approved_lessons sorts).
    approved = [item for item in get_approved_lessons(lessons_path) if item.get("text")]
    injected = approved[:MAX_INJECTED_LESSONS]
    lesson_texts = [item["text"] for item in injected]
    lesson_ids = [str(item.get("id", "")) for item in injected]
    prompt_addition = _format_lessons_prompt(lesson_texts)

    return Advice(
        card=card,
        recommended_engine=recommended_engine,
        expected_rounds=expected_rounds,
        lessons=lesson_texts,
        lesson_ids=lesson_ids,
        data_class=norm_data_class,
        card_kind=card_kind,
        fallback=fallback,
        reason=reason,
        prompt_addition=prompt_addition,
    )
