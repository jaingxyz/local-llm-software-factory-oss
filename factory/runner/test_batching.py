"""factory-81 batched testing: map a card branch's diff to the pytest files it affects.

Used by the per-round test step of ops/hermes/factory-job.sh (docs/batched-testing.md).
Pure static analysis of the worktree (git + ast + text search); it never imports or
runs worktree code, so the job runs it from $R's code like the other helpers.

    python -m factory.runner.test_batching select --worktree WT --base SHA --list-out FILE

stdout is one line: ``affected <n_files> <n_tests>/<total_tests> <reason>`` or
``full <reason>``.  For ``affected`` the repo-relative test files (one per line,
every one ``tests/...test_*.py`` and existing) are written to FILE; for ``full``
FILE is removed.  Any internal error prints ``full`` (fail safe, rc 0).

Full-suite fallback triggers (any one):
  * the diff touches a conftest.py, a non-test file under tests/ (fixtures, helpers,
    __init__.py), a packaging/pytest config file, or the runner (factory/runner/,
    ops/lib/, and the ops/hermes job/merge/round scripts);
  * the mapping is unsure: a changed Python module no test depends on, a changed
    non-Python file no test refers to, no changed files at all, or git failed;
  * the affected test functions exceed MAX_FRACTION (40 %) of the suite.

factory-108 file classes (checked before the mapping):
  * junk (``junk_reason``): stray files such as ``-cf`` (a name starting with ``-``), debug scratch
    (``.f107dbg``, ``.repro_*.py``, ``tests/test_zz_repro_*.py``), editor/backup files (``*.bak*``, ``*~``,
    ``*.orig``, ``*.rej``, ``*.swp``) or a binary/archive at the repo root.  Junk is never "unsure": the
    selection adds JUNK_GUARD_TEST (which fails, naming each file) and the reason starts with ``junk:``,
    so the round goes red in seconds instead of running the full suite.
  * docs (``is_doc``): ``docs/**`` and ``*.md``/``*.rst``/images outside the code dirs.  They select
    DOCS_TESTS plus tests naming the file's basename (not its directory), never force full, and a
    docs-only diff is exempt from the 40 % cap.

The merge gate (factory-merge-pr.sh) always runs the full suite on the merged result.
"""
from __future__ import annotations

import argparse
import ast
import os
import re
import subprocess
import sys
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set

MAX_FRACTION = 0.40

# Exact repo-relative paths whose change forces the full suite.
FULL_SUITE_FILES = frozenset({
    "pyproject.toml", "setup.cfg", "setup.py", "pytest.ini", "tox.ini",
    "ops/hermes/factory-job.sh", "ops/hermes/factory-run-round.sh",
    "ops/hermes/factory-merge-pr.sh", "ops/hermes/factory-detach.sh",
    "ops/hermes/factory-review-merge-gate.sh",
})
# Repo-relative prefixes whose change forces the full suite (the runner + toolchain).
FULL_SUITE_PREFIXES = ("factory/runner/", "ops/lib/")
# Docs/markdown are checked by the drift tests (plus any test naming the file).
DOCS_TESTS = ("tests/test_docs_drift.py", "tests/test_docs_flags_table_drift.py")
# factory-108: fails (naming each file) while a junk file is tracked or untracked-unignored.
JUNK_GUARD_TEST = "tests/test_no_junk_files.py"

# Where *.md/*.rst may be read by code or tests; there they are mapped like any other file.
CODE_DIRS = ("factory/", "ops/", "tests/", "controller/", "config/", "scripts/", "deploy/", "bench/")
DOC_SUFFIXES = frozenset({".md", ".rst", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp"})

# factory-78 backup names (same text as tests/test_no_backup_files_tracked.py BACKUP_PATTERNS).
_BACKUP_RE = re.compile(r"(\.bak([^a-zA-Z0-9][^/]*)?$|\.orig$|\.moved-[^/]*$)")
_EDITOR_RE = re.compile(r"(~$|\.rej$|\.sw[po]$|^#.*#$|^\.DS_Store$)")
_DEBUG_RE = re.compile(r"^(\.f[^/]*dbg|\.repro_[^/]*\.py|test_zz_repro_[^/]*\.py)$")
_ARCHIVE_SUFFIXES = (".tar", ".tgz", ".tar.gz", ".gz", ".zip", ".bz2", ".xz", ".7z", ".dmg", ".pkg",
                     ".whl", ".o", ".so", ".dylib", ".pyc")

_DOTTED = re.compile(r"\b[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+\b")
_GLOBS = re.compile(r"\.r?glob\(|os\.walk\(|os\.listdir\(|\.iterdir\(|git\b.{0,20}ls-files")
_SKIP_DIRS = {".git", "__pycache__", "node_modules", ".venv", "venv", "state"}


@dataclass
class Selection:
    mode: str                      # "affected" | "full"
    reason: str
    tests: List[str] = field(default_factory=list)
    n_tests: int = 0               # test functions in the selected files
    total_tests: int = 0           # test functions in the whole suite

    def line(self) -> str:
        if self.mode == "affected":
            return f"affected {len(self.tests)} {self.n_tests}/{self.total_tests} {self.reason}"
        return f"full {self.reason}"


def _full(reason: str, total: int = 0) -> Selection:
    return Selection("full", reason, total_tests=total)


# ── git ──────────────────────────────────────────────────────────────

def changed_files(worktree: str, base: str) -> List[str]:
    """Repo-relative paths changed vs *base*: committed + uncommitted + untracked.

    Renames are split into delete + add (--no-renames) so both sides are mapped.
    Raises CalledProcessError / OSError on git failure.
    """
    def git(*args: str) -> List[str]:
        out = subprocess.run(["git", "-C", worktree, *args], check=True,
                             capture_output=True, text=True).stdout
        return [l for l in out.splitlines() if l.strip()]
    files = set(git("diff", "--name-only", "--no-renames", base))
    files.update(git("ls-files", "--others", "--exclude-standard"))
    return sorted(files)


# ── repo index ───────────────────────────────────────────────────────

def is_test_file(rel: str) -> bool:
    p = Path(rel)
    return rel.startswith("tests/") and p.suffix == ".py" and p.name.startswith("test_")


def full_suite_trigger(rel: str) -> Optional[str]:
    """Reason string if changing *rel* forces the full suite, else None."""
    name = Path(rel).name
    if name == "conftest.py":
        return f"conftest changed: {rel}"
    if rel.startswith("tests/") and not is_test_file(rel):
        return f"test fixture/helper changed: {rel}"
    if rel in FULL_SUITE_FILES or re.fullmatch(r"requirements[\w.-]*\.txt", rel):
        return f"runner/config changed: {rel}"
    if rel.startswith(FULL_SUITE_PREFIXES):
        return f"runner changed: {rel}"
    return None


def is_doc(rel: str) -> bool:
    """Docs no test can import: ``docs/**`` and markdown/images outside the code dirs."""
    if rel.startswith("docs/"):
        return True
    return not rel.startswith(CODE_DIRS) and Path(rel).suffix.lower() in DOC_SUFFIXES


def _is_binary(path: Path) -> bool:
    try:
        with path.open("rb") as f:
            return b"\0" in f.read(8192)
    except OSError:
        return False


def junk_reason(rel: str, root: Optional[str] = None) -> Optional[str]:
    """Why *rel* is a stray junk file that must never be committed, else None.

    With *root*, a root-level file holding NUL bytes counts as a stray binary too.
    """
    p = Path(rel)
    name = p.name
    if name in (".commit-msg.tmp", "COMMIT_MSG.tmp", ".merge-msg.txt"):
        return "commit-message scratch file"
    if any(part.startswith("-") for part in p.parts):
        return "name starts with '-' (a mistyped command option)"
    if _DEBUG_RE.match(name):
        return "debug/repro scratch file"
    if _BACKUP_RE.search(rel) or _EDITOR_RE.search(name):
        return "editor/backup file"
    if len(p.parts) == 1:
        if name.lower().endswith(_ARCHIVE_SUFFIXES):
            return "archive/binary at the repo root"
        if root is not None and _is_binary(Path(root) / rel):
            return "binary file at the repo root"
    return None


def module_name(rel: str) -> Optional[str]:
    """Dotted module for a repo-relative .py path inside a package dir, else None.

    ``factory/runner/scope.py`` -> ``factory.runner.scope``; ``factory/x/__init__.py``
    -> ``factory.x``.  Top-level files and paths with non-identifier parts (e.g.
    ``ops/hermes/factory-requests.py``) are not importable modules.
    """
    p = Path(rel)
    if p.suffix != ".py" or len(p.parts) < 2:
        return None
    parts = list(p.parts[:-1]) + ([] if p.stem == "__init__" else [p.stem])
    if not all(s.isidentifier() for s in parts):
        return None
    return ".".join(parts)


def _walk_py(root: Path) -> Iterable[str]:
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS and not d.startswith(".")]
        for f in filenames:
            if f.endswith(".py"):
                yield os.path.relpath(os.path.join(dirpath, f), root)


def _resolve(name: str, modules: Set[str]) -> Optional[str]:
    """Longest known-module prefix of dotted *name* (``factory.x.func`` -> ``factory.x``)."""
    parts = name.split(".")
    for i in range(len(parts), 0, -1):
        cand = ".".join(parts[:i])
        if cand in modules:
            return cand
    return None


def module_refs(text: str, rel: str, modules: Set[str]) -> Set[str]:
    """Known modules a file imports or names (``-m factory.x``, monkeypatch strings).

    ``from factory.x import y`` adds factory.x and, when y is a submodule,
    factory.x.y; relative imports are resolved against the file's package.
    Importing a.b.c also runs a/__init__ and a/b/__init__, so parents are added.
    """
    found: Set[str] = set()
    pkg = (module_name(rel) or "").split(".")
    if not rel.endswith("__init__.py"):
        pkg = pkg[:-1]
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        tree = None
    if tree is not None:
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    found.add(a.name)
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    keep = len(pkg) - (node.level - 1)
                    if keep <= 0:
                        continue
                    base = ".".join(pkg[:keep] + ([node.module] if node.module else []))
                else:
                    base = node.module or ""
                if not base:
                    continue
                found.add(base)
                for a in node.names:
                    found.add(f"{base}.{a.name}")
    found.update(_DOTTED.findall(text))
    out: Set[str] = set()
    for name in found:
        m = _resolve(name, modules)
        while m:
            out.add(m)
            m = m.rpartition(".")[0] if "." in m else ""
            if m and m not in modules:
                break
    return out


def count_tests(text: str) -> int:
    """Test functions in a test file (``def test_*`` at module or class level)."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return 1
    return sum(1 for n in ast.walk(tree)
               if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name.startswith("test"))


@dataclass
class RepoIndex:
    texts: Dict[str, str]                 # rel path -> source (every .py file)
    modules: Dict[str, str]               # dotted module -> rel path
    tests: Dict[str, int]                 # test file -> test function count
    dependents: Dict[str, Set[str]]       # module -> files (rel) that reference it
    root: str = "."

    @classmethod
    def build(cls, root: str) -> "RepoIndex":
        rootp = Path(root)
        texts: Dict[str, str] = {}
        for rel in _walk_py(rootp):
            try:
                texts[rel] = (rootp / rel).read_text(errors="replace")
            except OSError:
                continue
        modules = {m: rel for rel in texts if (m := module_name(rel))}
        known = set(modules)
        dependents: Dict[str, Set[str]] = {}
        for rel, text in texts.items():
            self_mod = module_name(rel)
            for m in module_refs(text, rel, known):
                if m != self_mod:
                    dependents.setdefault(m, set()).add(rel)
        tests = {rel: count_tests(t) for rel, t in texts.items() if is_test_file(rel)}
        return cls(texts, modules, tests, dependents, root)

    def tests_depending_on(self, module: str) -> Set[str]:
        """Test files reaching *module* through the (transitive) import graph. O(V+E)."""
        seen_mods = {module}
        hits: Set[str] = set()
        queue = deque([module])
        while queue:
            for rel in self.dependents.get(queue.popleft(), ()):
                if rel in self.tests:
                    hits.add(rel)
                dep = module_name(rel)
                if dep and dep not in seen_mods:
                    seen_mods.add(dep)
                    queue.append(dep)
        return hits

    def tests_referring_to(self, rel: str, dirs: bool = True) -> Set[str]:
        """Test files naming a changed file: its basename, its directory as a path
        (``ops/hermes/``), or its directory as quoted path parts in a test that
        globs/walks directories (``(REPO / "ops" / "hermes").glob("*.sh")``).
        ``dirs=False`` (docs) matches the basename only."""
        p = Path(rel)
        needles = [p.name] if p.name != "__init__.py" else []
        parent = p.parent.as_posix() if dirs else "."
        dir_parts = [f'"{s}"' for s in p.parent.parts] if parent != "." else []
        hits = set()
        for t in self.tests:
            text = self.texts[t]
            if any(n in text for n in needles):
                hits.add(t)
            elif parent != "." and (parent + "/" in text or (dir_parts and all(d in text for d in dir_parts)
                                                             and _GLOBS.search(text))):
                hits.add(t)
        return hits


# ── selection ────────────────────────────────────────────────────────

def select(files: List[str], index: RepoIndex, max_fraction: float = MAX_FRACTION) -> Selection:
    total = sum(index.tests.values())
    if not files:
        return _full("unsure: no changed files", total)

    def exists(rel: str) -> bool:
        return rel in index.texts or os.path.exists(os.path.join(index.root, rel))

    # factory-108: junk still on disk is a finding, not an unmappable file (deleting junk is fine).
    junk = [(rel, why) for rel in files if exists(rel) and (why := junk_reason(rel, index.root))]
    junk_names = {rel for rel, _ in junk}
    files = [rel for rel in files if rel not in junk_names]
    note = ""
    if junk:
        note = ("junk: " + ", ".join(f"{rel} ({why})" for rel, why in junk)
                + " - remove them (git rm) and keep them out of the repo")
        if JUNK_GUARD_TEST not in index.tests:
            return _full(note + "; no junk guard test", total)
        if not files:
            return Selection("affected", note, [JUNK_GUARD_TEST], index.tests[JUNK_GUARD_TEST], total)
    with_note = (lambda r: f"{note}; {r}") if note else (lambda r: r)

    for rel in files:
        why = full_suite_trigger(rel)
        if why:
            return _full(with_note(why), total)
    chosen: Set[str] = {JUNK_GUARD_TEST} if junk else set()
    docs_only = all(is_doc(rel) for rel in files)
    for rel in files:
        if is_test_file(rel):
            if rel in index.tests:          # deleted test files are not passed to pytest
                chosen.add(rel)
            continue
        if is_doc(rel):                     # docs never run: fixed docs checks + tests naming the file
            chosen |= {t for t in DOCS_TESTS if t in index.tests}
            chosen |= index.tests_referring_to(rel, dirs=False)
            continue
        hits: Set[str] = set()
        mod = module_name(rel)
        if mod:
            hits |= index.tests_depending_on(mod)
        if rel.endswith(".md"):             # markdown in a code dir: drift tests + name refs
            hits |= {t for t in DOCS_TESTS if t in index.tests}
        hits |= index.tests_referring_to(rel)
        if not hits:
            kind = "module" if mod else "file"
            state = "" if exists(rel) else " (deleted)"
            return _full(with_note(f"unsure: no test depends on changed {kind} {rel}{state}"), total)
        chosen |= hits
    if not chosen:
        return _full(with_note("unsure: no tests selected"), total)
    n = sum(index.tests[t] for t in chosen)
    if total and n > max_fraction * total and not docs_only:
        return _full(with_note(f"affected {n}/{total} tests > {int(max_fraction * 100)}% of suite"), total)
    reason = "docs only" if docs_only else "mapped from diff"
    return Selection("affected", with_note(reason), sorted(chosen), n, total)


def select_for_worktree(worktree: str, base: str) -> Selection:
    try:
        files = changed_files(worktree, base)
    except (subprocess.CalledProcessError, OSError) as e:
        return _full(f"unsure: git diff failed ({type(e).__name__})")
    index = RepoIndex.build(worktree)
    sel = select(files, index)
    # Paths go straight onto the pytest command line: only existing tests/ files.
    for t in sel.tests:
        if not (is_test_file(t) and ".." not in Path(t).parts and (Path(worktree) / t).is_file()):
            return _full(f"unsure: bad test path {t!r}", sel.total_tests)
    return sel


# ── pytest summary (telemetry) ───────────────────────────────────────

_SUMMARY = re.compile(r"(\d+) (passed|failed|errors?|skipped|xfailed|xpassed|deselected)")
_SECS = re.compile(r" in ([\d.]+)s")


def parse_summary(log_text: str) -> Dict[str, float]:
    """Counts + seconds from the last pytest summary line of a log ({} if none).

    ``18 failed, 3716 passed, 11 skipped in 337.12s`` -> {"failed": 18, "passed": 3716,
    "skipped": 11, "total": 3745, "seconds": 337.12}.  "error"/"errors" fold into
    "errors"; deselected is reported but not counted in total.
    """
    for line in reversed(log_text.splitlines()):
        pairs = _SUMMARY.findall(line)
        secs = _SECS.search(line)
        if not pairs or not secs:
            continue
        out: Dict[str, float] = {}
        for n, k in pairs:
            k = "errors" if k.startswith("error") else k
            out[k] = out.get(k, 0) + int(n)
        out["total"] = sum(v for k, v in out.items() if k != "deselected")
        out["seconds"] = float(secs.group(1))
        return out
    return {}


# ── CLI ──────────────────────────────────────────────────────────────

def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="factory.runner.test_batching")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("select", help="print the per-round test selection")
    s.add_argument("--worktree", required=True)
    s.add_argument("--base", required=True)
    s.add_argument("--list-out", required=True, help="file to write the affected test paths to")
    a = ap.parse_args(argv)
    try:
        sel = select_for_worktree(a.worktree, a.base)
    except Exception as e:  # never break the job: unknown => full suite
        sel = _full(f"unsure: mapper error ({type(e).__name__})")
    try:
        if sel.mode == "affected":
            Path(a.list_out).write_text("".join(t + "\n" for t in sel.tests))
        else:
            Path(a.list_out).unlink(missing_ok=True)
    except OSError as e:
        sel = _full(f"unsure: cannot write list ({type(e).__name__})")
    print(sel.line())
    return 0


if __name__ == "__main__":
    sys.exit(main())
