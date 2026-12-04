"""Engine selection with flag-based default and class-P guard.

``get_engine()`` reads the ``engine`` flag from
``config/factory-flags.yaml`` (values *hermes*|*strands*;
anything else falls back to *hermes*).  When a card is class-P
(or *class_p* is *True*), only local engines (hermes, strands)
are allowed.
"""

from __future__ import annotations

import os
from pathlib import Path

import yaml

from factory.engine.antigravity import AntigravityEngine
from factory.engine.base import Card, CodingEngine
from factory.engine.hermes import HermesEngine
from factory.engine.strands_engine import StrandsEngine

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _load_local_engines(engines_path: str | None = None) -> frozenset[str]:
    """Return local engine names from *config/engines.yaml*."""
    path = engines_path or os.path.join(REPO_ROOT, "config", "engines.yaml")
    try:
        with open(path) as fh:
            data = yaml.safe_load(fh)
        if isinstance(data, dict):
            engines = data.get("engines", {})
            if isinstance(engines, dict):
                locals_found = {
                    name for name, cfg in engines.items()
                    if isinstance(cfg, dict) and cfg.get("type") == "local"
                }
                return frozenset(locals_found)
    except Exception:
        pass
    # Fallback: known local engines (only when file is missing/corrupt)
    return frozenset({"hermes", "strands"})


def _read_flag(name: str, default: str, flags_path: str | None = None) -> str:
    """Read a flag value from *config/factory-flags.yaml*.

    Args:
        name: Flag name.
        default: Default value if flag is missing/invalid.
        flags_path: Optional explicit path to the flags file.
    """
    read_path = flags_path or os.path.join(REPO_ROOT, "config", "factory-flags.yaml")
    try:
        with open(read_path) as fh:
            data = yaml.safe_load(fh)
        if isinstance(data, dict):
            value = data.get(name)
            if value is None:
                return str(default)
            return str(value).strip().lower()
        return str(default)
    except Exception:
        return str(default)


def get_engine(
    card_or_name: Card | str | None = None,
    name: str | None = None,
    class_p: bool | None = None,
    flags_path: str | None = None,
    engines_path: str | None = None,
) -> type[CodingEngine]:
    """Return a :class:`CodingEngine` subclass based on configuration.

    Args:
        card_or_name: Optional :class:`Card` instance or string engine name.
                      When a :class:`Card` is passed, its ``data_class``
                      is checked for class-P restriction.
        name: Explicit engine name override.
        class_p: Optional boolean override for class-P checking.
        flags_path: Optional explicit path to ``factory-flags.yaml``.
        engines_path: Optional explicit path to ``engines.yaml``.

    Returns:
        A :class:`CodingEngine` subclass ready to be instantiated.

    Raises:
        ValueError: Explicit *name* is unknown.
        ValueError: *name* is not a local engine for a class-P card.
    """
    card: Card | None = None
    if isinstance(card_or_name, Card):
        card = card_or_name
    elif isinstance(card_or_name, str) and name is None:
        name = card_or_name

    # Fail-closed: only known class-O spellings count; anything else (incl. "p", "") is class-P.
    is_class_p = class_p is True or (
        card is not None
        and str(card.data_class).strip().lower() not in ("o", "class-o", "class_o"))
    local_engines = _load_local_engines(engines_path=engines_path)

    mapping: dict[str, type[CodingEngine]] = {
        "hermes": HermesEngine,
        "strands": StrandsEngine,
        "antigravity": AntigravityEngine,
    }

    if name is not None:
        engine_name = str(name).strip().lower()
        if is_class_p and engine_name not in local_engines:
            raise ValueError(
                f"Engine '{engine_name}' is not permitted for class-P cards; "
                f"only local engines ({', '.join(sorted(local_engines))}) are allowed."
            )
        if engine_name not in mapping:
            raise ValueError(
                f"Unknown engine name '{name}'. "
                f"Known engines: {', '.join(sorted(mapping.keys()))}."
            )
    else:
        flag_val = _read_flag("engine", "hermes", flags_path=flags_path)
        if flag_val in mapping:
            engine_name = flag_val
        else:
            engine_name = "hermes"

        if is_class_p and engine_name not in local_engines:
            raise ValueError(
                f"Engine '{engine_name}' is not permitted for class-P cards; "
                f"only local engines ({', '.join(sorted(local_engines))}) are allowed."
            )

    return mapping[engine_name]
