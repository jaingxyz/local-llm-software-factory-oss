"""Local image names for the cell worker Job (factory-46c-s8).

Single Python source for the image refs that deploy/cell/kustomization.yaml
(`images:`), deploy/cell/values-local.yaml and scripts/cell-images-build.sh
also pin; tests/test_cell_images.py keeps them in sync.  Local only: these
images are built on the Mac and loaded into kind/k3d, never pushed.
"""
from __future__ import annotations

from typing import Dict, NamedTuple


class LocalImage(NamedTuple):
    key: str
    repository: str
    tag: str
    dockerfile: str  # repo-relative; build context is the repo root

    @property
    def ref(self) -> str:
        return f"{self.repository}:{self.tag}"


WORKER = LocalImage(
    "worker", "factory-cell-worker", "local", "deploy/cell/images/worker/Dockerfile",
)
STUB_MODEL = LocalImage(
    "stubModel", "factory-stub-model", "local", "deploy/cell/images/stub-model/Dockerfile",
)
IMAGES: Dict[str, LocalImage] = {i.key: i for i in (WORKER, STUB_MODEL)}
