"""factory.tuning — QLoRA fine-tuning of the served base model on review/fix pairs (card 38).

Public API:
    LoRATrainingJob(kb_root, flags_path, jobs_dir, ...).run() -> TrainingReport
"""
from __future__ import annotations

# The names below live in factory.tuning.job and are loaded on first access (``__getattr__``), so
# ``python -m factory.tuning.job`` does not import the job twice (runpy's RuntimeWarning).
__all__ = [
    "ADAPTERS_DIR",
    "DEFAULT_KB_ROOT",
    "LA_TZ",
    "LORA_BATCH_SIZE",
    "LORA_GRAD_CHECKPOINT",
    "LORA_ITERS",
    "LORA_LEARNING_RATE",
    "LORA_NUM_HIDDEN_LAYERS",
    "LORA_MAX_SEQ_LENGTH",
    "TrainingOOM",
    "LORA_RANK",
    "LORA_TARGET_MODULES",
    "PROMOTION_MARGIN",
    "PROMOTION_STATE_FILE",
    "REPORTS_DIR",
    "TrainingConfig",
    "TrainingReport",
    "PromotionDecision",
    "is_lora_enabled",
    "is_factory_idle",
    "count_new_pairs",
    "update_manifest_after_training",
    "convert_to_chat_format",
    "dedupe_records",
    "split_dataset",
    "load_jsonl",
    "evaluate_adapter",
    "compute_promotion_decision",
    "load_promotion_state",
    "save_promotion_state",
    "has_prior_promotion",
    "record_promotion",
    "load_heldout_ids",
    "persist_heldout_ids",
    "promote_adapter",
    "build_serve_invocation",
    "validate_adapter_id",
    "FUSED_MODELS_DIR",
    "CANDIDATE_PORT",
    "CandidateServeError",
    "CandidateServer",
    "fuse_adapter",
    "fused_model_dir",
    "remove_fused_model",
    "serve_candidate",
    "stop_candidate",
    "candidate_endpoint",
    "base_endpoint",
    "candidate_plist_path",
    "run_benchmark",
    "score_endpoint_records",
    "score_canary_cards",
    "extract_code_files",
    "promotion_margin",
    "LoRATrainingJob",
]


def __getattr__(name: str):
    # BASE_MODEL / MIN_PAIRS are read from config/lora.yaml on access (factory.tuning.lora_config),
    # not frozen at import time.
    if name in ("BASE_MODEL", "MIN_PAIRS") or name in __all__:
        from factory.tuning import job

        return getattr(job, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
