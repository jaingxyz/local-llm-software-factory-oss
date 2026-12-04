#!/usr/bin/env bash
# cell-images-build.sh — build the cell worker Job + stub-model images LOCALLY
# (factory-46c-s8).  Never pushes to any registry; there is no push code path.
#
# Usage:
#   scripts/cell-images-build.sh                # --dry-run (default): print commands
#   scripts/cell-images-build.sh --build        # docker build both images
#   scripts/cell-images-build.sh --build --load # ... then load into kind/k3d
#   scripts/cell-images-build.sh --build --only worker|stub-model
#
# Docker missing or daemon down => prints "SKIP:" and exits 0 so CI without
# Docker passes.  Set CELL_IMAGES_REQUIRE_DOCKER=1 to fail (exit 3) instead.
#
# Env: CELL_DOCKER (docker), CELL_KIND (kind), CELL_K3D (k3d),
#      CELL_KIND_CLUSTER / CELL_K3D_CLUSTER (factory-cell).
# Image refs are pinned here, in deploy/cell/kustomization.yaml `images:`,
# deploy/cell/values-local.yaml and factory/cell/images.py (kept in sync by
# tests/test_cell_images.py).
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DOCKER="${CELL_DOCKER:-docker}"
KIND="${CELL_KIND:-kind}"
K3D="${CELL_K3D:-k3d}"
KIND_CLUSTER="${CELL_KIND_CLUSTER:-factory-cell}"
K3D_CLUSTER="${CELL_K3D_CLUSTER:-factory-cell}"

WORKER_IMAGE="factory-cell-worker:local"
WORKER_DOCKERFILE="deploy/cell/images/worker/Dockerfile"
STUB_IMAGE="factory-stub-model:local"
STUB_DOCKERFILE="deploy/cell/images/stub-model/Dockerfile"

MODE="dry-run"
LOAD=0
ONLY=""
while [ $# -gt 0 ]; do
    case "$1" in
        --dry-run) MODE="dry-run" ;;
        --build) MODE="build" ;;
        --load) LOAD=1 ;;
        --only) shift; ONLY="${1:-}" ;;
        -h|--help) sed -n '2,20p' "$0"; exit 0 ;;
        *) echo "ERROR: unknown argument: $1" >&2; exit 2 ;;
    esac
    shift
done

TARGETS=()
case "$ONLY" in
    "") TARGETS=("$WORKER_IMAGE|$WORKER_DOCKERFILE" "$STUB_IMAGE|$STUB_DOCKERFILE") ;;
    worker) TARGETS=("$WORKER_IMAGE|$WORKER_DOCKERFILE") ;;
    stub-model) TARGETS=("$STUB_IMAGE|$STUB_DOCKERFILE") ;;
    *) echo "ERROR: --only must be 'worker' or 'stub-model'" >&2; exit 2 ;;
esac

# The allowlist .dockerignore is what keeps personal data out of the build
# context; refuse to build without it.
if [ ! -f "$REPO_ROOT/.dockerignore" ] || ! grep -qx '\*' "$REPO_ROOT/.dockerignore"; then
    echo "ERROR: $REPO_ROOT/.dockerignore missing or not an allowlist ('*' first)" >&2
    exit 4
fi

if [ "$MODE" = "dry-run" ]; then
    echo "DRY-RUN: no images built (pass --build)."
    for t in "${TARGETS[@]}"; do
        echo "  $DOCKER build -f $REPO_ROOT/${t#*|} -t ${t%%|*} $REPO_ROOT"
    done
    [ "$LOAD" -eq 1 ] && echo "  (then load into kind '$KIND_CLUSTER' or k3d '$K3D_CLUSTER')"
    exit 0
fi

skip() {
    if [ "${CELL_IMAGES_REQUIRE_DOCKER:-0}" = "1" ]; then
        echo "ERROR: $1" >&2
        exit 3
    fi
    echo "SKIP: $1; no images built."
    exit 0
}
command -v "$DOCKER" >/dev/null 2>&1 || skip "'$DOCKER' not found"
"$DOCKER" info >/dev/null 2>&1 || skip "docker daemon not reachable"

for t in "${TARGETS[@]}"; do
    image="${t%%|*}"
    dockerfile="${t#*|}"
    echo "BUILD: $image ($dockerfile)"
    "$DOCKER" build -f "$REPO_ROOT/$dockerfile" -t "$image" "$REPO_ROOT"
done

if [ "$LOAD" -eq 1 ]; then
    for t in "${TARGETS[@]}"; do
        image="${t%%|*}"
        if command -v "$KIND" >/dev/null 2>&1 && "$KIND" get clusters 2>/dev/null | grep -qx "$KIND_CLUSTER"; then
            "$KIND" load docker-image "$image" --name "$KIND_CLUSTER"
        elif command -v "$K3D" >/dev/null 2>&1 && "$K3D" cluster list "$K3D_CLUSTER" >/dev/null 2>&1; then
            "$K3D" image import "$image" -c "$K3D_CLUSTER"
        else
            echo "WARNING: no kind '$KIND_CLUSTER' or k3d '$K3D_CLUSTER' cluster; $image built but not loaded." >&2
        fi
    done
fi
echo "DONE: local images built; nothing pushed."
