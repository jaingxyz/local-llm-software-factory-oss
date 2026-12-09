"""Card size estimate + split rule (plan v3 Step 0, "Split large cards").

Planning rule (docs/card-splitting.md): a card must be expected to finish well under the
45-minute local cap. The estimator is a deliberately simple, explainable heuristic over the
card text; the decider (S5) may replace it later. It is advisory only and never blocks
dispatch on its own: the pipeline/planner gets a SPLIT verdict and the reasons, and decides.

Estimate (minutes on local Qwen, one slot) =
    base 8
  + 4 per file/path mentioned
  + 3 per acceptance/checklist bullet (note: matches any list item; keep context in paragraphs)
  + 6 per distinct concern keyword group hit (ui, api, db/migration, tests, auth, infra, docs;
    note: tests and docs match almost every card, adding +12 min by design)
  + 1 per 150 words of spec
Calibrated loosely against the Oct 24 benchmark (8 of 11 valid runs capped at 45 min, the
capped cards touched 5+ files with 6+ acceptance bullets). Thresholds are module constants in
code (CAP_MINUTES, SPLIT_AT_FRACTION, MAX_FILES, MAX_BULLETS), overridable via estimate() parameters.
"""
from __future__ import annotations
import re
from dataclasses import dataclass, field

CAP_MINUTES = 45
SPLIT_AT_FRACTION = 0.6      # estimate > 27 min => split ("well under" the cap)
MAX_FILES = 4
MAX_BULLETS = 6

_PATH_RE = re.compile(r"(?<![\w/])(?:[\w.-]+/)+[\w.-]+\.\w{1,6}\b|\b[\w-]+\.(?:py|ts|tsx|js|jsx|kt|java|rs|go|swift|sql|ya?ml|json|md|sh|toml)\b")
_BULLET_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)]|\[[ xX]\])\s+", re.M)
CONCERNS = {
    "ui": r"\b(ui|screen|component|css|layout|frontend|view)\b",
    "api": r"\b(api|endpoint|route|handler|rest|graphql)\b",
    "db": r"\b(db|database|schema|migration|sql|table)\b",
    "tests": r"\b(tests?|e2e|pytest|jest|coverage)\b",
    "auth": r"\b(auth|login|oauth|token|permission)\b",
    "infra": r"\b(ci|docker|deploy|launchd|workflow|pipeline)\b",
    "docs": r"\b(readme|docs?|documentation)\b",
}


@dataclass
class SizeEstimate:
    minutes: float
    files: int
    bullets: int
    concerns: list = field(default_factory=list)
    words: int = 0
    split: bool = False
    reasons: list = field(default_factory=list)

    def as_dict(self):
        return self.__dict__.copy()


def estimate(card_text: str, cap_minutes: int = CAP_MINUTES,
             split_fraction: float = SPLIT_AT_FRACTION,
             max_files: int = MAX_FILES, max_bullets: int = MAX_BULLETS) -> SizeEstimate:
    text = card_text or ""
    files = len(set(m.group(0) for m in _PATH_RE.finditer(text)))
    bullets = len(_BULLET_RE.findall(text))
    low = text.lower()
    concerns = sorted(k for k, rx in CONCERNS.items() if re.search(rx, low))
    words = len(text.split())
    minutes = 8 + 4 * files + 3 * bullets + 6 * len(concerns) + words / 150.0
    reasons = []
    limit = cap_minutes * split_fraction
    if minutes > limit:
        reasons.append(f"estimate {minutes:.0f} min > {limit:.0f} min ({split_fraction:.0%} of {cap_minutes}-min cap)")
    if files > max_files:
        reasons.append(f"{files} files > {max_files}")
    if bullets > max_bullets:
        reasons.append(f"{bullets} acceptance bullets > {max_bullets}")
    return SizeEstimate(round(minutes, 1), files, bullets, concerns, words, bool(reasons), reasons)


def main(argv=None):
    import argparse, json, sys
    p = argparse.ArgumentParser(description="Estimate card size; exit 3 if it should be split.")
    p.add_argument("card", nargs="?", help="card markdown file (default stdin)")
    a = p.parse_args(argv)
    if a.card:
        with open(a.card, encoding="utf-8") as fh:
            text = fh.read()
    else:
        text = sys.stdin.read()
    est = estimate(text)
    print(json.dumps(est.as_dict()))
    return 3 if est.split else 0


if __name__ == "__main__":
    raise SystemExit(main())
