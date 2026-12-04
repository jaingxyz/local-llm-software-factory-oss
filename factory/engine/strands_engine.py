"""Strands coding engine adapter.

Runs a configurable command from *config/engines.yaml*
(``engines.strands.cmd``). Points to ``factory/engine/strands_session.py``
running under the factory virtualenv (``~/.venvs/factory``).
Explicit ``cmd`` passed to :class:`StrandsEngine()` continues to work via
injected runners in tests.
"""

from __future__ import annotations

import os
from typing import Callable

from factory.engine.base import (
    Card,
    CodingEngine,
    EngineResult,
    _load_engine_cmd_from_config,
    _parse_tokens_from_output,
    _run_engine,
)

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _load_strands_cmd_from_config(repo_root: str | None = None) -> list[str] | None:
    """Load *strands.cmd* from *config/engines.yaml*."""
    return _load_engine_cmd_from_config("strands", repo_root=repo_root or REPO_ROOT)


class StrandsEngine(CodingEngine):
    engine_name = "strands"

    def __init__(
        self,
        cmd: list[str] | None = None,
        wall_cap_minutes: float = 45,
        runner: Callable | None = None,
    ) -> None:
        """Initialize a Strands engine adapter.

        Args:
            cmd: Explicit command list (overrides config).  Must not
                 contain "TODO" or "unverified" markers.
            wall_cap_minutes: Maximum wall-clock time in minutes (default 45).
            runner: Injected subprocess-like callable for tests.
        """
        super().__init__(wall_cap_minutes, runner)
        self._cmd = cmd

    def run(self, card: Card, workdir: str) -> EngineResult:
        """Run the Strands adapter on *card* in *workdir*."""
        cmd = self._cmd
        if cmd is None:
            cmd = _load_strands_cmd_from_config(repo_root=REPO_ROOT)
        return _run_engine(
            engine_name=self.engine_name,
            card=card,
            workdir=workdir,
            cmd_template=cmd,
            wall_cap_s=self.wall_cap_s,
            runner=self._runner,
            token_parser=_parse_tokens_from_output,
            unconfigured_error=(
                "Strands engine is not configured. `config/engines.yaml` "
                "has `engines.strands.cmd: null`. Provide an explicit "
                "``cmd`` to :class:`StrandsEngine()` or ensure "
                "``strands_session.py`` is configured in `config/engines.yaml`."
            ),
        )
