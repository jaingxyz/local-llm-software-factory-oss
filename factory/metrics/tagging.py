"""Engine/card/round tags for model calls (factory-59).

Rapid-MLX :8000 does not record caller metadata in serve.log (it logs only
method, model, and token counts), so attribution rides on the request:

* **Headers** (preferred, for clients we control, e.g. Strands)::

      X-Factory-Engine: strands
      X-Factory-Card:   factory-59-engine-token-attribution
      X-Factory-Round:  2

* **Path prefix** (for clients that only let you set ``base_url``, e.g.
  Hermes, chat, agy)::

      http://127.0.0.1:18000/tag/<engine>/<card|->/<round|->/v1

The token-ledger proxy (``factory.metrics.proxy``) reads either form,
strips the tags, and forwards the request unchanged to :8000.  A call with
no tags is still forwarded and recorded with ``engine="unknown"``: missing
attribution is a labelled gap, never a guess.
"""

from __future__ import annotations

import os
import re
import urllib.parse

ENGINE_HEADER = "X-Factory-Engine"
CARD_HEADER = "X-Factory-Card"
ROUND_HEADER = "X-Factory-Round"
# Short aliases accepted on input (never emitted).
LEGACY_HEADERS = {"X-Engine": ENGINE_HEADER, "X-Card": CARD_HEADER, "X-Round": ROUND_HEADER}
TAG_HEADERS = (ENGINE_HEADER, CARD_HEADER, ROUND_HEADER, *LEGACY_HEADERS)

# Engines the ledger knows.  Anything else is recorded as "unknown" with the
# raw label kept in ``engine_label`` so it is visible, not silently merged.
KNOWN_ENGINES = ("hermes", "strands", "chat", "reviewer", "agy", "claude", "cloud", "unknown")
# Callers expected to hit :8000; an expected engine with zero ledger rows is a gap.
EXPECTED_ENGINES = ("hermes", "strands", "chat", "reviewer", "agy")

_CARD_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_PROMPT_RE = re.compile(r"^(?P<card>.+)\.r(?P<round>\d+)\.prompt$")
_PATH_TAG_RE = re.compile(r"^/tag/(?P<engine>[^/]+)/(?P<card>[^/]+)/(?P<round>[^/]+)(?P<rest>/.*)?$")


def normalize_engine(raw: str | None) -> tuple[str, str | None]:
    """Return ``(engine, label)``: a known engine name, or ``("unknown", raw)``."""
    if not raw:
        return "unknown", None
    e = raw.strip().lower()
    if e == "antigravity":
        e = "agy"
    if e in ("qwen", "qwen_local"):
        e = "hermes"
    if e in KNOWN_ENGINES:
        return e, None
    return "unknown", raw.strip()[:64]


def normalize_card(raw: str | None) -> str | None:
    if raw is None:
        return None
    c = raw.strip()
    if not c or c == "-" or not _CARD_RE.match(c):
        return None
    return c


def normalize_round(raw: object) -> int | None:
    if raw is None or raw == "-" or raw == "":
        return None
    try:
        n = int(str(raw).strip())
    except ValueError:
        return None
    return n if 0 <= n < 10_000 else None


def tag_headers(engine: str, card: str | None = None, round_num: int | None = None) -> dict[str, str]:
    """Headers a client should send so the proxy can attribute the call."""
    h = {ENGINE_HEADER: engine}
    if card:
        h[CARD_HEADER] = card
    if round_num is not None:
        h[ROUND_HEADER] = str(round_num)
    return h


def tagged_base_url(proxy_url: str, engine: str, card: str | None = None,
                    round_num: int | None = None, suffix: str = "/v1") -> str:
    """Path-prefix form for clients that can only set a base URL."""
    c = urllib.parse.quote(card, safe="") if card else "-"
    r = str(round_num) if round_num is not None else "-"
    return f"{proxy_url.rstrip('/')}/tag/{urllib.parse.quote(engine, safe='')}/{c}/{r}{suffix}"


def parse_path_tags(path: str) -> tuple[dict[str, str] | None, str]:
    """Split ``/tag/<engine>/<card>/<round>/rest`` into (tags, ``/rest``).

    Returns ``(None, path)`` when the path carries no tag prefix.
    """
    m = _PATH_TAG_RE.match(path.split("?", 1)[0])
    if not m:
        return None, path
    query = ("?" + path.split("?", 1)[1]) if "?" in path else ""
    tags = {k: urllib.parse.unquote(m.group(k)) for k in ("engine", "card", "round")}
    return tags, (m.group("rest") or "/") + query


def infer_card_round(prompt_path: str | None = None) -> tuple[str | None, int | None]:
    """Card/round for the current process.

    ``FACTORY_CARD`` / ``FACTORY_ROUND`` win; otherwise the job prompt file
    name ``<card>.r<N>.prompt`` (as written by factory-job.sh) is parsed.
    """
    card = normalize_card(os.environ.get("FACTORY_CARD"))
    rnd = normalize_round(os.environ.get("FACTORY_ROUND"))
    if prompt_path and (card is None or rnd is None):
        m = _PROMPT_RE.match(os.path.basename(prompt_path))
        if m:
            card = card or normalize_card(m.group("card"))
            rnd = rnd if rnd is not None else normalize_round(m.group("round"))
    return card, rnd
