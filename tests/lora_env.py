"""Hermetic LoRA settings for tests: a fixed base model and serve names, never the repo's config."""
from __future__ import annotations

from pathlib import Path
from typing import Dict

TEST_BASE = "mlx-community/Qwen3.6-35B-A3B-4bit"


def lora_test_env(tmp_path: Path) -> Dict[str, str]:
    """Env vars that pin the LoRA settings (for subprocess envs and monkeypatch.setenv)."""
    # A sibling folder, not tmp_path itself: some tests turn tmp_path into a git repo and must
    # find it clean.
    side = Path(tmp_path).with_name(Path(tmp_path).name + "-lora")
    side.mkdir(exist_ok=True)
    cfg = side / "test-lora-config.yaml"
    cfg.write_text(
        "min_pairs: 133\n"
        "base_aliases: [qwen3.6-35b-4bit]\n"
        "serve_launchagent_label: com.example.rapidmlx\n"
        "serve_model: qwen3.6-35b-4bit\n"
    )
    return {"FACTORY_LORA_CONFIG": str(cfg), "FACTORY_LORA_BASE_MODEL": TEST_BASE}
