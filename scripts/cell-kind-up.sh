#!/usr/bin/env bash
# cell-kind-up.sh — Deploy factory-cell-controller to a local kind/k3d cluster.
#
# Default: --dry-run (no cluster touched).
# To actually deploy, set CLOUD_CELL_LOCAL=1 and pass --apply.
#
# Usage:
#   ./scripts/cell-kind-up.sh [--dry-run]
#   CLOUD_CELL_LOCAL=1 ./scripts/cell-kind-up.sh --apply
#
# Environment variables:
#   CLOUD_CELL_LOCAL  — Must be "1" to actually apply resources.
#   CELL_KIND_CLUSTER — Name of the kind cluster (default: factory-cell).
#   CELL_K3D_CLUSTER  — Name of the k3d cluster (default: factory-cell).
#   CELL_NAMESPACE    — Kubernetes namespace (default: factory).
#   CELL_KUSTOMIZE    — Path to kustomize binary (default: kustomize).
#   CELL_HELM         — Path to helm binary (default: helm).
#   CELL_KUBECTL      — Path to kubectl binary (default: kubectl).

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DEPLOY_DIR="${REPO_ROOT}/deploy/cell"

# --- Defaults ---
CLUSTER_NAME="${CELL_KIND_CLUSTER:-factory-cell}"
K3D_CLUSTER_NAME="${CELL_K3D_CLUSTER:-factory-cell}"
NAMESPACE="${CELL_NAMESPACE:-factory}"
KUSTOMIZE="${CELL_KUSTOMIZE:-kustomize}"
HELM="${CELL_HELM:-helm}"
KUBECTL="${CELL_KUBECTL:-kubectl}"
DRY_RUN=true  # default: dry-run

# --- Parse args ---
for arg in "$@"; do
    case "$arg" in
        --dry-run)  DRY_RUN=true ;;
        --apply)    DRY_RUN=false ;;
        *)          echo "Unknown arg: $arg" >&2; exit 1 ;;
    esac
done

# --- Guard: refuse unless CLOUD_CELL_LOCAL=1 when not dry-run ---
if [ "$DRY_RUN" = "false" ] && [ "${CLOUD_CELL_LOCAL:-}" != "1" ]; then
    echo "ERROR: CLOUD_CELL_LOCAL=1 is required to apply resources." >&2
    echo "Set CLOUD_CELL_LOCAL=1 to actually deploy, or use --dry-run (default)." >&2
    exit 1
fi

# --- Check for kustomize or helm ---
KUSTOMIZE_AVAILABLE=false
HELM_AVAILABLE=false

if command -v "$KUSTOMIZE" >/dev/null 2>&1; then
    KUSTOMIZE_AVAILABLE=true
fi

if command -v "$HELM" >/dev/null 2>&1; then
    HELM_AVAILABLE=true
fi

if [ "$KUSTOMIZE_AVAILABLE" = "false" ] && [ "$HELM_AVAILABLE" = "false" ]; then
    echo "WARNING: Neither kustomize nor helm found. Rendering YAML only." >&2
fi

# --- Render manifests ---
MANIFESTS=""
RENDER_REASON=""

# Only stdout is captured; on failure the output is discarded so tool error
# text can never be mistaken for (or applied as) rendered manifests.
if [ "$KUSTOMIZE_AVAILABLE" = "true" ]; then
    if MANIFESTS=$("$KUSTOMIZE" build "$DEPLOY_DIR"); then
        RENDER_REASON="kustomize"
    else
        echo "WARNING: '$KUSTOMIZE build' failed; ignoring its output." >&2
        MANIFESTS=""
    fi
fi

# Also try kubectl kustomize (built-in since kubectl 1.14).
if [ -z "$MANIFESTS" ] && command -v "$KUBECTL" >/dev/null 2>&1; then
    if MANIFESTS=$("$KUBECTL" kustomize "$DEPLOY_DIR"); then
        RENDER_REASON="kubectl kustomize"
    else
        echo "WARNING: '$KUBECTL kustomize' failed; ignoring its output." >&2
        MANIFESTS=""
    fi
fi

if [ "$HELM_AVAILABLE" = "true" ]; then
    # Helm chart placeholder — no Chart.yaml yet, skip.
    :
fi

# If no manifests rendered (no kustomize/helm), fall back to raw YAML.
if [ -z "$MANIFESTS" ]; then
    MANIFESTS=$(cat "$DEPLOY_DIR/deployment.yaml" "$DEPLOY_DIR/job-template.yaml" 2>/dev/null || true)
    if [ -z "$RENDER_REASON" ]; then
        RENDER_REASON="raw YAML (no kustomize/helm available)"
    fi
fi

if [ -z "$MANIFESTS" ]; then
    echo "ERROR: Could not render any manifests from $DEPLOY_DIR" >&2
    exit 1
fi

# --- Apply or dry-run ---
if [ "$DRY_RUN" = "true" ]; then
    echo "=== DRY-RUN: Would render the following manifests ===" >&2
    echo "$MANIFESTS" >&2
    echo "=== End of dry-run output (rendered via: ${RENDER_REASON:-raw}) ===" >&2
    exit 0
fi

# --- Actually apply ---
echo "Applying manifests to cluster '$CLUSTER_NAME' namespace '$NAMESPACE'..." >&2

# Pin to a local kind/k3d cluster context: prefer kind-${CELL_KIND_CLUSTER},
# then k3d-${CELL_K3D_CLUSTER}.  Any other context (EKS/GKE/AKS) is never used.
CONTEXTS=$("$KUBECTL" config get-contexts -o name 2>/dev/null || true)
CONTEXT=""
for candidate in "kind-${CLUSTER_NAME}" "k3d-${K3D_CLUSTER_NAME}"; do
    if printf '%s\n' "$CONTEXTS" | grep -qxF "$candidate"; then
        CONTEXT="$candidate"
        break
    fi
done

if [ -z "$CONTEXT" ]; then
    echo "ERROR: Neither context 'kind-${CLUSTER_NAME}' nor 'k3d-${K3D_CLUSTER_NAME}' found. Is a local kind/k3d cluster running?" >&2
    echo "Available contexts:" >&2
    printf '%s\n' "$CONTEXTS" >&2
    exit 1
fi

# Ensure namespace exists
"$KUBECTL" create namespace "$NAMESPACE" --dry-run=client -o yaml | \
    "$KUBECTL" apply --context "$CONTEXT" -f -

# Apply the manifests
echo "$MANIFESTS" | "$KUBECTL" apply --context "$CONTEXT" -n "$NAMESPACE" -f -

echo "Cell deployed successfully (cluster=$CLUSTER_NAME, namespace=$NAMESPACE, context=$CONTEXT)." >&2
