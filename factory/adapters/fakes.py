"""Fake managed adapters for the contract harness (factory-47a-s9).

No network, no vendor SDK, no subprocess.  A real adapter must pass the same
contract tests (``tests/contract/test_managed_adapters.py``) with its vendor
calls faked before the maintainer is asked to approve it (ADR-F01 §3).
"""
from __future__ import annotations

from typing import Any, Dict, Iterator, List, Optional, Tuple

from factory.adapters.base import PROVIDERS
from factory.cell.runtime import RuntimeResult, SlotAccount
from factory.model.registry import Endpoint


class FakeManagedModelAdapter:
    """Canned OpenAI-compatible responses; records every call."""

    def __init__(self, provider: str, reply: str = "pong", model: str = "fake-model") -> None:
        if provider not in PROVIDERS:
            raise ValueError(f"unknown provider {provider!r}")
        self.provider = provider
        self.reply = reply
        self.model = model
        self.calls: List[Tuple[str, Any]] = []

    def endpoint(self) -> Endpoint:
        return Endpoint(
            name=f"managed-{self.provider}-fake",
            base_url=f"https://{self.provider}.invalid/v1",
            model=self.model,
            api_key_env=None,
            local=False,
            supports=("chat", "stream"),
        )

    def models(self) -> List[str]:
        self.calls.append(("models", None))
        return [self.model]

    def chat(self, messages, model=None, **kwargs) -> Dict[str, Any]:
        self.calls.append(("chat", messages))
        return {
            "model": model or self.model,
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": self.reply},
                "finish_reason": "stop",
            }],
        }

    def chat_stream(self, messages, model=None, **kwargs) -> Iterator[Dict[str, Any]]:
        self.calls.append(("chat_stream", messages))
        for piece in (self.reply[: len(self.reply) // 2], self.reply[len(self.reply) // 2:]):
            yield {"model": model or self.model,
                   "choices": [{"index": 0, "delta": {"content": piece}}]}


class FakeManagedRuntimeAdapter:
    """In-memory managed cell runtime; enforces the slot invariant."""

    def __init__(self, provider: str, slots_total: int = 2) -> None:
        if provider not in PROVIDERS:
            raise ValueError(f"unknown provider {provider!r}")
        self.provider = provider
        self._total = slots_total
        self._used = 0
        self.calls: List[str] = []

    def _account(self, status: str) -> SlotAccount:
        return SlotAccount(self._total, self._used, self._total - self._used, status=status)

    def start(self) -> RuntimeResult:
        self.calls.append("start")
        return RuntimeResult(True, "started", slot_account=self._account("started"))

    def stop(self) -> RuntimeResult:
        self.calls.append("stop")
        self._used = 0
        return RuntimeResult(True, "stopped", slot_account=self._account("stopped"))

    def scale_to_zero(self) -> RuntimeResult:
        self.calls.append("scale_to_zero")
        self._used = 0
        return RuntimeResult(True, "stopped", slot_account=self._account("stopped"))

    def scale_to(self, n: int) -> RuntimeResult:
        self.calls.append(f"scale_to:{n}")
        if n < 1 or n > self._total:
            return RuntimeResult(False, "refused",
                                 reason=f"scale_to requires 1 <= n <= {self._total}, got {n}")
        self._used = n
        return RuntimeResult(True, f"scaled_to_{n}", slot_account=self._account(f"scaled_to_{n}"))

    def get_slot_account(self) -> SlotAccount:
        return self._account("idle" if self._used == 0 else "running")
