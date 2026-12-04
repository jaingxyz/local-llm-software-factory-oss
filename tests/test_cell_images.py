"""factory-46c-s8: worker Job image, stub-model image, Kustomize wiring.

No Docker and no cluster needed:

* The stub model runs in-process and is driven by the real model contract
  tests (tests/contract/test_model_contract.py) with ``resolve`` pointed at it.
* The worker entrypoint runs against this checkout (FACTORY_HOME=repo root).
* Dockerfiles / .dockerignore / image refs are checked statically.
* scripts/cell-images-build.sh runs in dry-run and with a missing docker
  (skip path).

The real ``docker build`` is opt-in: FACTORY_DOCKER_BUILD=1 and a reachable
docker daemon; otherwise those tests skip.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

import pytest
import yaml

from factory.cell import images as cell_images
from factory.cell import stub_model
from factory.cell.deploy_stub import render_kustomize, validate_manifests
from factory.model.registry import Endpoint, ModelClient

REPO = Path(__file__).resolve().parent.parent
CELL = REPO / "deploy" / "cell"
WORKER_DIR = CELL / "images" / "worker"
STUB_DIR = CELL / "images" / "stub-model"
ENTRYPOINT = WORKER_DIR / "entrypoint.sh"
BUILD_SCRIPT = REPO / "scripts" / "cell-images-build.sh"


# ---------------------------------------------------------------------------
# Stub model server
# ---------------------------------------------------------------------------

@pytest.fixture()
def stub():
    srv, base = stub_model.serve_in_thread()
    try:
        yield base
    finally:
        srv.shutdown()
        srv.server_close()


def _client(base: str) -> ModelClient:
    return ModelClient(Endpoint(name="stub", base_url=base, model=stub_model.STUB_MODEL_ID), timeout=5)


def _post(base: str, body: bytes, path: str = "/chat/completions") -> int:
    req = urllib.request.Request(base + path, data=body, method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


class TestStubModel:
    def test_models_and_health(self, stub):
        assert stub_model.STUB_MODEL_ID in _client(stub).models()
        with urllib.request.urlopen(stub.replace("/v1", "/healthz"), timeout=5) as r:
            assert r.read() == b"ok"

    def test_chat_plain(self, stub):
        resp = _client(stub).chat(messages=[{"role": "user", "content": "hi"}], max_tokens=16)
        msg = resp["choices"][0]["message"]
        assert msg["content"] == stub_model.STUB_REPLY
        assert resp["choices"][0]["finish_reason"] == "stop"

    def test_stream(self, stub):
        chunks = list(_client(stub).chat_stream(messages=[{"role": "user", "content": "hi"}]))
        text = "".join(c["choices"][0]["delta"].get("content") or "" for c in chunks)
        assert text == stub_model.STUB_REPLY
        assert chunks[-1]["choices"][0]["finish_reason"] == "stop"

    @pytest.mark.parametrize("choice", [
        "required", {"type": "function", "function": {"name": "lookup_stock"}},
    ])
    def test_forced_tool_call(self, stub, choice):
        tools = [{"type": "function", "function": {"name": "lookup_stock", "parameters": {}}}]
        resp = _client(stub).chat(messages=[{"role": "user", "content": "x"}],
                                  tools=tools, tool_choice=choice)
        calls = resp["choices"][0]["message"]["tool_calls"]
        assert calls[0]["function"]["name"] == "lookup_stock"
        assert json.loads(calls[0]["function"]["arguments"]) == {}

    def test_auto_or_unknown_tool_choice_answers_in_prose(self):
        tools = [{"type": "function", "function": {"name": "a"}}]
        for choice in ("auto", None, {"type": "function", "function": {"name": "zzz"}}):
            body = {"messages": [], "tools": tools, "tool_choice": choice}
            assert stub_model.completion(body)["choices"][0]["message"]["content"] == "pong"

    def test_streamed_tool_call(self):
        tools = [{"type": "function", "function": {"name": "a"}}]
        chunks = list(stub_model.stream_chunks({"messages": [], "tools": tools, "tool_choice": "required"}))
        assert chunks[0]["choices"][0]["delta"]["tool_calls"][0]["function"]["name"] == "a"
        assert chunks[-1]["choices"][0]["finish_reason"] == "tool_calls"

    def test_errors(self, stub):
        assert _post(stub, b"not json") == 400
        assert _post(stub, b'{"messages": "x"}') == 400
        assert _post(stub, b"{}", path="/nope") == 404
        with pytest.raises(urllib.error.HTTPError) as ei:
            urllib.request.urlopen(stub + "/nope", timeout=5)
        assert ei.value.code == 404

    def test_model_contract_suite_passes_against_stub(self, stub, monkeypatch):
        """Run the real S1 model contract tests against the stub."""
        sys.path.insert(0, str(REPO / "tests"))
        try:
            from contract import test_model_contract as mc
        finally:
            sys.path.remove(str(REPO / "tests"))
        ep = Endpoint(name="stub", base_url=stub, model=stub_model.STUB_MODEL_ID)
        monkeypatch.setattr(mc, "resolve", lambda *a, **k: ep)
        mc.test_contract_models_lists_model()
        mc.test_contract_short_completion()
        mc.test_contract_short_stream()
        mc.test_contract_tool_call()  # must pass, not xfail

    def test_server_does_not_log_requests(self, stub, capsys):
        _client(stub).chat(messages=[{"role": "user", "content": "SECRET-PROMPT"}])
        out = capsys.readouterr()
        assert "SECRET-PROMPT" not in out.out + out.err
        assert "POST" not in out.err


# ---------------------------------------------------------------------------
# Worker entrypoint (runs against this checkout; no Docker)
# ---------------------------------------------------------------------------

def _run_entry(tmp_path: Path, *args: str, **env_over: str) -> subprocess.CompletedProcess:
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    prompt = tmp_path / "prompt.md"
    if not prompt.exists():
        prompt.write_text("smoke\n")
    env = dict(os.environ)
    env.update(FACTORY_HOME=str(REPO), FACTORY_PYTHON=sys.executable,
               CARD_WORKDIR=str(work), CARD_PROMPT_FILE=str(prompt),
               PYTHONDONTWRITEBYTECODE="1")
    env.update(env_over)
    return subprocess.run(["sh", str(ENTRYPOINT), *args], capture_output=True,
                          text=True, timeout=60, env=env)


class TestWorkerEntrypoint:
    def test_dry_run_execs_strands_session(self, tmp_path):
        r = _run_entry(tmp_path, "--dry-run", MODEL_HEALTH_URL="http://127.0.0.1:9/healthz")
        assert r.returncode == 0, r.stderr
        assert "workdir:" in r.stdout and "tools:" in r.stdout

    def test_missing_workdir(self, tmp_path):
        r = _run_entry(tmp_path, "--dry-run", CARD_WORKDIR=str(tmp_path / "nope"))
        assert r.returncode == 64 and "CARD_WORKDIR" in r.stderr

    def test_missing_prompt(self, tmp_path):
        (tmp_path / "work").mkdir()
        r = _run_entry(tmp_path, "--dry-run", CARD_PROMPT_FILE=str(tmp_path / "nope.md"))
        assert r.returncode == 64 and "CARD_PROMPT_FILE" in r.stderr

    def test_model_wait_times_out(self, tmp_path):
        r = _run_entry(tmp_path, STUB_MODEL_WAIT="1",
                       MODEL_HEALTH_URL="http://127.0.0.1:9/healthz")
        assert r.returncode == 69 and "model not ready" in r.stderr

    def test_model_wait_succeeds_against_stub(self, tmp_path, stub):
        health = stub.replace("/v1", "/healthz")
        r = _run_entry(tmp_path, "--dry-run", STUB_MODEL_WAIT="3", MODEL_HEALTH_URL=health)
        assert r.returncode == 0, r.stderr


# ---------------------------------------------------------------------------
# Dockerfiles, .dockerignore, requirement pins (static; personal data guard)
# ---------------------------------------------------------------------------

def _instructions(dockerfile: Path):
    for line in dockerfile.read_text().splitlines():
        s = line.strip()
        if s and not s.startswith("#"):
            yield s


def _copy_sources(dockerfile: Path):
    for s in _instructions(dockerfile):
        if s.upper().startswith("COPY "):
            parts = [p for p in s.split()[1:] if not p.startswith("--")]
            yield from parts[:-1]


def _dockerignore():
    lines = [l.strip() for l in (REPO / ".dockerignore").read_text().splitlines()]
    return [l for l in lines if l and not l.startswith("#")]


DOCKERFILES = [WORKER_DIR / "Dockerfile", STUB_DIR / "Dockerfile"]
# Paths that must never reach an image (class P / runtime state / secrets).
FORBIDDEN = ("state", "config/repos.yaml", "garvis-memory", "datasets", ".git",
             ".factory", "bench", "docs", "tests", "ops")


class TestDockerfiles:
    @pytest.mark.parametrize("df", DOCKERFILES, ids=lambda p: p.parent.name)
    def test_no_broad_copy_add_or_push(self, df):
        for s in _instructions(df):
            up = s.upper()
            assert not up.startswith("ADD "), s
            assert "PUSH" not in up, s
        for src in _copy_sources(df):
            assert src not in (".", "./", "*", "/"), f"broad COPY in {df}: {src}"

    @pytest.mark.parametrize("df", DOCKERFILES, ids=lambda p: p.parent.name)
    def test_runs_as_non_root(self, df):
        users = [s.split()[1] for s in _instructions(df) if s.upper().startswith("USER ")]
        assert users and users[-1].split(":")[0] not in ("0", "root")

    @pytest.mark.parametrize("df", DOCKERFILES, ids=lambda p: p.parent.name)
    def test_copy_sources_are_allowlisted_and_not_personal(self, df):
        allow = [l[1:].rstrip("/") for l in _dockerignore() if l.startswith("!")]
        for src in _copy_sources(df):
            src = src.rstrip("/")
            assert (REPO / src).exists(), src
            assert any(src == a or src.startswith(a + "/") for a in allow), (
                f"{src} is excluded by .dockerignore")
            assert not any(src == f or src.startswith(f + "/") for f in FORBIDDEN), src

    def test_dockerignore_is_allowlist_without_personal_paths(self):
        lines = _dockerignore()
        assert lines[0] == "*"
        allow = [l[1:].rstrip("/") for l in lines if l.startswith("!")]
        assert set(allow) == {
            "factory", "config/factory-flags.yaml", "config/model-endpoints.yaml",
            "config/cost-caps.yaml", "deploy/cell/images",
        }
        for a in allow:
            assert not any(a == f or a.startswith(f + "/") or f.startswith(a + "/")
                           for f in FORBIDDEN), a
        assert "**/__pycache__" in lines

    def test_factory_package_ships_code_only(self):
        tracked = subprocess.run(["git", "ls-files", "factory"], cwd=REPO,
                                 capture_output=True, text=True, check=True).stdout.split()
        assert tracked and all(p.endswith(".py") for p in tracked), [
            p for p in tracked if not p.endswith(".py")]

    def test_worker_requirements_match_repo_pins(self):
        def pins(path):
            out = {}
            for line in path.read_text().splitlines():
                line = line.split("#", 1)[0].strip()
                if "==" in line:
                    name, ver = line.split("==", 1)
                    out[name.split("[", 1)[0].lower()] = (name, ver)
            return out
        repo, worker = pins(REPO / "requirements.txt"), pins(WORKER_DIR / "requirements.txt")
        for key, val in worker.items():
            if key in repo:
                assert repo[key] == val, (key, repo[key], val)
        assert "mlx-lm" not in worker
        assert {"strands-agents", "strands-agents-tools", "openai", "pyyaml"} <= set(worker)

    def test_entrypoint_targets_harness(self):
        text = ENTRYPOINT.read_text()
        assert "factory/engine/strands_session.py" in text
        assert (REPO / "factory/engine/strands_session.py").exists()
        assert os.access(ENTRYPOINT, os.X_OK) and os.access(BUILD_SCRIPT, os.X_OK)


# ---------------------------------------------------------------------------
# Image refs wired into Kustomize / values / Job / build script
# ---------------------------------------------------------------------------

def _job_docs(text: str):
    docs = [d for d in yaml.safe_load_all(text) if d]
    job = next(d for d in docs if d["kind"] == "Job")
    return docs, job


class TestImageWiring:
    def test_kustomization_images(self):
        data = yaml.safe_load((CELL / "kustomization.yaml").read_text())
        got = {i["name"]: f"{i['newName']}:{i['newTag']}" for i in data["images"]}
        assert got == {i.repository: i.ref for i in cell_images.IMAGES.values()}

    def test_values_local(self):
        vals = yaml.safe_load((CELL / "values-local.yaml").read_text())["images"]
        assert set(vals) == set(cell_images.IMAGES)
        for key, img in cell_images.IMAGES.items():
            v = vals[key]
            assert (v["repository"], v["tag"], v["dockerfile"]) == (img.repository, img.tag, img.dockerfile)
            assert v["pullPolicy"] == "Never"
            assert (REPO / img.dockerfile).exists()

    def test_build_script_pins_same_refs(self):
        text = BUILD_SCRIPT.read_text()
        assert f'WORKER_IMAGE="{cell_images.WORKER.ref}"' in text
        assert f'WORKER_DOCKERFILE="{cell_images.WORKER.dockerfile}"' in text
        assert f'STUB_IMAGE="{cell_images.STUB_MODEL.ref}"' in text
        assert f'STUB_DOCKERFILE="{cell_images.STUB_MODEL.dockerfile}"' in text

    def test_job_template_uses_local_images_and_sidecar(self):
        docs, job = _job_docs((CELL / "job-template.yaml").read_text())
        spec = job["spec"]
        assert spec["suspend"] is True
        pod = spec["template"]["spec"]
        (side,) = pod["initContainers"]
        (worker,) = pod["containers"]
        assert side["image"] == cell_images.STUB_MODEL.ref
        assert side["restartPolicy"] == "Always"  # native sidecar
        assert worker["image"] == cell_images.WORKER.ref
        for c in (side, worker):
            assert c["imagePullPolicy"] == "Never"
            assert c["securityContext"]["allowPrivilegeEscalation"] is False
        env = {e["name"]: e["value"] for e in worker["env"]}
        assert env["FACTORY_DATA_CLASS"] == "O"
        assert worker["args"] == ["--dry-run"]
        # Prompt ConfigMap ships in the same file, so raw-YAML fallback has it.
        cm_name = next(v["configMap"]["name"] for v in pod["volumes"] if "configMap" in v)
        assert any(d["kind"] == "ConfigMap" and d["metadata"]["name"] == cm_name for d in docs)
        assert "nvidia.com/gpu" not in str(job)

    def test_raw_render_still_validates(self, tmp_path):
        missing = tmp_path / "no-kustomize"
        out = render_kustomize(str(CELL), kustomize_bin=str(missing))
        assert validate_manifests(out) == []
        _, job = _job_docs(out)
        assert job["spec"]["template"]["spec"]["containers"][0]["image"] == cell_images.WORKER.ref

    @pytest.mark.skipif(shutil.which("kubectl") is None, reason="kubectl not installed")
    def test_kubectl_kustomize_applies_images(self):
        r = subprocess.run(["kubectl", "kustomize", str(CELL)], capture_output=True,
                           text=True, timeout=60)
        assert r.returncode == 0, r.stderr
        assert validate_manifests(r.stdout) == []
        _, job = _job_docs(r.stdout)
        pod = job["spec"]["template"]["spec"]
        assert pod["containers"][0]["image"] == cell_images.WORKER.ref
        assert pod["initContainers"][0]["image"] == cell_images.STUB_MODEL.ref


# ---------------------------------------------------------------------------
# Build script (no Docker required)
# ---------------------------------------------------------------------------

def _script(*args: str, **env_over: str) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env.update(env_over)
    return subprocess.run(["bash", str(BUILD_SCRIPT), *args], capture_output=True,
                          text=True, timeout=60, env=env)


class TestBuildScript:
    def test_default_is_dry_run(self):
        r = _script()
        assert r.returncode == 0, r.stderr
        assert "DRY-RUN" in r.stdout
        for img in cell_images.IMAGES.values():
            assert f"-t {img.ref}" in r.stdout

    def test_only_filter(self):
        r = _script("--only", "stub-model")
        assert r.returncode == 0
        assert cell_images.STUB_MODEL.ref in r.stdout
        assert cell_images.WORKER.ref not in r.stdout
        assert _script("--only", "bogus").returncode == 2

    def test_unknown_arg(self):
        assert _script("--push").returncode == 2

    def test_no_push_code_path(self):
        code = [l for l in BUILD_SCRIPT.read_text().splitlines()
                if l.strip() and not l.strip().startswith("#")]
        import re
        assert not any(re.search(r"\bpush\b", l) for l in code), code

    def test_missing_docker_skips(self, tmp_path):
        r = _script("--build", CELL_DOCKER=str(tmp_path / "no-docker"))
        assert r.returncode == 0 and r.stdout.startswith("SKIP:")

    def test_missing_docker_fails_when_required(self, tmp_path):
        r = _script("--build", CELL_DOCKER=str(tmp_path / "no-docker"),
                    CELL_IMAGES_REQUIRE_DOCKER="1")
        assert r.returncode == 3

    def test_docker_daemon_down_skips(self, tmp_path):
        fake = tmp_path / "docker"
        fake.write_text("#!/bin/sh\necho \"$@\" >> \"$(dirname \"$0\")/calls\"\nexit 1\n")
        fake.chmod(0o755)
        r = _script("--build", CELL_DOCKER=str(fake))
        assert r.returncode == 0 and "daemon not reachable" in r.stdout
        assert (tmp_path / "calls").read_text().split() == ["info"]

    def test_build_invokes_docker_build_only(self, tmp_path):
        fake = tmp_path / "docker"
        fake.write_text("#!/bin/sh\necho \"$@\" >> \"$(dirname \"$0\")/calls\"\nexit 0\n")
        fake.chmod(0o755)
        r = _script("--build", CELL_DOCKER=str(fake))
        assert r.returncode == 0, r.stderr
        calls = (tmp_path / "calls").read_text().splitlines()
        assert calls[0] == "info"
        assert [c.split()[0] for c in calls[1:]] == ["build", "build"]
        for img in cell_images.IMAGES.values():
            assert any(f"-t {img.ref}" in c and img.dockerfile in c for c in calls)
        assert "nothing pushed" in r.stdout


# ---------------------------------------------------------------------------
# Opt-in real docker build (FACTORY_DOCKER_BUILD=1)
# ---------------------------------------------------------------------------

def _docker_ok() -> bool:
    if os.environ.get("FACTORY_DOCKER_BUILD") != "1" or not shutil.which("docker"):
        return False
    return subprocess.run(["docker", "info"], capture_output=True, timeout=30).returncode == 0


@pytest.mark.skipif(not _docker_ok(), reason="set FACTORY_DOCKER_BUILD=1 with a running docker daemon")
def test_real_docker_build_and_worker_dry_run():
    r = _script("--build", CELL_IMAGES_REQUIRE_DOCKER="1")
    assert r.returncode == 0, r.stdout + r.stderr
    ls = subprocess.run(
        ["docker", "run", "--rm", "--entrypoint", "sh", cell_images.WORKER.ref, "-c",
         "ls /opt/factory/config; test ! -e /opt/factory/state && test ! -e /opt/factory/.git && echo CLEAN"],
        capture_output=True, text=True, timeout=120)
    assert ls.returncode == 0, ls.stderr
    assert "repos.yaml" not in ls.stdout and "CLEAN" in ls.stdout
