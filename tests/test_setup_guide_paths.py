"""factory-73: docs/SETUP.md must only cite repo paths, scripts and modules that exist.

Read-only. Scans the guide's inline code spans, fenced code blocks and relative markdown links:

* repo-relative paths (ops/, docs/, config/, factory/, tests/, scripts/, controller/, ...) must exist;
* ``python -m factory.<mod>`` modules must exist;
* bare script names (``*.sh`` / ``*.py``) and ``~/.hermes/{bin,scripts,lib}/<name>`` install targets must
  exist in the repo, unless explicitly listed as host-only (and the guide says so);
* relative markdown links must resolve.

It also checks the guide carries no personal filesystem paths or non-loopback IPs, and that the README links
to it. It never reads anything outside the repo and never looks at secret files.
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GUIDE = ROOT / "docs" / "SETUP.md"
README = ROOT / "README.md"

REPO_DIRS = ("ops/", "docs/", "config/", "factory/", "tests/", "scripts/", "controller/", "bench/",
             "deploy/", "state/")
REPO_FILES = ("README.md", "requirements.txt")
REPO_PREFIXES = ("$REPO/", "~/code/local-llm-software-factory/", "$HOME/code/local-llm-software-factory/")
# Runtime paths under state/ are created by the factory, not committed (e.g. state/KILL must NOT exist).
RUNTIME_DIRS = ("state/",)
# Per-checkout files the guide tells you to create; deliberately untracked, so each must be git-ignored.
UNTRACKED_LOCAL = {"config/frontier-cli.local.yaml"}
# Files the guide documents as host-only (not in the repo); the guide must flag each as host-only.
HOST_ONLY = {
    "offline_vm_headless.py",
    "serve.py",
}
SCRIPT_SEARCH_DIRS = ("ops", "scripts", "factory", "tests")

_STRIP = "\"'`,;:()[]"


def _code_tokens(text: str) -> list[str]:
    spans = re.findall(r"```[^\n]*\n(.*?)```", text, re.S)
    rest = re.sub(r"```[^\n]*\n.*?```", "", text, flags=re.S)
    spans += re.findall(r"`([^`\n]+)`", rest)
    toks: list[str] = []
    for s in spans:
        toks += s.split()
    return toks


def _norm(tok: str) -> str:
    tok = tok.strip(_STRIP)
    for p in REPO_PREFIXES:
        if tok.startswith(p):
            return tok[len(p):]
    return tok


def _is_placeholder(tok: str) -> bool:
    return any(c in tok for c in "<>*…$|{}")


def _script_exists(name: str) -> bool:
    return any(next((ROOT / d).rglob(name), None) is not None for d in SCRIPT_SEARCH_DIRS)


def missing_refs(text: str) -> list[str]:
    """Every repo path / module / script the text cites that does not exist in the repo."""
    missing: list[str] = []
    toks = _code_tokens(text)
    for i, raw in enumerate(toks):
        tok = _norm(raw)
        if not tok or _is_placeholder(tok):
            continue
        if raw == "-m" or (i > 0 and toks[i - 1] == "-m"):
            if tok.startswith("factory."):
                mod = ROOT / tok.replace(".", "/")
                if not (mod.with_suffix(".py").is_file() or (mod / "__init__.py").is_file()):
                    missing.append(f"module {tok}")
            continue
        if tok in UNTRACKED_LOCAL:
            continue
        if tok.startswith(REPO_DIRS) or tok in REPO_FILES:
            path = tok.rstrip("/")
            if tok.startswith(RUNTIME_DIRS):
                path = tok.split("/", 1)[0]
            if not (ROOT / path).exists():
                missing.append(tok)
            continue
        if re.search(r"\.hermes/(bin|scripts|lib)/[^/]+$", tok) or ("/" not in tok and
                                                                   re.fullmatch(r"[\w.-]+\.(sh|py)", tok)):
            name = tok.rsplit("/", 1)[-1]
            if name not in HOST_ONLY and not _script_exists(name):
                missing.append(tok)
    for link in re.findall(r"\]\(([^)\s]+)\)", text):
        if link.startswith(("http://", "https://", "#", "mailto:")):
            continue
        target = (GUIDE.parent / link.split("#", 1)[0]).resolve()
        if not target.exists():
            missing.append(f"link {link}")
    return sorted(set(missing))


def test_guide_exists():
    assert GUIDE.is_file(), "docs/SETUP.md is missing"


def test_every_cited_repo_path_exists():
    assert missing_refs(GUIDE.read_text(encoding="utf-8")) == []


def test_checker_flags_a_missing_path():
    text = ("Run `ops/hermes/no-such-script.sh`, read `docs/nope.md`, run "
            "`python -m factory.no_such_module`, install `~/.hermes/bin/ghost.sh`, see [x](nowhere.md).")
    assert missing_refs(text) == sorted([
        "ops/hermes/no-such-script.sh", "docs/nope.md", "module factory.no_such_module",
        "~/.hermes/bin/ghost.sh", "link nowhere.md",
    ])
    assert missing_refs("Run `ops/install.sh --dry-run` and `python -m factory.inbox`.") == []


def test_host_only_files_are_labelled_host_only():
    text = GUIDE.read_text(encoding="utf-8")
    for name in HOST_ONLY:
        if name in text:
            assert "host-only" in text, name


def test_guide_has_no_personal_paths_or_ips():
    text = GUIDE.read_text(encoding="utf-8")
    users = [m for m in re.findall(r"/Users/[\w.-]+", text) if m not in ("/Users/factory", "/Users/Shared")]
    assert users == [], f"personal home paths in guide: {users}"
    ips = [ip for ip in re.findall(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", text) if ip != "127.0.0.1"]
    assert ips == [], f"non-loopback IPs in guide: {ips}"
    # Third-party upstream projects the guide installs from (marked **upstream**) are not the user's repo.
    upstream = {"NousResearch"}
    owners = [o for o in re.findall(r"github\.com[/:]([\w.-]+)/", text) if o not in upstream]
    assert owners == [], f"concrete GitHub owners in guide (use <GITHUB_USER>): {owners}"


def test_untracked_local_files_are_gitignored():
    ignored = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    for path in UNTRACKED_LOCAL:
        assert path in ignored, f"{path} is cited as a local file but not in .gitignore"


def test_readme_links_setup_guide():
    assert "docs/SETUP.md" in README.read_text(encoding="utf-8")
