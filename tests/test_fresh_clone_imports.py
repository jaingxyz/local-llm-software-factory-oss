"""factory-118: the SETUP §2 suite must pass on a fresh clone + fresh venv.

Root cause found for the fresh-VM failures:
- The reference host's Python (Hermes-bundled CPython) builds ``select`` in
  (``sys.builtin_module_names``), so the built-in importer wins before any path
  lookup. A stock CPython ships ``select`` in lib-dynload, so running
  ``python factory/engine/strands_session.py`` (no ``-P``) put factory/engine/
  at ``sys.path[0]`` and ``factory/engine/select.py`` shadowed it via
  ``import subprocess`` -> "No module named 'factory'" (or a partially
  initialised ``subprocess`` when the repo was on PYTHONPATH).
- ``ruamel.yaml`` (imported by factory/engine/hermes_context_cap.py and
  factory/memory/dreaming/hermes_config.py) was never pinned.

These tests reproduce the fresh-clone conditions on any interpreter.
"""
from __future__ import annotations

import ast
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parent.parent

# Import name -> distribution name (lower-case, as pinned). Add a row here AND a
# pin in requirements.txt / requirements-dev.txt when a new third-party import lands.
IMPORT_TO_DIST = {
    "yaml": "pyyaml",
    "ruamel": "ruamel.yaml",
    "pytest": "pytest",
    "strands": "strands-agents",
    "strands_tools": "strands-agents-tools",
    "openai": "openai",
    "mlx_lm": "mlx-lm",
}

# Stdlib names that a factory/ module may share, with the reason it is safe.
STDLIB_NAME_ALLOWED = {
    # Nothing imports the stdlib easter egg, and strands_session.py (the only
    # script in factory/engine/) drops its own directory from sys.path[0].
    "factory/engine/antigravity.py",
}


def _pins(path: Path, seen: set[Path] | None = None) -> dict[str, str]:
    """Return {dist: version} from a requirements file, following ``-r``."""
    seen = seen or set()
    if path in seen:
        return {}
    seen.add(path)
    out: dict[str, str] = {}
    for raw in path.read_text().splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        if line.startswith("-r"):
            out.update(_pins(path.parent / line[2:].strip(), seen))
            continue
        m = re.match(r"^([A-Za-z0-9._-]+)(\[[^\]]*\])?==(\S+)$", line)
        assert m, f"{path.name}: unpinned or unparsable requirement: {raw!r}"
        out[m.group(1).lower()] = m.group(3)
    return out


def _local_names() -> set[str]:
    """Top-level names resolvable inside the repo (packages, modules, test helpers)."""
    names: set[str] = set()
    for p in _REPO.rglob("*.py"):
        rel = p.relative_to(_REPO)
        if any(part.startswith(".") for part in rel.parts):
            continue
        names.add(p.stem)
        names.update(rel.parts[:-1])
    return names


def _third_party_imports() -> dict[str, set[str]]:
    local = _local_names()
    found: dict[str, set[str]] = {}
    for root in ("tests", "factory"):
        for p in (_REPO / root).rglob("*.py"):
            try:
                tree = ast.parse(p.read_text())
            except SyntaxError:
                continue
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    mods = [a.name for a in node.names]
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    mods = [node.module]
                else:
                    continue
                for mod in mods:
                    top = mod.split(".", 1)[0]
                    if top in sys.stdlib_module_names or top in local:
                        continue
                    found.setdefault(top, set()).add(str(p.relative_to(_REPO)))
    return found


# ---------------------------------------------------------------------------
# Requirements cover every third-party import
# ---------------------------------------------------------------------------

def test_requirements_dev_pins_everything():
    pins = _pins(_REPO / "requirements-dev.txt")
    assert {"pytest", "pyyaml", "ruamel.yaml", "strands-agents"} <= set(pins)


def test_requirements_cover_every_third_party_import():
    """Static scan of tests/ and factory/ against requirements(-dev).txt pins."""
    pins = _pins(_REPO / "requirements-dev.txt")
    problems = []
    for top, files in sorted(_third_party_imports().items()):
        dist = IMPORT_TO_DIST.get(top)
        if dist is None:
            problems.append(f"{top}: unknown third-party import (add to IMPORT_TO_DIST and pin it): "
                            f"{sorted(files)[:3]}")
        elif dist not in pins:
            problems.append(f"{top}: {dist} is not pinned in requirements(-dev).txt: {sorted(files)[:3]}")
    assert not problems, "\n".join(problems)


def test_import_scan_sees_ruamel():
    """Guard the scanner itself: the import that broke the fresh VM is detected."""
    assert "ruamel" in _third_party_imports()


def test_setup_pip_line_installs_requirements_dev():
    text = (_REPO / "docs" / "SETUP.md").read_text()
    assert "~/.venvs/factory/bin/pip install -r requirements-dev.txt" in text
    assert "pip install -r requirements.txt pytest" not in text


# ---------------------------------------------------------------------------
# No factory/ module shadows the stdlib
# ---------------------------------------------------------------------------

def test_no_factory_module_shadows_stdlib():
    offenders = []
    for p in (_REPO / "factory").rglob("*.py"):
        rel = str(p.relative_to(_REPO))
        if p.stem in sys.stdlib_module_names and rel not in STDLIB_NAME_ALLOWED:
            offenders.append(rel)
    assert not offenders, f"rename these (they shadow the stdlib when run as scripts): {offenders}"
    assert not (_REPO / "factory" / "engine" / "select.py").exists()


def test_design_docs_use_engine_select_name():
    """docs/design/ must describe the renamed module, not the old select.py."""
    stale = re.compile(r"(?<![\w_])select\.py")
    offenders = []
    for p in (_REPO / "docs" / "design").rglob("*.md"):
        for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
            if stale.search(line):
                offenders.append(f"{p.relative_to(_REPO)}:{n}")
    assert not offenders, f"stale select.py references (now engine_select.py): {offenders}"


# ---------------------------------------------------------------------------
# Fresh-clone fixture: temp copy, no repo on PYTHONPATH, run the dry-run
# ---------------------------------------------------------------------------

_DECOY = 'raise ImportError("factory-118 decoy: factory/engine shadowed the stdlib {name}")\n'


@pytest.fixture
def fresh_clone(tmp_path):
    """Copy factory/ + config/ into tmp, plant stdlib decoys next to the script.

    ``selectors``/``subprocess``/``argparse`` are pure-Python on every CPython
    build, so a decoy beside strands_session.py is picked up exactly the way
    ``select.py`` was on the fresh VM, whatever this host's ``select`` is.
    """
    clone = tmp_path / "clone"
    ignore = shutil.ignore_patterns("__pycache__", "*.pyc")
    shutil.copytree(_REPO / "factory", clone / "factory", ignore=ignore)
    shutil.copytree(_REPO / "config", clone / "config", ignore=ignore)
    engine = clone / "factory" / "engine"
    for name in ("selectors", "subprocess", "argparse", "select"):
        (engine / f"{name}.py").write_text(_DECOY.format(name=name))
    # Neutral sitecustomize: keep a host venv's sitecustomize (overlay hooks)
    # from preloading stdlib modules and hiding the problem.
    site_dir = tmp_path / "neutral-site"
    site_dir.mkdir()
    (site_dir / "sitecustomize.py").write_text("")
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("PYTHON") and k not in ("MODEL_ENDPOINT", "STRANDS_BASE_URL")}
    env["PYTHONPATH"] = str(site_dir)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    wd = tmp_path / "wd"
    wd.mkdir()
    prompt = tmp_path / "prompt.txt"
    prompt.write_text("test prompt")
    return clone, env, wd, prompt


def _dry_run(clone: Path, env: dict, wd: Path, prompt: Path, *py_flags: str):
    script = clone / "factory" / "engine" / "strands_session.py"
    return subprocess.run(
        [sys.executable, *py_flags, str(script), str(wd), str(prompt), "--dry-run"],
        cwd=str(wd), env=env, capture_output=True, text=True, timeout=60,
    )


def test_fresh_clone_cannot_reach_the_real_repo(fresh_clone):
    clone, env, wd, _ = fresh_clone
    r = subprocess.run([sys.executable, "-c", "import factory"], cwd=str(wd), env=env,
                       capture_output=True, text=True, timeout=30)
    assert r.returncode != 0 and "No module named 'factory'" in r.stderr, (
        "factory is importable without the clone on sys.path; the fixture is not a fresh clone")


@pytest.mark.parametrize("py_flags", [(), ("-P",)], ids=["no-P", "dash-P"])
def test_fresh_clone_dry_run(fresh_clone, py_flags):
    clone, env, wd, prompt = fresh_clone
    r = _dry_run(clone, env, wd, prompt, *py_flags)
    assert r.returncode == 0, f"stderr:\n{r.stderr}"
    assert "factory-118 decoy" not in r.stderr
    assert "read_file" in r.stdout and "model:" in r.stdout
