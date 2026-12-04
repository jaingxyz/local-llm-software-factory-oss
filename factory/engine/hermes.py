"""Hermes coding engine adapter.

Runs ``hermes chat --query-file <prompt> --oneshot --in <workdir>``
with an optional wall-clock cap (default 45 minutes).

Before each run, ``HermesEngine.run`` exports the variables printed by
``python -m factory.model.cli env`` (MODEL_BASE_URL, MODEL_NAME, ...) via
``model_env``.  With ``model_registry`` off (default) they name the DIRECT
endpoint (http://localhost:8000/v1); with it on, the registry endpoint.
Class P cards must resolve to a local loopback endpoint.  Hermes' own
~/.hermes/config.yaml is checked separately by
ops/hermes/model-drift-check.sh.
"""

from __future__ import annotations

import os
from typing import Callable

from factory.engine.base import (
    Card,
    CodingEngine,
    EngineResult,
    _load_engine_cmd_from_config,
    _run_engine,
)
from factory.model.cli import env_vars
from factory.model.registry import resolve_for_engine


def model_env(data_class: str | None = None) -> dict[str, str]:
    """Return the model env vars for a Hermes run, resolved from the registry.

    Same variables as ``python -m factory.model.cli env``.  Registry errors
    propagate; class P raises NonLocalEndpointError unless the endpoint is
    local and loopback.
    """
    return env_vars(resolve_for_engine(data_class=data_class))


class HermesEngine(CodingEngine):
    engine_name = "hermes"

    def __init__(
        self,
        cmd: list[str] | None = None,
        wall_cap_minutes: float = 45,
        runner: Callable | None = None,
    ) -> None:
        """Initialize a Hermes engine adapter.

        Args:
            cmd: Explicit command template (overrides config).
            wall_cap_minutes: Maximum wall-clock time in minutes (default 45).
            runner: Injected subprocess-like callable for tests.
        """
        super().__init__(wall_cap_minutes, runner)
        self._cmd = cmd

    def run(self, card: Card, workdir: str) -> EngineResult:
        """Run the Hermes adapter on *card* in *workdir*."""
        env = model_env(getattr(card, "data_class", None))
        saved = {k: os.environ.get(k) for k in env}
        os.environ.update(env)  # inherited by the Hermes subprocess
        try:
            return self._run(card, workdir)
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def _run(self, card: Card, workdir: str) -> EngineResult:
        cmd = self._cmd
        if cmd is None:
            cmd = _load_engine_cmd_from_config(self.engine_name)
        if cmd is None:
            cmd = [
                "hermes", "chat",
                "--query-file", "PROMPT_FILE",
                "--oneshot",
                "--in", "WORKDIR",
            ]
        return _run_engine(
            engine_name=self.engine_name,
            card=card,
            workdir=workdir,
            cmd_template=cmd,
            wall_cap_s=self.wall_cap_s,
            runner=self._runner,
        )
