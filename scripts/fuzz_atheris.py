"""Coverage-guided Atheris fuzz harness for cell stub model and manifest validation."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import atheris

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

with atheris.instrument_imports():
    from factory.cell import deploy_stub, stub_model


def test_one_input(data: bytes) -> None:
    text = data.decode("utf-8", errors="replace")

    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        parsed = None

    if isinstance(parsed, dict):
        stub_model.completion(parsed, now=1_700_000_000)
        list(stub_model.stream_chunks(parsed, now=1_700_000_000))

    try:
        deploy_stub.validate_manifests(text)
    except Exception:
        # Malformed YAML or schema rejections are expected under fuzzing.
        return


def main() -> None:
    atheris.Setup(sys.argv, test_one_input)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
