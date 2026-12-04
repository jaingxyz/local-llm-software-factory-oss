"""Managed adapter interfaces and enablement gate (factory-47a-s9).

ADR-F01 (docs/adr/ADR-F01-portable-first-cloud.md) makes managed cloud an
optional adapter layer behind two shapes the factory already has:

- **ManagedModelAdapter** — behind the model endpoint shape
  (``factory/model/registry.py``: ``Endpoint`` plus the ``ModelClient``
  methods ``models()``, ``chat()``, ``chat_stream()``).
- **ManagedRuntimeAdapter** — behind ``CellRuntime``
  (``factory/cell/runtime.py``), plus a ``provider`` attribute.

Adapters are reached only through ``load_model_adapter()`` /
``load_runtime_adapter()``.  Those take a *loader* callable (which is what
would import a vendor module) and call it only after the ADR-F01
enablement rule passes.  The returned object is wrapped in a gate that
re-checks the rule on every call, so turning a flag back to ``off`` takes
effect immediately.

Enablement rule (ADR-F01 §2; every condition must hold, checked in order):

1. ``kill_switch`` is off (``factory.s0.killswitch.is_killed``).
2. The card's data class is known and is not class P.
3. ``cloud_cell`` is ``approved`` or ``on`` (``config/factory-flags.yaml``).
4. ``paid_paths.managed_adapters`` is ``on`` (``config/cost-caps.yaml``).
5. The provider's own flag (``adapter_bedrock`` / ``adapter_vertex`` /
   ``adapter_azure``) is ``on`` in ``config/factory-flags.yaml``.

The adapter flags are placeholders: they are not keys in
``config/factory-flags.yaml`` (only comments), so they read as ``off`` and
every adapter is refused.  This module never enables an adapter and makes
no network or vendor SDK calls.

Runtime teardown (``stop()`` / ``scale_to_zero()``) is gated only on the
kill switch, matching ``factory/cell/cloud.py``: switching an adapter off
must never block tearing its cell down.
"""
from __future__ import annotations

from typing import (
    Any,
    Callable,
    Dict,
    Iterator,
    List,
    Optional,
    Protocol,
    Tuple,
    runtime_checkable,
)

import yaml

from factory.cell.runtime import (
    CellRuntime,
    RuntimeResult,
    SlotAccount,
    _check_kill_switch,
)
from factory.flags import _norm, cloud_cell_allows, get_flag
from factory.model.registry import Endpoint, is_class_p
from factory.s0 import killswitch

PROVIDERS: Tuple[str, ...] = ("bedrock", "vertex", "azure")
ADAPTER_FLAG_VALUES: Tuple[str, ...] = ("off", "on")


def adapter_flag_name(provider: str) -> str:
    """Return the flag name for *provider* (e.g. ``adapter_bedrock``)."""
    if provider not in PROVIDERS:
        raise ValueError(f"unknown managed adapter provider: {provider!r}")
    return f"adapter_{provider}"


ADAPTER_FLAGS: Tuple[str, ...] = tuple(adapter_flag_name(p) for p in PROVIDERS)


class AdapterRefusedError(RuntimeError):
    """Raised when a managed adapter is used while the enablement rule fails."""

    def __init__(self, provider: str, reason: str) -> None:
        super().__init__(f"managed adapter {provider!r} refused: {reason}")
        self.provider = provider
        self.reason = reason


# ---------------------------------------------------------------------------
# Flag readers
# ---------------------------------------------------------------------------

def get_adapter_flag(provider: str, flags_path: Optional[str] = None) -> str:
    """Return ``off`` or ``on`` for *provider*'s adapter flag.

    Missing file, missing key (today's state), unparsable YAML and any value
    other than ``on`` read as ``off``.
    """
    return get_flag(
        adapter_flag_name(provider), default="off", path=flags_path,
        allowed=ADAPTER_FLAG_VALUES,
    )


def get_managed_adapters_paid_path(caps_path: Optional[str] = None) -> str:
    """Return ``paid_paths.managed_adapters`` from cost-caps.yaml (``off``/``on``).

    Missing file, missing section, unparsable YAML or any value other than
    ``on`` read as ``off``.
    """
    try:
        with open(caps_path or killswitch.COST_CAPS) as f:
            data = yaml.safe_load(f)
    except Exception:
        return "off"
    if not isinstance(data, dict):
        return "off"
    paid = data.get("paid_paths")
    if not isinstance(paid, dict):
        return "off"
    value = _norm(paid.get("managed_adapters"), "off")
    return value if value in ADAPTER_FLAG_VALUES else "off"


# ---------------------------------------------------------------------------
# Enablement rule
# ---------------------------------------------------------------------------

def check_adapter_enabled(
    provider: str,
    data_class: Optional[str],
    flags_path: Optional[str] = None,
    caps_path: Optional[str] = None,
    kill_file: Optional[str] = None,
) -> Tuple[bool, str]:
    """Apply the ADR-F01 enablement rule; return ``(allowed, reason)``.

    Fails closed: an unknown provider, a missing data class, or any
    unreadable config refuses.
    """
    if provider not in PROVIDERS:
        return False, f"unknown provider {provider!r}"
    killed, reason = _check_kill_switch(kill_file, flags_path, caps_path)
    if killed:
        return False, reason
    if not str(data_class or "").strip():
        return False, "data_class unknown (refused; class must be explicit)"
    if is_class_p(data_class):
        return False, "class P never uses managed adapters"
    if not cloud_cell_allows(flags_path):
        return False, "cloud_cell not approved/on"
    if get_managed_adapters_paid_path(caps_path) != "on":
        return False, "paid_paths.managed_adapters=off"
    flag = adapter_flag_name(provider)
    if get_adapter_flag(provider, flags_path) != "on":
        return False, f"{flag}=off"
    return True, ""


# ---------------------------------------------------------------------------
# Interfaces
# ---------------------------------------------------------------------------

@runtime_checkable
class ManagedModelAdapter(Protocol):
    """A managed model API behind the factory's model endpoint shape.

    Methods mirror ``factory.model.registry.ModelClient`` and return the same
    OpenAI-compatible payloads, so callers cannot tell a managed endpoint from
    the local one except through ``endpoint().local`` (always ``False``).
    """

    provider: str

    def endpoint(self) -> Endpoint:
        """Registry-shaped description; ``local`` must be ``False``."""
        ...

    def models(self) -> List[str]:
        ...

    def chat(
        self,
        messages: List[Dict[str, Any]],
        model: Optional[str] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """Non-streaming chat completion (``{"choices": [{"message": ...}]}``)."""
        ...

    def chat_stream(
        self,
        messages: List[Dict[str, Any]],
        model: Optional[str] = None,
        **kwargs: Any,
    ) -> Iterator[Dict[str, Any]]:
        """Streaming chat completion chunks (``{"choices": [{"delta": ...}]}``)."""
        ...


@runtime_checkable
class ManagedRuntimeAdapter(CellRuntime, Protocol):
    """A managed cell runtime behind ``CellRuntime``, tagged with a provider."""

    provider: str


# ---------------------------------------------------------------------------
# Gates
# ---------------------------------------------------------------------------

class _GateConfig:
    def __init__(
        self,
        provider: str,
        data_class: Optional[str],
        flags_path: Optional[str],
        caps_path: Optional[str],
        kill_file: Optional[str],
    ) -> None:
        self.provider = provider
        self.data_class = data_class
        self.flags_path = flags_path
        self.caps_path = caps_path
        self.kill_file = kill_file

    def check(self) -> Tuple[bool, str]:
        return check_adapter_enabled(
            self.provider, self.data_class,
            flags_path=self.flags_path, caps_path=self.caps_path,
            kill_file=self.kill_file,
        )

    def require(self) -> None:
        allowed, reason = self.check()
        if not allowed:
            raise AdapterRefusedError(self.provider, reason)

    def killed(self) -> Tuple[bool, str]:
        return _check_kill_switch(self.kill_file, self.flags_path, self.caps_path)


class GatedModelAdapter:
    """Wraps a ``ManagedModelAdapter``; every call re-applies the rule."""

    def __init__(self, delegate: ManagedModelAdapter, gate: _GateConfig) -> None:
        if delegate.provider != gate.provider:
            raise ValueError(
                f"adapter provider {delegate.provider!r} != gate {gate.provider!r}"
            )
        self._delegate = delegate
        self._gate = gate
        self.provider = gate.provider

    def endpoint(self) -> Endpoint:
        self._gate.require()
        ep = self._delegate.endpoint()
        if ep.local:
            raise AdapterRefusedError(
                self.provider, "managed endpoint must declare local=False"
            )
        return ep

    def models(self) -> List[str]:
        self._gate.require()
        return self._delegate.models()

    def chat(self, messages, model=None, **kwargs) -> Dict[str, Any]:
        self._gate.require()
        return self._delegate.chat(messages, model=model, **kwargs)

    def chat_stream(self, messages, model=None, **kwargs) -> Iterator[Dict[str, Any]]:
        # Checked eagerly (not inside a generator) so refusal raises at call time.
        self._gate.require()
        return self._delegate.chat_stream(messages, model=model, **kwargs)


class GatedRuntimeAdapter:
    """Wraps a ``ManagedRuntimeAdapter`` behind the ``CellRuntime`` shape.

    ``start()`` / ``scale_to()`` need the full rule.  ``stop()`` /
    ``scale_to_zero()`` are refused only under the kill switch.  Refusals are
    ``RuntimeResult(success=False, status="refused")``, as for every other
    ``CellRuntime``.
    """

    def __init__(self, delegate: ManagedRuntimeAdapter, gate: _GateConfig) -> None:
        if delegate.provider != gate.provider:
            raise ValueError(
                f"adapter provider {delegate.provider!r} != gate {gate.provider!r}"
            )
        self._delegate = delegate
        self._gate = gate
        self.provider = gate.provider

    def _refusal(self, full_rule: bool) -> Optional[RuntimeResult]:
        if full_rule:
            allowed, reason = self._gate.check()
        else:
            killed, reason = self._gate.killed()
            allowed = not killed
        if allowed:
            return None
        return RuntimeResult(success=False, status="refused", reason=reason)

    def start(self) -> RuntimeResult:
        refused = self._refusal(full_rule=True)
        return refused if refused is not None else self._delegate.start()

    def scale_to(self, n: int) -> RuntimeResult:
        refused = self._refusal(full_rule=True)
        return refused if refused is not None else self._delegate.scale_to(n)

    def stop(self) -> RuntimeResult:
        refused = self._refusal(full_rule=False)
        return refused if refused is not None else self._delegate.stop()

    def scale_to_zero(self) -> RuntimeResult:
        refused = self._refusal(full_rule=False)
        return refused if refused is not None else self._delegate.scale_to_zero()

    def get_slot_account(self) -> SlotAccount:
        return self._delegate.get_slot_account()


# ---------------------------------------------------------------------------
# Loaders — the only way to obtain an adapter
# ---------------------------------------------------------------------------

def load_model_adapter(
    provider: str,
    loader: Callable[[], ManagedModelAdapter],
    data_class: Optional[str],
    flags_path: Optional[str] = None,
    caps_path: Optional[str] = None,
    kill_file: Optional[str] = None,
) -> GatedModelAdapter:
    """Check the rule, then call *loader* and wrap its adapter.

    Raises ``AdapterRefusedError`` without calling *loader* when refused, so
    no vendor module is imported while an adapter is off.
    """
    gate = _GateConfig(provider, data_class, flags_path, caps_path, kill_file)
    gate.require()
    adapter = loader()
    if not isinstance(adapter, ManagedModelAdapter):
        raise TypeError(f"loader for {provider!r} did not return a ManagedModelAdapter")
    return GatedModelAdapter(adapter, gate)


def load_runtime_adapter(
    provider: str,
    loader: Callable[[], ManagedRuntimeAdapter],
    data_class: Optional[str],
    flags_path: Optional[str] = None,
    caps_path: Optional[str] = None,
    kill_file: Optional[str] = None,
) -> GatedRuntimeAdapter:
    """Runtime counterpart of ``load_model_adapter``."""
    gate = _GateConfig(provider, data_class, flags_path, caps_path, kill_file)
    gate.require()
    adapter = loader()
    if not isinstance(adapter, ManagedRuntimeAdapter):
        raise TypeError(f"loader for {provider!r} did not return a ManagedRuntimeAdapter")
    return GatedRuntimeAdapter(adapter, gate)
