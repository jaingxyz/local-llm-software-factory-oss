"""Read factory-flags.yaml for the circuit_breaker flag."""
from factory.flags import FLAGS_PATH as _CONFIG_PATH, get_flag as _factory_get_flag


def get_flag(flag_name: str) -> str:
    """Return the current value of a flag from factory-flags.yaml."""
    return _factory_get_flag(flag_name, default="off", path=_CONFIG_PATH)


def get_circuit_breaker_mode() -> str:
    """Return the circuit_breaker flag value: off, shadow, or on (anything else -> off)."""
    return _factory_get_flag(
        "circuit_breaker",
        default="off",
        path=_CONFIG_PATH,
        allowed=("off", "shadow", "on"),
    )
