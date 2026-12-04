"""Generic reader for config/factory-flags.yaml (all factory steps).

Every flag's OFF value means plain Hermes pipeline behaviour. Missing file, missing key,
or unparsable YAML => the flag's documented default (normally "off").
"""
import os
import sys
import yaml

# FACTORY_DATA_ROOT (factory-64, docs/engine-scope.md): factory-job.sh runs its helper modules
# with code from the installed checkout but config/state from the card worktree.
REPO_ROOT = os.environ.get("FACTORY_DATA_ROOT") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FLAGS_PATH = os.path.join(REPO_ROOT, "config", "factory-flags.yaml")


def _norm(value, default):
    # YAML 1.1 parses bare off/on/no/yes as booleans: map them back.
    if value is None:
        return default
    if value is False:
        return "off"
    if value is True:
        return "on"
    return str(value).strip().lower()


def load_flags(path: str | None = None) -> dict:
    try:
        with open(path or FLAGS_PATH) as f:
            data = yaml.safe_load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def get_flag(name: str, default: str = "off", path: str | None = None, allowed=None) -> str:
    """Return a flag value; values outside `allowed` fall back to `default`."""
    value = _norm(load_flags(path).get(name), default)
    if allowed is not None and value not in allowed:
        return default
    return value


def self_tuning_mode(path: str | None = None) -> str:
    """Return the self_tuning flag value (off | shadow | on).

    Allowed values: ``off``, ``shadow``, ``on``.  When the flag is absent or
    unparsable the default is ``off``.  ``on`` applies the tuner's safe learned
    caps (factory-49, ``factory/selftune/apply.py``); flipping it live needs
    the maintainer's explicit approval after a shadow soak.
    """
    return get_flag("self_tuning", default="off", path=path, allowed=("off", "shadow", "on"))


def skills_autopromote_mode(path: str | None = None) -> str:
    """Return the skills_autopromote flag value (off | shadow | on), default ``off``.

    ``shadow`` writes skill candidates under ``state/learn/skill-candidates/``
    only; ``on`` also writes the Hermes skills dir (factory-48a,
    ``factory/learn/skills_promote.py``).  Flipping to ``on`` needs the maintainer's
    approval after a shadow soak.
    """
    return get_flag("skills_autopromote", default="off", path=path, allowed=("off", "shadow", "on"))


BANDIT_VALUES = ("off", "shadow", "live")


def bandit_mode(path: str | None = None) -> str:
    """Return the L1b bandit flag value (off | shadow | live), default ``off``.

    ``shadow`` appends one row per build round to ``state/learn/bandit-shadow.jsonl``
    (factory-48b, ``factory/learn/bandit_shadow.py``); routing stays fixed.
    ``live`` is a reserved value: it is refused (no row, routing unchanged)
    until a later card implements it with the maintainer's approval.  Missing file,
    missing key or any other value => ``off``.
    """
    return get_flag("bandit", default="off", path=path, allowed=BANDIT_VALUES)


PROMPT_VARIANT_VALUES = ("off", "shadow", "on")


def prompt_variant_mode(path: str | None = None) -> str:
    """Return the L2 prompt_variant flag value (off | shadow | on), default ``off``.

    ``shadow`` writes GEPA-style prompt/skill candidates under
    ``state/learn/prompt-candidates/`` (factory-48c,
    ``factory/learn/gepa_scaffold.py``); live prompts never change.  ``on`` is
    reserved and refused until a later card implements it with the maintainer's
    approval.  Missing file, missing key or any other value => ``off``.
    """
    return get_flag("prompt_variant", default="off", path=path, allowed=PROMPT_VARIANT_VALUES)


def local_factory_skill_promote_mode(path: str | None = None) -> str:
    """Return the local_factory_skill_promote flag (off | on), default ``on``.

    ``on`` (shipped default) lets the learning loop draft and auto-promote
    new versions of the default local-factory skill after lint, a $0 Claude
    review, and a metrics gate. ``off`` is the feature rollback: draft,
    canary, promote and auto-rollback are no-ops. The packaged skill can
    still be installed by the factory-builder profile.
    See ``factory/learn/local_factory_skill.py``.
    """
    return get_flag("local_factory_skill_promote", default="on", path=path, allowed=("off", "on"))


def get_controller_mode(path: str | None = None) -> str:
    """Return the controller flag value with loader mapping.

    The loader maps legacy values to the new S7 controller modes:

    * ``off``  → ``launchd``
    * ``shadow`` → ``rust-shadow``
    * ``on``   → ``rust``

    The committed default is ``launchd``.  Values outside
    ``("off", "shadow", "on", "launchd", "rust-shadow", "rust")`` fall back
    to ``launchd``.
    """
    raw = get_flag("controller", default="launchd", path=path,
                   allowed=("off", "shadow", "on", "launchd", "rust-shadow", "rust"))
    mapping = {
        "off": "launchd",
        "shadow": "rust-shadow",
        "on": "rust",
        "launchd": "launchd",
        "rust-shadow": "rust-shadow",
        "rust": "rust",
    }
    return mapping.get(raw, "launchd")


CLOUD_CELL_VALUES = ("off", "approved", "on")


def get_cloud_cell_flag(path: str | None = None) -> str:
    """Return the S8 cloud_cell flag value (off | approved | on).

    ``off`` (the committed default) refuses every cloud cell start.
    ``approved`` and ``on`` both let a cloud entrypoint proceed; ``approved``
    records the maintainer's budget sign-off before cloud work is switched fully on.
    Missing file, missing key, unparsable YAML or any other value => ``off``.
    """
    return get_flag("cloud_cell", default="off", path=path, allowed=CLOUD_CELL_VALUES)


def cloud_cell_allows(path: str | None = None) -> bool:
    """True when cloud_cell is ``approved`` or ``on``.

    This only reads the flag.  Cloud entrypoints must check the kill switch
    first; it wins over this flag (see factory/cell/cloud.py).
    """
    return get_cloud_cell_flag(path) in ("approved", "on")


def installed_checkout_root() -> str:
    """Checkout that shipped this module. Never FACTORY_DATA_ROOT (may be an engine-writable worktree)."""
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def installed_flags_path() -> str:
    """config/factory-flags.yaml in the installed checkout, not the card worktree."""
    return os.path.join(installed_checkout_root(), "config", "factory-flags.yaml")


def get_local_builder(flags_path: str | None = None) -> str:
    """Live local builder (hermes|strands).

    Reads the ``engine`` flag from *flags_path*, or from the installed checkout
    when omitted. Never uses FACTORY_DATA_ROOT, which factory-job.sh points at the
    card worktree. Missing / invalid values default to ``hermes``.
    Rollback: set ``engine: strands``.
    """
    return get_flag(
        "engine",
        default="hermes",
        path=flags_path or installed_flags_path(),
        allowed=("hermes", "strands"),
    )


FACTORY_KB_RECALL_VALUES = ("off", "shadow", "on")


def factory_kb_recall_mode(path: str | None = None) -> str:
    """Return the factory_kb_recall flag value (off | shadow | on), default ``off``.

    Missing key or unknown value reads as ``off``. See ``factory/memory/kb_recall.py`` (factory-147-b, future module).
    """
    return get_flag("factory_kb_recall", default="off", path=path,
                    allowed=FACTORY_KB_RECALL_VALUES)
