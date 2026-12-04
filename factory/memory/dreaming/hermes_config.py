"""YAML-aware edits of the Hermes curator settings for dreaming.

Used by ops/memory/enable-dreaming.sh and disable-dreaming.sh.  Only the
three curator keys are read, changed or printed — never any other value
(the config holds secrets).  Round-trip via ruamel.yaml keeps comments,
ordering and quoting of everything else.

    python -m factory.memory.dreaming.hermes_config enable  <config.yaml> <state.json>
    python -m factory.memory.dreaming.hermes_config restore <config.yaml> <state.json>
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict

from ruamel.yaml import YAML

CURATOR_SETTINGS = {"enabled": True, "consolidate": True, "interval_hours": 24}
_MISSING = "__missing__"


def _yaml() -> YAML:
    y = YAML()
    y.preserve_quotes = True
    y.width = 4096
    return y


def _load(path: Path) -> Any:
    with open(path, encoding="utf-8") as f:
        data = _yaml().load(f)
    return data if data is not None else {}


def _dump(path: Path, data: Any) -> None:
    with open(path, "w", encoding="utf-8") as f:
        _yaml().dump(data, f)


def enable(config_path: Path, state_path: Path) -> Dict[str, Any]:
    """Turn on curator LLM consolidation every 24h; remember the previous values.

    Idempotent: the previous values are recorded only on the first enable
    (a second enable must not overwrite them with our own settings).
    """
    data = _load(config_path)
    curator = data.get("curator")
    if curator is None:
        data["curator"] = {}
        curator = data["curator"]
    if not state_path.exists():
        prev = {k: curator.get(k, _MISSING) for k in CURATOR_SETTINGS}
        state_path.write_text(json.dumps({"curator": prev}, indent=2))
    changed = {k: v for k, v in CURATOR_SETTINGS.items() if curator.get(k) != v}
    if changed:
        for k, v in CURATOR_SETTINGS.items():
            curator[k] = v
        _dump(config_path, data)
    return changed


def restore(config_path: Path, state_path: Path) -> Dict[str, Any]:
    """Put the curator keys back to their pre-enable values; drop the state file."""
    prev = json.loads(state_path.read_text())["curator"]
    data = _load(config_path)
    curator = data.get("curator")
    if curator is None:
        data["curator"] = {}
        curator = data["curator"]
    for k, v in prev.items():
        if v == _MISSING:
            curator.pop(k, None)
        else:
            curator[k] = v
    if not curator:
        data.pop("curator", None)
    _dump(config_path, data)
    state_path.unlink()
    return prev


def main(argv: list[str]) -> int:
    if len(argv) != 3 or argv[0] not in ("enable", "restore"):
        print(__doc__, file=sys.stderr)
        return 2
    action, config_path, state_path = argv[0], Path(argv[1]), Path(argv[2])
    if action == "enable":
        changed = enable(config_path, state_path)
        print("curator: " + (", ".join(f"{k}={v}" for k, v in changed.items()) or "already set"))
    else:
        prev = restore(config_path, state_path)
        print("curator restored: " + ", ".join(
            f"{k}={'(unset)' if v == _MISSING else v}" for k, v in prev.items()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
