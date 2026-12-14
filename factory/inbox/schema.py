"""Decision-file schema for the Hermes inbox (Card 29).

A decision file is plain data: YAML (``.yaml``/``.yml``) or markdown (``.md``) whose
YAML sits in front matter (``---`` ... ``---``) or in the first fenced yaml block.
Only the whitelisted keys below are accepted; anything else rejects the whole file.
Nothing in a decision file is ever executed.

    release: [factory-20, factory-18a..18h]   # move .hold aside and queue these cards
    order: sequential                         # sequential | listed (default listed)
    rebase_to: main                           # only main (factory-job.sh launches on main)
    hold: [factory-31]                        # write tasks/<card>.hold, drop from queue
    priority: [factory-25]                    # move these cards to the head of the queue
    note: "free text, recorded only"          # optional; also from:, id:
"""
from __future__ import annotations

import glob
import os
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

import yaml

ACTIONS = ("release", "hold", "order", "rebase_to", "priority")
INFO_KEYS = ("note", "from", "id")
ORDER_VALUES = ("sequential", "listed")
REBASE_VALUES = ("main",)
EXTENSIONS = (".yaml", ".yml", ".md")
MAX_BYTES = 64 * 1024
MAX_CARDS = 100
MAX_RANGE = 26

_CARD_RE = re.compile(r"^factory-[A-Za-z0-9][A-Za-z0-9_-]{0,80}$")
_RANGE_RE = re.compile(r"^factory-(\d+)([a-z]?)\.\.(?:factory-)?(\d+)([a-z]?)$")
_FENCE_RE = re.compile(r"^```\s*(?:ya?ml)\s*$(.*?)^```\s*$", re.MULTILINE | re.DOTALL)


class InboxError(ValueError):
    """A decision file failed parsing or validation; the message is the reject reason."""


@dataclass
class Decision:
    """A validated decision with card names resolved against tasks/."""
    release: List[str] = field(default_factory=list)
    hold: List[str] = field(default_factory=list)
    priority: List[str] = field(default_factory=list)
    order: str = "listed"
    rebase_to: str = "main"
    info: Dict[str, str] = field(default_factory=dict)

    def summary(self) -> str:
        parts = []
        if self.release:
            parts.append(f"release=[{', '.join(self.release)}] order={self.order} rebase_to={self.rebase_to}")
        if self.hold:
            parts.append(f"hold=[{', '.join(self.hold)}]")
        if self.priority:
            parts.append(f"priority=[{', '.join(self.priority)}]")
        return " ".join(parts)


def extract_yaml(text: str, ext: str) -> str:
    """Return the YAML part of a decision file (whole file for .yaml/.yml)."""
    if ext != ".md":
        return text
    lines = text.splitlines()
    if lines and lines[0].strip() == "---":
        for i in range(1, len(lines)):
            if lines[i].strip() == "---":
                return "\n".join(lines[1:i])
        raise InboxError("markdown front matter has no closing ---")
    m = _FENCE_RE.search(text)
    if m:
        return m.group(1)
    raise InboxError("markdown file has no front matter or ```yaml block")


def parse_text(text: str, ext: str) -> Dict[str, Any]:
    """Parse decision text into a mapping (safe_load only; no tags, no code)."""
    if ext not in EXTENSIONS:
        raise InboxError(f"unsupported file type '{ext or '(none)'}' (use .yaml, .yml or .md)")
    try:
        data = yaml.safe_load(extract_yaml(text, ext))
    except yaml.YAMLError as e:
        raise InboxError(f"invalid YAML: {str(e).splitlines()[0]}")
    if not isinstance(data, dict):
        raise InboxError("decision must be a mapping of action: value")
    return data


def expand_card_refs(value: Any, key: str) -> List[str]:
    """Turn a string or list of card refs (incl. ranges like factory-18a..18h) into names."""
    if isinstance(value, str):
        items = [s.strip() for s in value.split(",")] if "," in value else [value.strip()]
    elif isinstance(value, list):
        items = value
    else:
        raise InboxError(f"{key}: expected a card or a list of cards")
    out: List[str] = []
    for item in items:
        if not isinstance(item, str) or not item.strip():
            raise InboxError(f"{key}: every entry must be a card name like factory-20")
        ref = item.strip()
        for name in _expand_one(ref, key):
            if name not in out:
                out.append(name)
    if len(out) > MAX_CARDS:
        raise InboxError(f"{key}: too many cards ({len(out)} > {MAX_CARDS})")
    return out


def _expand_one(ref: str, key: str) -> List[str]:
    if ".." not in ref:
        if not _CARD_RE.match(ref):
            raise InboxError(f"{key}: invalid card name '{ref[:60]}'")
        return [ref]
    m = _RANGE_RE.match(ref)
    if not m:
        raise InboxError(f"{key}: invalid range '{ref[:60]}' (use factory-18a..18h or factory-18..20)")
    n1, l1, n2, l2 = int(m.group(1)), m.group(2), int(m.group(3)), m.group(4)
    width = len(m.group(1))
    if l1 and l2 and n1 == n2 and l1 <= l2:
        names = [f"factory-{m.group(1)}{chr(c)}" for c in range(ord(l1), ord(l2) + 1)]
    elif not l1 and not l2 and n1 <= n2:
        names = [f"factory-{n:0{width}d}" for n in range(n1, n2 + 1)]
    else:
        raise InboxError(f"{key}: unsupported range '{ref[:60]}'")
    if len(names) > MAX_RANGE:
        raise InboxError(f"{key}: range '{ref[:60]}' is longer than {MAX_RANGE}")
    return names


def resolve_card(name: str, tasks_dir: str) -> str:
    """Map a short ref (factory-20) to its spec name (factory-20-foo) in tasks/; fail if unknown/ambiguous."""
    if os.path.isfile(os.path.join(tasks_dir, f"{name}.md")):
        return name
    hits = sorted(
        os.path.basename(p)[:-3]
        for p in glob.glob(os.path.join(glob.escape(tasks_dir), f"{name}-*.md"))
        if not p.endswith((".claude-review.md", ".locks-needed.md"))
    )
    if len(hits) == 1:
        return hits[0]
    if not hits:
        raise InboxError(f"unknown card {name} (no tasks/{name}.md)")
    raise InboxError(f"ambiguous card {name}: {', '.join(hits[:5])}")


def validate(data: Dict[str, Any], tasks_dir: str) -> Decision:
    """Validate a parsed mapping; raise InboxError with the reject reason."""
    unknown = [str(k) for k in data if k not in ACTIONS + INFO_KEYS]
    if unknown:
        raise InboxError(f"unknown key(s): {', '.join(sorted(unknown))[:200]} (allowed: {', '.join(ACTIONS + INFO_KEYS)})")
    if not any(k in data for k in ACTIONS):
        raise InboxError(f"no action (need one of: {', '.join(ACTIONS)})")

    d = Decision()
    for k in INFO_KEYS:
        if k in data:
            if not isinstance(data[k], (str, int, float)):
                raise InboxError(f"{k}: must be plain text")
            d.info[k] = str(data[k])[:500]

    for key in ("order", "rebase_to"):
        if key in data:
            if "release" not in data:
                raise InboxError(f"{key} applies to release; add a release list")
            val = data[key]
            allowed = ORDER_VALUES if key == "order" else REBASE_VALUES
            if not isinstance(val, str) or val.strip().lower() not in allowed:
                raise InboxError(f"{key}: must be one of {', '.join(allowed)}")
            setattr(d, key, val.strip().lower())

    for key in ("release", "hold", "priority"):
        if key in data:
            refs = expand_card_refs(data[key], key)
            if not refs:
                raise InboxError(f"{key}: empty list")
            resolved: List[str] = []
            for ref in refs:
                card = resolve_card(ref, tasks_dir)
                if card not in resolved:
                    resolved.append(card)
            setattr(d, key, resolved)

    clash = (set(d.release) | set(d.priority)) & set(d.hold)
    if clash:
        raise InboxError(f"card(s) both released/prioritised and held: {', '.join(sorted(clash))}")
    return d


def load_decision(path: str, tasks_dir: str) -> Decision:
    """Read, parse and validate one decision file."""
    ext = os.path.splitext(path)[1].lower()
    if ext not in EXTENSIONS:
        raise InboxError(f"unsupported file type '{ext or '(none)'}' (use .yaml, .yml or .md)")
    if os.path.islink(path) or not os.path.isfile(path):
        raise InboxError("not a regular file")
    size = os.path.getsize(path)
    if size > MAX_BYTES:
        raise InboxError(f"file too large ({size} bytes > {MAX_BYTES})")
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except UnicodeDecodeError:
        raise InboxError("file is not UTF-8 text")
    return validate(parse_text(text, ext), tasks_dir)


def validate_file(path: str, tasks_dir: str) -> Optional[str]:
    """Return None when valid, else the reject reason (used by factory-inbox.sh validate)."""
    try:
        load_decision(path, tasks_dir)
        return None
    except InboxError as e:
        return str(e)
