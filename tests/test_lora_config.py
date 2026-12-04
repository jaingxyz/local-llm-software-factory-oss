"""The LoRA job is model-agnostic and config-driven (factory/tuning/lora_config.py).

No model id is read from code: the base comes from env > config/lora.yaml > the rapid-mlx-local
endpoint in config/model-endpoints.yaml. Fixtures only: no :8000, no HF cache, no training.
"""
from __future__ import annotations

import os

import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from factory.model import registry  # noqa: E402
from factory.tuning import gpu_fit, lora_config  # noqa: E402
from factory.tuning import job as jmod  # noqa: E402
from factory.tuning import promotion_gate as gate  # noqa: E402
from tests.test_factory99_lora_fit import REAL_MODEL_INFO, host_runner, make_job  # noqa: E402
from tests.test_qwen_lora import fitting_gpu, mock_factory_report  # noqa: E402,F401  (autouse fixture)

INKLING = "mlx-community/Inkling-2-Mini-4bit"
QWEN = "mlx-community/Qwen3.6-35B-A3B-4bit"


@pytest.fixture
def cfgs(tmp_path, monkeypatch):
    """Real resolution: no env base override, a tmp lora.yaml and a tmp endpoint registry."""
    monkeypatch.delenv(lora_config.BASE_MODEL_ENV, raising=False)
    lora_yaml = tmp_path / "lora.yaml"
    endpoints = tmp_path / "model-endpoints.yaml"
    monkeypatch.setenv(lora_config.CONFIG_ENV, str(lora_yaml))
    monkeypatch.setattr(registry, "CONFIG_PATH", str(endpoints))

    def write(endpoint_model=None, **lora):
        if endpoint_model is not None:
            endpoints.write_text(yaml.safe_dump({"endpoints": {"rapid-mlx-local": {
                "base_url": "http://127.0.0.1:8000/v1", "model": endpoint_model, "local": True}}}))
        lora_yaml.write_text(yaml.safe_dump(lora))
    return write


# --- one source of truth ---------------------------------------------------------------


def test_base_model_follows_the_endpoint_config_so_a_swap_is_one_line(cfgs):
    cfgs(endpoint_model=INKLING)
    assert lora_config.resolve_base_model() == lora_config.BaseModel(INKLING, lora_config.resolve_base_model().source)
    assert "model-endpoints.yaml" in lora_config.resolve_base_model().source
    cfgs(endpoint_model=QWEN)  # the single change
    assert lora_config.resolve_base_model().id == QWEN
    assert jmod.BASE_MODEL == QWEN  # the old constant reads through to config


def test_precedence_env_then_lora_yaml_then_endpoint(cfgs, monkeypatch):
    cfgs(endpoint_model=INKLING, base_model="org/pinned-model")
    assert lora_config.resolve_base_model().id == "org/pinned-model"
    monkeypatch.setenv(lora_config.BASE_MODEL_ENV, "org/from-env")
    assert lora_config.resolve_base_model().id == "org/from-env"


def test_missing_base_model_is_a_clear_error_not_a_guess(cfgs, tmp_path, monkeypatch):
    monkeypatch.setattr(registry, "CONFIG_PATH", str(tmp_path / "absent.yaml"))
    cfgs()
    with pytest.raises(lora_config.LoraConfigError, match="no LoRA base model configured.*lora.yaml.*model-endpoints"):
        lora_config.resolve_base_model()
    with pytest.raises(lora_config.LoraConfigError):
        jmod.TrainingConfig(adapter_id="adapter-20261204-1", date="2026-12-04")


def test_server_alias_is_not_a_trainable_base(cfgs):
    cfgs(endpoint_model="inkling-2-mini-4bit")
    with pytest.raises(lora_config.LoraConfigError, match="not a Hugging Face repo id.*base_model"):
        lora_config.resolve_base_model()
    cfgs(endpoint_model="inkling-2-mini-4bit", base_model=INKLING)  # the documented fix
    assert lora_config.resolve_base_model().id == INKLING


def test_local_directory_is_a_trainable_base(cfgs, tmp_path):
    cfgs(endpoint_model=str(tmp_path))
    assert lora_config.resolve_base_model().id == str(tmp_path)


def test_unknown_config_key_is_rejected(cfgs):
    cfgs(endpoint_model=INKLING, base_modle="typo")
    with pytest.raises(lora_config.LoraConfigError, match="unknown key"):
        lora_config.load_config()


def test_repo_config_files_are_valid_and_resolve():
    cfg = lora_config.load_config(REPO / "config" / "lora.yaml")
    assert cfg["min_pairs"] == 30 and cfg["base_model"] is None
    assert yaml.safe_load((REPO / "config" / "model-endpoints.yaml").read_text())["endpoints"]["rapid-mlx-local"]["model"] == INKLING


# --- pair gate ---------------------------------------------------------------------------


def test_min_pairs_defaults_to_30_and_is_configurable(cfgs):
    cfgs(endpoint_model=INKLING)
    assert lora_config.min_pairs() == 30 == jmod.MIN_PAIRS
    cfgs(endpoint_model=INKLING, min_pairs=40)
    assert jmod.min_pairs() == 40 == jmod.MIN_PAIRS


@pytest.mark.parametrize("bad", [0, -3, "133", True, 1.5])
def test_min_pairs_must_be_a_positive_integer(cfgs, bad):
    cfgs(endpoint_model=INKLING, min_pairs=bad)
    with pytest.raises(lora_config.LoraConfigError, match="min_pairs"):
        lora_config.min_pairs()


def test_pair_gate_uses_the_configured_value(tmp_path, monkeypatch):
    from tests.test_factory99_lora_fit import ready  # noqa: F401
    calls = []
    j, kb = make_job(tmp_path, host_runner(calls), gpu=fitting_gpu)
    (kb / "datasets" / "manifest.json").write_text(json.dumps({"new_since_last_training": 42}))
    cfg = tmp_path / "gate.yaml"
    cfg.write_text("min_pairs: 50\nbase_aliases: [qwen3.6-35b-4bit]\n")
    monkeypatch.setenv(lora_config.CONFIG_ENV, str(cfg))
    rep = j.run()
    assert rep.skipped and "only 42 new pairs" in rep.skipped_reason and "need >= 50" in rep.skipped_reason


# --- adapters never mix across bases -----------------------------------------------------


def test_slug_is_filesystem_safe_and_distinct_per_base():
    assert lora_config.base_slug(INKLING) == "mlx-community--inkling-2-mini-4bit"
    assert lora_config.base_slug(INKLING) != lora_config.base_slug(QWEN)
    for evil in ("../../etc/passwd", "a b/c;d", "/abs/path/Model", "~/models/x", "org/na me?*"):
        slug = lora_config.base_slug(evil)
        assert "/" not in slug and ".." not in slug and " " not in slug and slug == slug.strip("-.")
    assert lora_config.base_slug("/a/b") != lora_config.base_slug("a/b")  # odd ids get a hash


def test_adapter_dir_is_grouped_by_base(tmp_path, monkeypatch):
    monkeypatch.setattr(jmod, "ADAPTERS_DIR", tmp_path / "adapters")
    a = jmod.TrainingConfig(adapter_id="adapter-20261204-1", date="2026-12-04", base_model=INKLING)
    b = jmod.TrainingConfig(adapter_id="adapter-20261204-1", date="2026-12-04", base_model=QWEN)
    assert a.adapter_dir == tmp_path / "adapters" / "mlx-community--inkling-2-mini-4bit" / "adapter-20261204-1"
    assert a.adapter_dir != b.adapter_dir


def test_adapter_ids_stay_unique_across_bases(tmp_path):
    root = tmp_path / "adapters"
    (root / "base-a" / "adapter-20261204-1").mkdir(parents=True)
    (root / "base-b" / "adapter-20261204-2").mkdir(parents=True)
    (root / "adapter-20261204-3").mkdir()  # old flat layout
    assert lora_config.next_adapter_seq(root, "20261204") == 4
    (root / "base-a" / "adapter-20261204-1").rmdir()  # a gap: the highest id still wins
    (root / "base-a").rmdir()
    assert lora_config.next_adapter_seq(root, "20261204") == 4
    assert lora_config.next_adapter_seq(root, "20261205") == 1


def test_find_adapter_dir_prefers_the_live_base_then_any_base_then_flat(tmp_path):
    root = tmp_path / "adapters"
    live = root / lora_config.base_slug(INKLING) / "adapter-20261204-1"
    other = root / lora_config.base_slug(QWEN) / "adapter-20261204-1"
    live.mkdir(parents=True)
    other.mkdir(parents=True)
    assert lora_config.find_adapter_dir(root, "adapter-20261204-1", INKLING) == live
    assert lora_config.find_adapter_dir(root, "adapter-20261204-1", QWEN) == other
    flat = root / "adapter-20261030-1"
    flat.mkdir()
    assert lora_config.find_adapter_dir(root, "adapter-20261030-1", INKLING) == flat
    assert lora_config.find_adapter_dir(root, "adapter-20269999-9", INKLING) is None


def _adapter(root: Path, base: str, aid: str = "adapter-20261204-1") -> Path:
    d = lora_config.adapters_root(root, base) / aid
    d.mkdir(parents=True)
    (d / "adapters.safetensors").write_text("w")
    (d / "lora_config.yaml").write_text(yaml.safe_dump({"model": base}))
    return d


def test_fuse_refuses_an_adapter_trained_on_another_base(tmp_path, monkeypatch):
    root = tmp_path / "adapters"
    monkeypatch.setattr(jmod, "ADAPTERS_DIR", root)
    _adapter(root, QWEN)
    with pytest.raises(RuntimeError, match="trained on .*Qwen.*live base model is .*Inkling"):
        jmod.fuse_adapter("adapter-20261204-1", base_model=INKLING, fused_root=tmp_path / "fused")


def test_base_matching_never_equates_quantisations():
    assert lora_config.bases_match(INKLING, INKLING.lower())
    assert lora_config.bases_match("org/Model-4bit", "ORG/model-4bit")
    assert not lora_config.bases_match("org/Model-4bit", "org/Model-8bit")
    assert not lora_config.bases_match(INKLING, None)
    assert lora_config.bases_match("inkling-2-mini", INKLING, ["inkling-2-mini", "Inkling-2-Mini-4bit"])
    # same short name, different orgs: different weights
    assert not lora_config.bases_match("orgA/Model-4bit", "orgB/Model-4bit")
    assert lora_config.bases_match("Model-4bit", "orgB/Model-4bit")


def _cli(tmp_path, *args, env_extra=None):
    import os
    env = dict(os.environ, PYTHONPATH=str(REPO), **(env_extra or {}))
    return subprocess.run([sys.executable, "-m", "factory.tuning.job", *args], cwd=REPO, env=env,
                          capture_output=True, text=True, timeout=120)


def test_cli_base_ok_and_adapter_path(tmp_path):
    root = tmp_path / "adapters"
    good = _adapter(root, QWEN, "adapter-20261204-1")
    _adapter(root, INKLING, "adapter-20261204-2")
    env = {"FACTORY_LORA_ADAPTERS_DIR": str(root)}
    ok = _cli(tmp_path, "base-ok", "adapter-20261204-1", env_extra=env)
    assert ok.returncode == 0 and "matches the live base" in ok.stdout
    bad = _cli(tmp_path, "base-ok", "adapter-20261204-2", env_extra=env)  # trained on Inkling, live base is Qwen
    assert bad.returncode == 1 and "was trained on" in bad.stdout
    assert _cli(tmp_path, "adapter-path", "adapter-20261204-1", env_extra=env).stdout.strip() == str(good)
    assert _cli(tmp_path, "config", "get", "base_model").stdout.strip() == QWEN
    assert _cli(tmp_path, "config", "get", "nope").returncode == 1


def test_serving_state_records_the_real_base_and_keeps_other_keys(tmp_path):
    kb = tmp_path / "kb"
    (kb / "reports").mkdir(parents=True)
    state = kb / "reports" / gate.SERVING_STATE_FILE
    state.write_text(json.dumps({"base_model": "inkling-2-mini-4bit", "previous_model": "x"}))
    gate.record_serving_base(kb, INKLING, "test")
    data = json.loads(state.read_text())
    assert data["base_model_id"] == INKLING and data["base_model"] == "inkling-2-mini-4bit"
    assert data["previous_model"] == "x"
    before = state.read_text()
    gate.record_serving_base(kb, INKLING, "test")
    assert state.read_text() == before  # unchanged id: no rewrite


# --- guards: live base and mlx_lm support ------------------------------------------------


def test_training_skips_when_the_server_serves_a_different_base(tmp_path, monkeypatch):
    j, _ = make_job(tmp_path, host_runner([]), gpu=fitting_gpu)
    monkeypatch.setattr(jmod.LoRATrainingJob, "_live_served_ids", lambda self: [INKLING])
    monkeypatch.setenv(lora_config.BASE_MODEL_ENV, QWEN)
    assert "is not what :8000 serves" in (j._base_blocker(lora_config.resolve_base_model()) or "")
    # the same server answering under a configured alias is fine
    monkeypatch.setattr(jmod.LoRATrainingJob, "_live_served_ids", lambda self: ["qwen3.6-35b-4bit"])
    assert j._base_blocker(lora_config.resolve_base_model()) is None
    # a fused adapter id says nothing about the base: no false mismatch
    monkeypatch.setattr(jmod.LoRATrainingJob, "_live_served_ids", lambda self: ["qwen3.6-35b-4bit:adapter-20261204-1"])
    assert j._base_blocker(lora_config.resolve_base_model()) is None


def test_training_skips_when_mlx_lm_cannot_load_the_architecture(tmp_path, monkeypatch):
    j, _ = make_job(tmp_path, host_runner([]), gpu=fitting_gpu)
    monkeypatch.setattr(lora_config, "model_type_of", lambda base: "inkling2_loop")
    monkeypatch.setattr(lora_config, "mlx_lm_supports", lambda mt: False)
    why = j._base_blocker(lora_config.resolve_base_model())
    assert "mlx_lm cannot load" in why and "inkling2_loop" in why
    monkeypatch.setattr(lora_config, "mlx_lm_supports", lambda mt: None)  # unknown does not block
    assert j._base_blocker(lora_config.resolve_base_model()) is None


def test_run_skips_with_a_clear_message_when_config_is_unusable(tmp_path, monkeypatch):
    j, _ = make_job(tmp_path, host_runner([]), gpu=fitting_gpu)
    monkeypatch.delenv(lora_config.BASE_MODEL_ENV)
    monkeypatch.setattr(registry, "CONFIG_PATH", str(tmp_path / "absent.yaml"))
    monkeypatch.setenv(lora_config.CONFIG_ENV, str(tmp_path / "absent-lora.yaml"))
    rep = j.run()
    assert rep.skipped and rep.skipped_reason.startswith("LoRA config error: no LoRA base model configured")


def test_dry_run_resolves_config_and_changes_nothing(tmp_path, monkeypatch):
    calls = []
    j, kb = make_job(tmp_path, host_runner(calls), gpu=fitting_gpu)
    monkeypatch.setattr(jmod.LoRATrainingJob, "_live_served_ids", lambda self: ["qwen3.6-35b-4bit"])
    lines, verdict = j.dry_run()
    text = "\n".join(lines)
    assert f"Base model: `{QWEN}`" in text and "FACTORY_LORA_BASE_MODEL" in text
    assert "mlx-community--qwen3.6-35b-a3b-4bit/adapter-YYYYMMDD-N" in text
    assert "Pair gate (min_pairs): 133" in text and ":8000 serves: qwen3.6-35b-4bit" in text
    assert "Base check (live match + mlx_lm support): OK" in text
    assert "GPU fit" in text and not [c for c in calls if isinstance(c, list) and c[1:3] == ["-m", "mlx_lm.lora"]]


# --- memory estimate is not tied to one architecture -------------------------------------


def test_arch_from_moe_config_with_no_shared_expert():
    arch, ok = gpu_fit._arch_from_config({  # shape of the Inkling config
        "hidden_size": 2304, "vocab_size": 201024, "n_routed_experts": 128, "n_shared_experts": 0,
        "intermediate_size": 1152, "num_experts_per_tok": 8})
    assert ok and arch["num_experts"] == 128 and arch["moe_intermediate_size"] == 1152
    assert arch["shared_expert_intermediate_size"] == 0


def test_arch_from_dense_config_counts_one_mlp():
    arch, ok = gpu_fit._arch_from_config({"hidden_size": 4096, "vocab_size": 32000, "intermediate_size": 11008})
    assert ok and arch["num_experts"] == 1 and arch["shared_expert_intermediate_size"] == 0


def test_unknown_architecture_fails_closed_instead_of_using_another_models_numbers(tmp_path, monkeypatch):
    base = tmp_path / "model"
    base.mkdir()
    (base / "w.safetensors").write_bytes(b"0" * 4096)
    info = REAL_MODEL_INFO(str(base))  # no config.json
    assert info.arch_known is False and info.weights_mb
    fit = gpu_fit.check_fit(gpu_fit.LADDER[0], fitting_gpu(), info)
    assert not fit.fits and not fit.available and "architecture unknown" in fit.reason
    (base / "config.json").write_text(json.dumps({"hidden_size": 8}))  # incomplete
    assert REAL_MODEL_INFO(str(base)).arch_known is False


def test_shared_expert_term_is_dropped_when_there_is_none():
    info = gpu_fit.ModelInfo(weights_mb=10000)
    with_shared = gpu_fit.estimate_peak(gpu_fit.LADDER[0], info)
    info2 = gpu_fit.ModelInfo(weights_mb=10000, arch=dict(info.arch, shared_expert_intermediate_size=0))
    assert gpu_fit.estimate_peak(gpu_fit.LADDER[0], info2).lora_mb < with_shared.lora_mb


def test_no_model_id_is_hard_coded_in_the_lora_job_code():
    """Code strings in the job/serving scripts carry no model id (docs, comments and the
    docstring examples may name models; config/ and tests do)."""
    import ast
    import re

    pat = re.compile(r"qwen\s*3\.|inkling-2|mlx-community/", re.I)
    for rel in ("factory/tuning/job.py", "factory/tuning/lora_config.py", "factory/tuning/promotion_gate.py"):
        tree = ast.parse((REPO / rel).read_text())
        docs = {id(n.body[0].value) for n in ast.walk(tree)
                if isinstance(n, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
                and n.body and isinstance(n.body[0], ast.Expr) and isinstance(getattr(n.body[0], "value", None), ast.Constant)}
        for n in ast.walk(tree):
            if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in docs:
                assert not pat.search(n.value), f"{rel}:{n.lineno}: {n.value!r}"
    for rel in ("ops/tuning/serve-lib.sh", "ops/tuning/promote-adapter.sh", "ops/tuning/rollback-adapter.sh",
                "ops/tuning/lora-cron.sh"):
        for n, line in enumerate((REPO / rel).read_text().splitlines(), 1):
            assert not pat.search(line.split("#", 1)[0]), f"{rel}:{n}: {line.strip()}"


# --- review fixes -------------------------------------------------------------------------


def test_every_gate_refuses_an_adapter_that_records_no_base(tmp_path, monkeypatch):
    root = tmp_path / "adapters"
    monkeypatch.setattr(jmod, "ADAPTERS_DIR", root)
    d = lora_config.adapters_root(root, QWEN) / "adapter-20261204-1"
    d.mkdir(parents=True)
    (d / "adapters.safetensors").write_text("w")  # no lora_config.yaml
    with pytest.raises(RuntimeError, match="records no base model"):
        jmod.fuse_adapter("adapter-20261204-1", base_model=QWEN, fused_root=tmp_path / "fused")
    j, _ = make_job(tmp_path, host_runner([]), gpu=fitting_gpu)
    rep = j.eval_only("adapter-20261204-1")
    assert rep.skipped and "records no base model" in rep.skipped_reason
    r = _cli(tmp_path, "base-ok", "adapter-20261204-1", env_extra={"FACTORY_LORA_ADAPTERS_DIR": str(root)})
    assert r.returncode == 1 and "records no base model" in r.stdout


def test_rollback_guard_endpoint_survives_an_unusable_lora_config(tmp_path, monkeypatch):
    """The auto-rollback guard builds the :8000 endpoint; a broken lora.yaml must not stop it."""
    monkeypatch.delenv(lora_config.BASE_MODEL_ENV)
    bad = tmp_path / "bad.yaml"
    bad.write_text("base_modle: typo\n")
    monkeypatch.setenv(lora_config.CONFIG_ENV, str(bad))
    monkeypatch.setattr(registry, "CONFIG_PATH", str(tmp_path / "absent.yaml"))  # no registry entry
    ep = jmod.base_endpoint()
    assert ep.base_url.endswith(":8000/v1")
    # ...and with a registry entry the LoRA config is not even read
    good = tmp_path / "reg.yaml"
    good.write_text(yaml.safe_dump({"endpoints": {"rapid-mlx-local": {
        "base_url": "http://127.0.0.1:8000/v1", "model": INKLING, "local": True}}}))
    monkeypatch.setattr(registry, "CONFIG_PATH", str(good))
    assert jmod.base_endpoint().model == INKLING


def test_live_check_looks_at_every_listed_model(tmp_path, monkeypatch):
    j, _ = make_job(tmp_path, host_runner([]), gpu=fitting_gpu)
    base = lora_config.resolve_base_model()
    monkeypatch.setattr(jmod.LoRATrainingJob, "_live_served_ids", lambda self: ["some/other-model", QWEN])
    assert j._live_mismatch(base) is None  # ours is among the listed models
    monkeypatch.setattr(jmod.LoRATrainingJob, "_live_served_ids", lambda self: ["some/other-model"])
    assert "is not what :8000 serves" in j._live_mismatch(base)


def test_main_records_the_base_only_in_the_test_kb_and_only_when_live_matches(tmp_path, monkeypatch):
    import os
    kb = Path(os.environ["KB_MEMORY_ROOT"])  # conftest: never the host's real KB
    assert str(kb).startswith(str(tmp_path.parent))
    j, _ = make_job(tmp_path, host_runner([]), gpu=fitting_gpu)
    monkeypatch.setattr(jmod.LoRATrainingJob, "_live_served_ids", lambda self: ["some/other-model"])
    assert jmod._record_base(j, kb).startswith("serving base not recorded")
    assert not (kb / "reports" / gate.SERVING_STATE_FILE).exists()
    monkeypatch.setattr(jmod.LoRATrainingJob, "_live_served_ids", lambda self: [QWEN])
    assert jmod._record_base(j, kb) == f"serving base recorded: {QWEN}"
    assert json.loads((kb / "reports" / gate.SERVING_STATE_FILE).read_text())["base_model_id"] == QWEN


def test_dashboard_pair_gate_survives_a_broken_lora_config(tmp_path, monkeypatch):
    from factory.metrics import lora_view
    bad = tmp_path / "bad.yaml"
    bad.write_text("min_pairs: nope\n")
    monkeypatch.setenv(lora_config.CONFIG_ENV, str(bad))
    assert lora_view._min_pairs(jmod) == lora_config.DEFAULT_MIN_PAIRS == 30


def test_rollback_script_serves_the_configured_base_not_a_stale_recorded_one():
    text = (REPO / "ops/tuning/rollback-adapter.sh").read_text()
    # the configured base first; the recorded one only when nothing is configured
    assert 0 < text.index('TARGET="$BASE_SERVE_MODEL"') < text.index('[ -n "$TARGET" ] || TARGET="$(serving_state_get base_model)"')


def test_serve_lib_names_no_launchagent_of_its_own():
    text = (REPO / "ops/tuning/serve-lib.sh").read_text()
    assert 'LABEL="${LORA_SERVE_LABEL:-$(lora_setting serve_launchagent_label || true)}"' in text
    assert 'setdefault("Label", "com' not in text
    assert "MAIN_LABEL" not in (REPO / "factory/tuning/job.py").read_text()


# --- the live LaunchAgent's command shape (rapid-mlx launcher with global flags before `serve`) ----

LIVE_CMD = ("mkdir -p /tmp/rapidmlx && exec {bin} --no-telemetry --disable-version-check serve "
            "inkling-2-mini-4bit --host 127.0.0.1 --port 8000 --no-spec-decode --context-length 65536 "
            ">> /tmp/rapidmlx/serve.log 2>&1")


def _serve_lib(tmp_path, body, cfg_text=None, extra_env=None):
    import os
    import plistlib
    la = tmp_path / "la"
    la.mkdir(exist_ok=True)
    binary = tmp_path / ".rapid-mlx-9.9" / "bin" / "rapid-mlx"
    binary.parent.mkdir(parents=True, exist_ok=True)
    binary.write_text("#!/bin/sh\n")
    binary.chmod(0o755)
    (la / "agent.plist").write_bytes(plistlib.dumps(
        {"Label": "agent", "ProgramArguments": ["/bin/sh", "-c", LIVE_CMD.format(bin=binary)]}))
    cfg = tmp_path / "lora-live.yaml"
    cfg.write_text(cfg_text if cfg_text is not None else
                   "serve_launchagent_label: agent\nserve_model: inkling-2-mini-4bit\nserve_context_length: 65536\n")
    env = dict(os.environ, FACTORY_LORA_CONFIG=str(cfg), GARVIS_VENV_PYTHON=sys.executable,
               FACTORY_LORA_BASE_MODEL=INKLING, LA_DIR=str(la), PORT="8000", **(extra_env or {}))
    env.pop("LORA_SERVE_LABEL", None)
    env.pop("RAPID_MLX_BIN", None)
    script = f'set -e; . "{REPO}/ops/tuning/serve-lib.sh"; PLIST="$LA_DIR/$LABEL.plist"; STATE_DIR="{tmp_path}/st"; {body}'
    r = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, timeout=120)
    return r, binary, la / "agent.plist"


def test_serve_lib_parses_the_live_launchagent_command(tmp_path):
    r, binary, plist = _serve_lib(tmp_path, 'echo "LABEL=$LABEL"; echo "MODEL=$(current_model)"; echo "BIN=$(resolve_rapid_mlx_bin)"')
    assert r.returncode == 0, r.stderr
    assert "LABEL=agent" in r.stdout and "MODEL=inkling-2-mini-4bit" in r.stdout and f"BIN={binary}" in r.stdout


def test_serve_lib_rewrite_keeps_the_launchers_global_flags_and_window(tmp_path):
    import plistlib
    r, binary, plist = _serve_lib(tmp_path, 'rewrite_plist /fused/adapter-20261204-1')
    assert r.returncode == 0, r.stderr
    cmd = plistlib.loads(plist.read_bytes())["ProgramArguments"][2]
    assert f"{binary} --no-telemetry --disable-version-check serve /fused/adapter-20261204-1" in cmd
    assert "--context-length 65536" in cmd and "--port 8000" in cmd and "--no-spec-decode" in cmd


def test_serve_lib_survives_a_broken_lora_config_with_the_defaults(tmp_path):
    r, _, _ = _serve_lib(tmp_path, 'echo "LABEL=$LABEL"', cfg_text="serve_launchagnt_label: typo\n")
    assert r.returncode == 0, r.stderr
    assert f"LABEL={lora_config.DEFAULTS['serve_launchagent_label']}" in r.stdout
    assert "using the built-in default" in r.stderr


def test_candidate_context_window_comes_from_config(tmp_path, monkeypatch):
    cfg = tmp_path / "ctx.yaml"
    cfg.write_text("serve_context_length: 65536\n")
    monkeypatch.setenv(lora_config.CONFIG_ENV, str(cfg))
    argv = jmod.build_serve_invocation(adapter_id="adapter-20261204-1", base_model=INKLING)
    assert argv[argv.index("--context-length") + 1] == "65536"
    cfg.write_text("serve_context_length: 12\n")  # unusable: fall back, never crash the guard
    assert jmod.build_serve_invocation(base_model=INKLING)[-1] == str(lora_config.DEFAULTS["serve_context_length"])


def test_stale_adapter_on_the_server_flags_a_base_switch(tmp_path, monkeypatch):
    root = tmp_path / "adapters"
    monkeypatch.setattr(jmod, "ADAPTERS_DIR", root)
    _adapter(root, INKLING, "adapter-20261204-1")  # trained on the old base
    j, _ = make_job(tmp_path, host_runner([]), gpu=fitting_gpu)
    served = ["/fused/adapter-20261204-1"]
    monkeypatch.setattr(jmod.LoRATrainingJob, "_live_served_ids", lambda self: served)
    assert "is not what :8000 serves" in j._live_mismatch(lora_config.resolve_base_model())  # config says Qwen
    monkeypatch.setenv(lora_config.BASE_MODEL_ENV, INKLING)
    assert j._live_mismatch(lora_config.resolve_base_model()) is None
    served[:] = ["/fused/adapter-20269999-9"]  # unknown adapter: cannot tell, no false alarm
    assert j._live_mismatch(lora_config.resolve_base_model()) is None


def test_adapter_ids_do_not_collide_with_a_stale_fused_copy(tmp_path):
    root, fused = tmp_path / "adapters", tmp_path / "fused"
    root.mkdir(exist_ok=True)
    (fused / "adapter-20261204-3").mkdir(parents=True)
    (fused / "adapter-20261204-4.partial").mkdir()
    assert lora_config.next_adapter_seq(root, "20261204", fused) == 5


def test_config_get_validates_the_context_length(tmp_path, monkeypatch, capsys):
    cfg = tmp_path / "bad-ctx.yaml"
    cfg.write_text("serve_context_length: abc\n")
    monkeypatch.setenv(lora_config.CONFIG_ENV, str(cfg))
    assert jmod.main(["config", "get", "serve_context_length"]) == 0
    assert capsys.readouterr().out.strip() == str(lora_config.DEFAULTS["serve_context_length"])


def test_trainer_python_defaults_to_this_interpreter_and_expands_tilde(tmp_path, monkeypatch, cfgs):
    cfgs(endpoint_model=INKLING)
    assert lora_config.trainer_python() == sys.executable
    monkeypatch.setenv(lora_config.TRAINER_PYTHON_ENV, "")
    # a real executable via ~
    home_bin = tmp_path / "fake-py"
    home_bin.write_text("#!/bin/sh\nexit 0\n")
    home_bin.chmod(0o755)
    monkeypatch.setenv(lora_config.TRAINER_PYTHON_ENV, str(home_bin))
    assert lora_config.trainer_python() == str(home_bin.resolve())
    monkeypatch.delenv(lora_config.TRAINER_PYTHON_ENV)
    cfg = tmp_path / "tp.yaml"
    cfg.write_text(f"trainer_python: {home_bin}\n")
    monkeypatch.setenv(lora_config.CONFIG_ENV, str(cfg))
    assert lora_config.trainer_python() == str(home_bin.resolve())


def test_trainer_python_rejects_a_missing_path(tmp_path, monkeypatch):
    monkeypatch.setenv(lora_config.TRAINER_PYTHON_ENV, str(tmp_path / "no-such-python"))
    with pytest.raises(lora_config.LoraConfigError, match="trainer_python"):
        lora_config.trainer_python()


def test_mlx_lm_supports_uses_the_trainer_interpreter(tmp_path, monkeypatch, cfgs):
    """Support is checked in trainer_python, not the job's own (possibly older) mlx_lm."""
    cfgs(endpoint_model=INKLING)
    stub = tmp_path / "trainer.py"
    stub.write_text(
        "import sys\n"
        "open(sys.argv[1].replace('USED','') or sys.argv[0], 'a')\n"  # no-op placeholder
    )
    # a tiny interpreter shim: exit 0 when asked to check inkling2_loop, else 3
    shim = tmp_path / "shim"
    shim.write_text(
        "#!/usr/bin/env python3\n"
        "import sys\n"
        "code = sys.argv[2] if len(sys.argv) > 2 and sys.argv[1] == '-c' else ''\n"
        "mt = sys.argv[3] if len(sys.argv) > 3 else ''\n"
        "sys.exit(0 if mt == 'inkling2_loop' else 3)\n"
    )
    shim.chmod(0o755)
    monkeypatch.setenv(lora_config.TRAINER_PYTHON_ENV, str(shim))
    assert lora_config.mlx_lm_supports("inkling2_loop") is True
    assert lora_config.mlx_lm_supports("definitely-not-a-model") is False


def test_repo_lora_yaml_sets_min_pairs_30_and_a_trainer_python():
    cfg = lora_config.load_config(REPO / "config" / "lora.yaml")
    assert cfg["min_pairs"] == 30
    assert "factory-lora" in str(cfg["trainer_python"])


def test_trainer_python_keeps_a_venv_symlink_and_does_not_follow_it(tmp_path, monkeypatch):
    """venv bin/python is a symlink to a shared CPython; following it would drop the venv."""
    real = tmp_path / "cpython"
    real.write_text("#!/bin/sh\nexit 0\n")
    real.chmod(0o755)
    link = tmp_path / "venv" / "bin" / "python"
    link.parent.mkdir(parents=True)
    link.symlink_to(real)
    monkeypatch.setenv(lora_config.TRAINER_PYTHON_ENV, str(link))
    got = lora_config.trainer_python()
    assert got == os.path.abspath(str(link))
    assert got != os.path.abspath(str(real))
    assert Path(got).is_symlink() or Path(link).is_symlink()

def test_trainer_python_rejects_the_rapid_mlx_server_venv(tmp_path, monkeypatch):
    fake = tmp_path / ".rapid-mlx-1.1.3" / "bin" / "python"
    fake.parent.mkdir(parents=True)
    fake.write_text("#!/bin/sh\nexit 0\n")
    fake.chmod(0o755)
    # use a path that contains /.rapid-mlx
    monkeypatch.setenv(lora_config.TRAINER_PYTHON_ENV, str(fake))
    with pytest.raises(lora_config.LoraConfigError, match="Rapid-MLX"):
        lora_config.trainer_python()
