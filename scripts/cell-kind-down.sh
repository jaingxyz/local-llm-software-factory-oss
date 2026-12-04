#!/usr/bin/env bash
# cell-kind-down.sh — Undeploy factory-cell-controller from a local kind/k3d cluster.
#
# Default: --dry-run (no cluster touched).
# To actually undeploy, set CLOUD_CELL_LOCAL=1 and pass --apply.
#
# Usage:
#   ./scripts/cell-kind-down.sh [--dry-run]
#   CLOUD_CELL_LOCAL=1 ./scripts/cell-kind-down.sh --apply
#
# Environment variables:
#   CLOUD_CELL_LOCAL  — Must be "1" to actually apply resources.
#   CELL_KIND_CLUSTER — Name of the kind cluster (default: factory-cell).
#   CELL_K3D_CLUSTER  — Name of the k3d cluster (default: factory-cell).
#   CELL_NAMESPACE    — Kubernetes namespace (default: factory).
#   CELL_KUBECTL      — Path to kubectl binary (default: kubectl).

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DEPLOY_DIR="${REPO_ROOT}/deploy/cell"

# --- Defaults ---
CLUSTER_NAME="${CELL_KIND_CLUSTER:-factory-cell}"
K3D_CLUSTER_NAME="${CELL_K3D_CLUSTER:-factory-cell}"
NAMESPACE="${CELL_NAMESPACE:-factory}"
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
    echo "Set CLOUD_CELL_LOCAL=1 to actually undeploy, or use --dry-run (default)." >&2
    exit 1
fi

# --- Generate manifests for deletion ---
# We use kubectl's dry-run to generate delete commands.
MANIFESTS=""

if command -v "$KUBECTL" >/dev/null 2>&1; then
    # Generate delete commands for the Deployment and Job.
    MANIFESTS=$(
        echo "---"
        echo "apiVersion: apps/v1"
        echo "kind: Deployment"
        echo "metadata:"
        echo "  name: factory-cell-controller"
        echo "  namespace: $NAMESPACE"
        echo "---"
        echo "apiVersion: batch/v1"
        echo "kind: Job"
        echo "metadata:"
        echo "  name: factory-cell-job"
        echo "  namespace: $NAMESPACE"
    )
fi

if [ -z "$MANIFESTS" ]; then
    # Fallback: just echo what would happen.
    MANIFESTS="
---
# Would delete Deployment/factory-cell-controller in namespace $NAMESPACE
---
# Would delete Job/factory-cell-job in namespace $NAMESPACE
"
fi

# --- Apply or dry-run ---
if [ "$DRY_RUN" = "true" ]; then
    echo "=== DRY-RUN: Would delete the following resources ===" >&2
    echo "$MANIFESTS" >&2
    echo "=== End of dry-run output ===" >&2
    exit 0
fi

# --- Actually delete ---
echo "Deleting resources from cluster '$CLUSTER_NAME' namespace '$NAMESPACE'..." >&2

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

# Delete the Deployment
"$KUBECTL" delete deployment/factory-cell-controller -n "$NAMESPACE" --context "$CONTEXT" --ignore-not-found

# Delete the Job
"$KUBECTL" delete job/factory-cell-job -n "$NAMESPACE" --context "$CONTEXT" --ignore-not-found

# Optionally delete the namespace (only if it was created by us)
echo "Cell undeployed from cluster '$CLUSTER_NAME' namespace '$NAMESPACE' (context=$CONTEXT)." >&2
