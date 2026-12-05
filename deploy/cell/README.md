# factory-cell-controller — Kustomize deployment (local stub)

## Scope

This directory contains Kustomize overlays for deploying the
**factory-cell-controller** onto a local cluster (kind / k3d).  It is a
**stub** — no real cluster is required to run the tests, and the scripts
default to ``--dry-run``.

### What is included

- **Kustomization** (`kustomization.yaml`) — base + overlays.
- **Deployment** (`deployment.yaml`) — Deployment manifest for
  `factory-cell-controller` (read-only; no GPU node-pool references).

- **scale-to-zero notes** — comments in the Deployment about how
  `scale_to_zero()` maps to a Deployment with 0 replicas.

- **Worker Job template** (`job-template.yaml`, factory-46c) — one card
  harness round per Job: the `factory-cell-worker:local` container runs
  `factory/engine/strands_session.py`; a `factory-stub-model:local` native
  sidecar (k8s >= 1.29) serves an OpenAI-compatible stub on
  `127.0.0.1:8000` (the harness only calls loopback models).  Default
  args are `--dry-run` against a smoke-prompt ConfigMap.  The Job is
  **suspended** (`suspend: true`) and `imagePullPolicy: Never`.
- **Images** (`images/`, factory-46c) — `images/worker/Dockerfile`,
  `images/stub-model/Dockerfile`; see *Local images* below.
- **Image locals** — `kustomization.yaml` `images:` and
  `values-local.yaml` (Helm-style values for a future chart) pin
  `factory-cell-worker:local` and `factory-stub-model:local`;
  `factory/cell/images.py` is the Python copy.  `tests/test_cell_images.py`
  keeps all of them (and `scripts/cell-images-build.sh`) in sync.

### What is NOT included (out of scope)

- GPU node-pool configuration and the vLLM image (factory-46e).
- Registry push to any registry (local build only; no push code path).
- Any cloud_cell flag flip (``cloud_cell`` stays ``off``).

## Local stub usage

### Prerequisites

- ``kind`` or ``k3d`` installed (scripts default to ``--dry-run``).
- ``kubectl`` available (for ``--dry-run=client`` rendering).
- ``kustomize`` (``kustomize build``) or ``helm`` (``helm template``).

## Local images (factory-46c)

Build context is the repo root.  `/.dockerignore` is an **allowlist**
(`*` first): only `factory/` (Python code), `config/factory-flags.yaml`,
`config/model-endpoints.yaml`, `config/cost-caps.yaml` and
`deploy/cell/images/` are visible to `docker build`.

**Personal data never goes into an image.** No class P data, no KB /
`garvis-memory`, no `state/`, no `.git`, no secrets, and not
`config/repos.yaml` (it lists personal paths).  The worker reads the KB
only if one is mounted (`worker_kb` + `KB_MEMORY_ROOT`); none ever should
be, so the KB hook fails closed.  Do not mount personal data into the
pod, and do not add paths to `.dockerignore` without the same review.

```bash
# Dry-run (default): print the docker build commands.
scripts/cell-images-build.sh

# Build both images locally (needs a running docker daemon, e.g. colima).
scripts/cell-images-build.sh --build
scripts/cell-images-build.sh --build --only stub-model

# Build and load into the kind (or k3d) `factory-cell` cluster.
scripts/cell-images-build.sh --build --load
```

Docker missing or daemon down => `SKIP:` and exit 0 (CI never needs
Docker).  `CELL_IMAGES_REQUIRE_DOCKER=1` turns that into exit 3.  The
script has no push path; images are never pushed to any registry.

Smoke tests by hand:

```bash
# Stub model on the host (bind all interfaces only for docker -p).
docker run --rm -e STUB_MODEL_HOST=0.0.0.0 -p 18000:8000 factory-stub-model:local
curl -s localhost:18000/v1/models

# Worker dry-run (mount a dir with prompt.md; with colima use a dir under $HOME).
docker run --rm -v "$HOME/tmp/prompt:/prompt:ro" factory-cell-worker:local --dry-run

# Sidecar topology without a cluster: share the stub's network namespace.
cid=$(docker run -d factory-stub-model:local)
docker run --rm --network container:$cid -v "$HOME/tmp/prompt:/prompt:ro" factory-cell-worker:local --dry-run
docker rm -f $cid
```

The same checks without publishing host ports:

```bash
scripts/cell-images-smoke.sh factory-stub-model:local deploy/cell/images/stub-model/Dockerfile
scripts/cell-images-smoke.sh factory-cell-worker:local deploy/cell/images/worker/Dockerfile
```

GitHub Actions (template `ops/oss/image-build.yml`, also shipped as
`.github/workflows/image-build.yml` so this repo's pull requests run it)
builds each image and runs that smoke script when a Dockerfile, the worker
requirements, or the workflow changes, and weekly on main.

Worker entrypoint env: `CARD_WORKDIR` (`/work`), `CARD_PROMPT_FILE`
(`/prompt/prompt.md`), `STUB_MODEL_WAIT` (seconds, `30`; `0` skips),
`MODEL_HEALTH_URL` (`http://127.0.0.1:8000/healthz`).  Exit 64 = bad
workdir/prompt, 69 = model not ready; otherwise the harness exit code.

Tests (no Docker needed; the stub runs in-process and passes the S1
model contract suite):

```bash
PYTHONDONTWRITEBYTECODE=1 python -m pytest -q -p no:cacheprovider tests/test_cell_images.py
# Opt-in real build + image content check:
FACTORY_DOCKER_BUILD=1 PYTHONDONTWRITEBYTECODE=1 python -m pytest -q -p no:cacheprovider tests/test_cell_images.py
```

## GPU path

GPU node-pool configuration is held in **factory-46e** (not merged yet).
This stub intentionally contains no GPU references.

## Tests

Tests render the Kustomize output in dry mode without a cluster:

```bash
PYTHONDONTWRITEBYTECODE=1 python -m pytest -q -p no:cacheprovider tests/test_cell_deploy_stub.py
```

### Deploy (stub)

```bash
# Dry-run only — no cluster touched.
./scripts/cell-kind-up.sh

# Actually apply to a local cluster (requires CLOUD_CELL_LOCAL=1 and --apply).
CLOUD_CELL_LOCAL=1 ./scripts/cell-kind-up.sh --apply
```

### Undeploy (stub)

```bash
./scripts/cell-kind-down.sh
CLOUD_CELL_LOCAL=1 ./scripts/cell-kind-down.sh --apply
```

### Environment variables

| Variable            | Default       | Description                              |
|---------------------|---------------|------------------------------------------|
| `CELL_KIND_CLUSTER` | `factory-cell` | Name of the kind cluster.               |
| `CELL_K3D_CLUSTER`  | `factory-cell` | Name of the k3d cluster (used if no kind context). |
| `CELL_NAMESPACE`    | `factory`      | Kubernetes namespace.                   |
| `CELL_KUSTOMIZE`    | `kustomize`    | Path to kustomize binary.               |
| `CELL_HELM`         | `helm`         | Path to helm binary (unused in stub).   |
| `CELL_KUBECTL`      | `kubectl`      | Path to kubectl binary.                 |
| `CLOUD_CELL_LOCAL`  | *(unset)*      | Must be `"1"` to actually apply.        |

### Notes

- The Job template is **suspended** (`suspend: true`) by default.
  Build and `--load` the images before unsuspending it on a local cluster.
- The `labels:` field (with `includeSelectors: true`) replaces the
  deprecated `commonLabels:` in `kustomization.yaml`.
- The `--apply` path looks up `kubectl config get-contexts -o name` and
  pins to `kind-${CELL_KIND_CLUSTER}` if present, else
  `k3d-${CELL_K3D_CLUSTER}`.  If neither exists it refuses — it never
  applies to any other context (e.g. EKS/GKE/AKS).
- If `kustomize build` / `kubectl kustomize` fails, the script warns and
  discards the tool output; error text is never treated as manifests.
