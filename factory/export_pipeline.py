"""OSS export pipeline (factory-136).

Starts from private main, applies the cleanup rules from the oss/public-cleanup
branch, and writes a single squashed (orphan) commit suitable for a future public
repo. Dry-run is the default: it produces a local artifact and a leak report and
never pushes, creates a repo, or changes visibility.

Usage:
    python -m factory.export_pipeline [--repo PATH] [--base REF] [--out DIR]
        [--push] [--fresh-install-result {auto,fail,unknown}] [--report PATH]

The fresh-install gate (factory.fresh_install): an export is publication-ready only when a passing
live fresh-install e2e is recorded for this exact exported tree hash in the last 7 days. A recorded
failure makes the export unsuccessful (exit 1). --push is refused unless the existing artifact under
--out passed that gate (and is refused anyway without the maintainer's sign-off).
    python -m factory.export_pipeline leak-check [--repo PATH] [--base REF] [--out DIR]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from factory import fresh_install

REPO_ROOT = Path(__file__).resolve().parents[1]
CI_TEMPLATE = "ops/oss/ci.yml"

# Public-side files placed only in the exported tree, read from the export base
# (not the running checkout) so another ref gets its own templates.
# ci.yml stays listed here so older tests that only plant that one file still work;
# a missing template is skipped.
EXPORT_TEMPLATES = (
    (CI_TEMPLATE, ".github/workflows/ci.yml"),
    ("ops/oss/image-build.yml", ".github/workflows/image-build.yml"),
    ("ops/oss/codeql.yml", ".github/workflows/codeql.yml"),
    ("ops/oss/semgrep.yml", ".github/workflows/semgrep.yml"),
    ("ops/oss/scorecard.yml", ".github/workflows/scorecard.yml"),
    ("ops/oss/dependabot-auto-merge.yml", ".github/workflows/dependabot-auto-merge.yml"),
    ("ops/oss/dependabot.yml", ".github/dependabot.yml"),
    ("ops/oss/SECURITY.md", "SECURITY.md"),
)


def default_out() -> str:
    """Default export dir, under $HOME and outside the private checkout, so a plain
    run never leaves untracked files in the repo. Resolved at call time (tests set HOME)."""
    return str(Path.home() / "oss-export" / "local-llm-software-factory-oss")

EXPORT_NAME = "jaingxyz/local-llm-software-factory-oss"
EXPORT_AUTHOR = "jaingxyz"
EXPORT_AUTHOR_EMAIL = "256215159+jaingxyz@users.noreply.github.com"

LAUNCHD_PREFIX = "com.example"


IDENTIFIERS_FILE = "ops/oss/export-identifiers.private.json"


def load_identifiers(repo=None):
    """Load private cleanup identifiers. Missing file => no personal-name rules."""
    root = Path(repo) if repo is not None else REPO_ROOT
    path = root / IDENTIFIERS_FILE
    if not path.is_file():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    return data if isinstance(data, dict) else {}


IDENTIFIERS = load_identifiers()

EXCLUDED_PREFIXES = [
    "bench/results/",           # bench host telemetry
    ".tmp_cut.py",              # scratch file
    ".commit-msg.tmp",          # accidental job commit-message scratch files
    "COMMIT_MSG.tmp",
    ".merge-msg.txt",
    IDENTIFIERS_FILE,           # private identifier list; never published
]

# Files that must be present in the exported tree so a public drop is licensed.
REQUIRED_EXPORT_FILES = ("LICENSE",)

# Synthetic secret-shaped fixtures used by redaction tests. Test files only.
SCANNER_ALLOW_PATHS = (
    "tests/test_memory_dreaming.py",
    "tests/test_factory94_github_outage.py",
    "tests/test_hermes_config_sanitized.py",
)


# Uniform text transforms applied to text files in the exported tree.
# Order matters: longer/more specific patterns first.
# Launchd labels become com.example in every text file so quoted Python heredocs still work.
def _source_escaped_dots(dotted: str, *, repl: bool) -> str:
    """Match or rewrite dots the way Python/awk source writes them: two backslashes and a dot."""
    joiner = r"\\\\." if repl else r"\\\\\."
    parts = dotted.split(".") if repl else [re.escape(p) for p in dotted.split(".")]
    return joiner.join(parts)


# Non-personal home dirs that must survive the export untouched: the isolated VM's guest
# account (code and plists address it literally) and macOS's shared folder. Rewriting them
# to $HOME would change what the public code does.
_NON_PERSONAL_USERS = r"(?!(?:factory|Shared)(?![A-Za-z0-9_.-]))"
_MAC_HOME_RE = r"/Users/" + _NON_PERSONAL_USERS + r"[A-Za-z0-9_.-]+"


def _transforms_for(rel, identifiers=None):
    # Always write com.example (not a shell parameter expansion) so quoted
    # Python heredocs, such as ops/setup/launchagents.sh, still load the
    # renamed templates.
    ids = IDENTIFIERS if identifiers is None else identifiers
    rules = [
        ("personal home path", re.compile(_MAC_HOME_RE), "$HOME"),
        ("personal home path (lowercase)", re.compile(r"/home/[A-Za-z0-9_.-]+"), "$HOME"),
    ]
    prefix = ids.get("launchd_prefix") or ""
    if prefix:
        rules.append(("escaped launchd prefix", re.compile(_source_escaped_dots(prefix, repl=False)), _source_escaped_dots("com.example", repl=True)))
        rules.append(("launchd prefix", re.compile(re.escape(prefix)), "com.example"))
    host = ids.get("hostname") or ""
    if host:
        rules.append(("maintainer hostname", re.compile(re.escape(host), re.I), "localhost"))
    repos = ids.get("personal_repos") or {}
    if isinstance(repos, list):
        repos = {name: "example-app" for name in repos}
    for name in sorted(repos, key=len, reverse=True):
        rules.append(("personal repo name", re.compile(r"\b" + re.escape(name) + r"\b"), repos[name]))
    full = ids.get("full_name") or ""
    if full:
        rules.append(("maintainer full name", re.compile(re.escape(full)), "the maintainer"))
    first = ids.get("name") or ""
    if first:
        rules.append(("maintainer name", re.compile(r"\b" + re.escape(first) + r"\b"), "the maintainer"))
        rules.append(("maintainer name (lowercase)", re.compile(r"\b" + re.escape(first.lower()) + r"\b"), "the maintainer"))
    surname = ids.get("surname") or ""
    if surname:
        rules.append(("maintainer surname", re.compile(r"\b" + re.escape(surname) + r"\b"), "the maintainer"))
    user = ids.get("username") or ""
    if user:
        rules.append(("maintainer username", re.compile(re.escape(user)), "example"))
    rules.extend([
        ("private google doc links", re.compile(r"https?://docs\.google\.com/[^\s)\]'\"]+"), "<private doc link removed>"),
        ("private google doc links (escaped)", re.compile(r"https\\://docs\.google\.com/[^\s)\]'\"]+"), "<private doc link removed>"),
        ("chat message ids", re.compile(r"\b[t][0-9]{3,}[a-z0-9]*\b"), "t-ref"),
        ("sample-app app refs (word)", re.compile(r"\b[Oo]uting\b"), "sample-app"),
    ])
    return rules


TRANSFORMS = _transforms_for("")  # default set, kept for tests/compat


# Documented exceptions: forbid-list hits that are synthetic and not real addresses.
# (kind, file-substring, match-substring) — the scan still lists them, but the
# report derives the exceptions line from this allowlist instead of hard-coding it.
ALLOWED_HITS = [
    ("personal email", "tests/test_memory_dreaming.py", "jane.doe@fastmail.fm"),
    ("personal email", "tests/test_memory_dreaming.py", "jane@fastmail.fm"),
    ("personal email", "tests/test_memory_dreaming.py", "bob@proton.me"),
    ("personal email", "tests/test_memory_dreaming.py", "x@yahoo.co"),
    ("personal email", "tests/test_engine_shadow.py", "@example.com"),
    ("personal email", "factory/export_pipeline.py", "jane.doe@fastmail.fm"),
    ("personal email", "factory/export_pipeline.py", "jane@fastmail.fm"),
    ("personal email", "factory/export_pipeline.py", "bob@proton.me"),
    ("personal email", "factory/export_pipeline.py", "x@yahoo.co"),
    ("personal email", "tests/test_leak_check.py", "someone@private-mail.net"),
    ("personal email", "tests/test_pr_description.py", "someone@private-mail.net"),
    ("personal email", "tests/test_metrics_lessons.py", "jane.doe@gmail.com"),
    ("personal email", "factory/export_pipeline.py", "someone@private-mail.net"),
    ("personal email", "factory/export_pipeline.py", "jane.doe@gmail.com"),
]


def _build_leak_patterns(identifiers=None):
    ids = IDENTIFIERS if identifiers is None else identifiers
    pats = [
        ("personal home path", re.compile(_MAC_HOME_RE)),
        ("personal home path (lowercase)", re.compile(r"/home/[A-Za-z0-9_.-]+")),
    ]
    first = ids.get("name") or ""
    if first:
        pats.append(("maintainer name", re.compile(r"\b(" + re.escape(first) + r"|" + re.escape(first.lower()) + r")\b")))
    user = ids.get("username") or ""
    if user:
        pats.append(("maintainer username", re.compile(re.escape(user))))
    host = ids.get("hostname") or ""
    if host:
        pats.append(("maintainer hostname", re.compile(re.escape(host), re.I)))
    full = ids.get("full_name") or ""
    if full:
        pats.append(("maintainer full name", re.compile(re.escape(full))))
    surname = ids.get("surname") or ""
    if surname:
        pats.append(("maintainer surname", re.compile(r"\b" + re.escape(surname) + r"\b")))
    prefix = ids.get("launchd_prefix") or ""
    if prefix:
        pats.append(("launchd prefix", re.compile(re.escape(prefix))))
    repos = ids.get("personal_repos") or {}
    names = list(repos.keys()) if isinstance(repos, dict) else list(repos)
    if names:
        pats.append(("personal repo name", re.compile(r"\b(" + "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True)) + r")\b")))
    pats.extend([
        ("google doc link", re.compile(r"docs\.google\.com")),
        ("chat message id", re.compile(r"\b[t][0-9]{3,}[a-z0-9]*\b")),
        ("sample-app app ref", re.compile(r"\bouting\b", re.IGNORECASE)),
        ("personal email", re.compile(r"[A-Za-z0-9._%+-]+@(?!(?:example\.|localhost|test\.|users\.noreply\.github\.com|factory\.|w\.|y\.|invalid|local|cursor\.com|anthropic\.com|github\.com))[A-Za-z0-9.-]+\.[A-Za-z]{2,}")),
    ])
    return pats


LEAK_PATTERNS = _build_leak_patterns()



def _run(cmd, cwd=None, capture=True):
    return subprocess.run(cmd, cwd=cwd, capture_output=capture, text=True)


def _git_files(repo: Path, base: str) -> list[str]:
    """List files at the base ref (private main) as repo-relative paths."""
    r = _run(["git", "-C", str(repo), "ls-tree", "-r", "--name-only", base])
    if r.returncode != 0:
        raise RuntimeError(f"git ls-tree failed for {base}: {r.stderr.strip()}")
    return [line for line in r.stdout.splitlines() if line.strip()]


def _git_modes(repo: Path, base: str) -> dict:
    """Return {rel: mode} for the base tree (e.g. '100755', '100644', '120000')."""
    r = _run(["git", "-C", str(repo), "ls-tree", "-r", "-t", base])
    if r.returncode != 0:
        raise RuntimeError(f"git ls-tree failed for {base}: {r.stderr.strip()}")
    modes = {}
    for line in r.stdout.splitlines():
        # "100644 blob <sha>\t<path>"
        parts = line.split("\t", 1)
        if len(parts) != 2:
            continue
        meta = parts[0].split()
        if len(meta) < 2:
            continue
        modes[parts[1]] = meta[0]
    return modes


def _is_binary(data: bytes) -> bool:
    return b"\x00" in data


def _apply_transforms(text: str, rel: str = "") -> str:
    for _, pat, repl in _transforms_for(rel):
        text = pat.sub(repl, text)
    return text


def _transform_repos_yaml(text: str) -> str:
    """Personal data config: drop the class-P personal repos/paths (keep the shape)."""
    text = re.sub(r"(?ms)^class_p:.*?(?=^visibility:)", "class_p:\n  repos: []\n  paths: []\n", text)
    return text


def _missing_required(tree: Path) -> list[str]:
    """Required export files that are absent from the copied tree."""
    return [rel for rel in REQUIRED_EXPORT_FILES if not (tree / rel).is_file()]


def _copy_tree(repo: Path, base: str, dest: Path) -> dict:
    """Copy the base tree into dest, applying transforms. Returns a report dict."""
    files = _git_files(repo, base)
    modes = _git_modes(repo, base)
    report = {"files": [], "excluded": [], "transforms": [], "skipped": [], "modes": {}}
    dest.mkdir(parents=True, exist_ok=True)
    # public-side templates are placed only in the exported tree
    # read from the export base (not the running checkout) so another ref gets its own templates
    for src_rel, dest_rel in EXPORT_TEMPLATES:
        shown = _run(["git", "-C", str(repo), "show", f"{base}:{src_rel}"])
        if shown.returncode != 0:
            continue
        out_path = dest / dest_rel
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(shown.stdout, encoding="utf-8")
        report["files"].append(dest_rel)
        report["modes"][dest_rel] = "100644"
    report.setdefault("renames", [])
    for rel in files:
        if any(rel == p or rel.startswith(p) for p in EXCLUDED_PREFIXES):
            report["excluded"].append(rel)
            continue
        r = _run(["git", "-C", str(repo), "show", f"{base}:{rel}"])
        if r.returncode != 0:
            report["skipped"].append(rel)
            continue
        data = r.stdout.encode("utf-8", errors="surrogateescape") if isinstance(r.stdout, str) else r.stdout
        prefix = (IDENTIFIERS.get("launchd_prefix") or "")
        out_rel = rel.replace(prefix, "com.example") if prefix and prefix in rel else rel
        if out_rel != rel:
            report["renames"].append(f"{rel} -> {out_rel}")
        out_path = dest / out_rel
        out_path.parent.mkdir(parents=True, exist_ok=True)
        mode = modes.get(rel, "100644")
        report["modes"][out_rel] = mode
        if mode == "120000":
            # symlink: git show prints the target path text; recreate the symlink
            target = data.decode("utf-8", errors="surrogateescape").rstrip("\n")
            if out_path.lexists():
                out_path.unlink()
            out_path.symlink_to(target)
            report["files"].append(out_rel)
            continue
        if _is_binary(data):
            out_path.write_bytes(data)
            report["files"].append(out_rel)
        else:
            text = data.decode("utf-8", errors="replace")
            before = text
            # Keep LICENSE verbatim so identifier rewrites cannot change the copyright holder.
            if rel != "LICENSE":
                if rel == "config/repos.yaml":
                    text = _transform_repos_yaml(text)
                text = _apply_transforms(text, rel)
            if text != before:
                report["transforms"].append(out_rel)
            out_path.write_text(text, encoding="utf-8")
            report["files"].append(out_rel)
        if mode == "100755":
            out_path.chmod(0o755)
        else:
            out_path.chmod(0o644)
    return report


def _is_allowed(hit: dict) -> bool:
    for kind, file_sub, match_sub in ALLOWED_HITS:
        if hit["kind"] == kind and file_sub in hit["file"] and match_sub in hit["match"]:
            return True
    return False


def _is_fixture_email(addr: str) -> bool:
    domain = addr.rsplit("@", 1)[-1].lower()
    return domain.endswith((".local", ".test", ".invalid", ".localhost"))


def _scan_tree(tree: Path) -> list[dict]:
    """Forbid-list leak scan over the exported tree. Returns list of hits."""
    hits = []
    for path in sorted(tree.rglob("*")):
        if path.is_dir() or path.is_symlink():
            continue
        rel = path.relative_to(tree)
        data = path.read_bytes()
        if _is_binary(data):
            continue
        text = data.decode("utf-8", errors="replace")
        for name, pat in LEAK_PATTERNS:
            for m in pat.finditer(text):
                if name == "personal email" and _is_fixture_email(m.group(0)):
                    continue
                line = text[:m.start()].count("\n") + 1
                hits.append({"file": str(rel), "line": line, "kind": name, "match": m.group(0)[:80]})
    # Also scan exported relative paths (filenames), not just file contents.
    for path in sorted(tree.rglob("*")):
        rel = str(path.relative_to(tree))
        if rel in (".", ""):
            continue
        for name, pat in LEAK_PATTERNS:
            for m in pat.finditer(rel):
                hits.append({"file": rel, "line": 0, "kind": f"{name} (path)", "match": m.group(0)[:80]})
    return hits


def _scanner_path_allowed(path: str) -> bool:
    norm = path.replace("\\", "/")
    return any(norm.endswith(s) or f"/{s}" in f"/{norm}" for s in SCANNER_ALLOW_PATHS)


def _gitleaks(tree: Path):
    exe = shutil.which("gitleaks")
    if not exe:
        return {"ran": False, "detail": "gitleaks NOT installed - export fails (install with: brew install gitleaks)", "rc": None}
    tmp = Path(tempfile.mkstemp(prefix="gitleaks-export-", suffix=".json")[1])
    try:
        r = _run([exe, "detect", "--source", str(tree), "--no-git",
                  "--report-format", "json", "--report-path", str(tmp), "--exit-code", "0"])
        if r.returncode != 0:
            return {"ran": True, "rc": r.returncode, "detail": f"gitleaks exited {r.returncode}"}
        if not tmp.exists():
            return {"ran": True, "rc": 1, "detail": "gitleaks produced no report"}
        raw = tmp.read_text(encoding="utf-8", errors="replace")
        try:
            findings = json.loads(raw if raw.strip() else "[]")
        except json.JSONDecodeError:
            return {"ran": True, "rc": 1, "detail": "gitleaks report was not valid JSON"}
        if isinstance(findings, dict):
            findings = findings.get("leaks") or findings.get("findings") or []
        leftover = [f for f in findings if not _scanner_path_allowed(str(f.get("File") or ""))]
        # Summarize file:rule:line only — never include secret values.
        parts = []
        for f in leftover[:12]:
            fn = Path(str(f.get("File") or "?")).name
            parts.append(f"{f.get('RuleID', '?')}:{fn}:{f.get('StartLine', '?')}")
        summary = f"{len(leftover)} findings after test-fixture allowlist ({len(findings)} raw)"
        if parts:
            summary += " " + ", ".join(parts)
        return {"ran": True, "rc": (1 if leftover else 0), "detail": summary}
    finally:
        tmp.unlink(missing_ok=True)


def _trufflehog_finding_path(obj: dict) -> str:
    meta = obj.get("SourceMetadata") or {}
    if not isinstance(meta, dict):
        meta = {}
    data = meta.get("Data") if isinstance(meta, dict) else {}
    if isinstance(data, dict):
        for v in data.values():
            if isinstance(v, dict) and v.get("file"):
                return str(v["file"])
    return str(obj.get("file") or obj.get("File") or "")


def _trufflehog(tree: Path):
    exe = shutil.which("trufflehog")
    if not exe:
        return {"ran": False, "detail": "trufflehog NOT installed - export fails (install with: brew install trufflehog)", "rc": None}
    r = _run([exe, "filesystem", str(tree), "--json", "--no-update"])
    if r.returncode not in (0, 183):
        # 183 is trufflehog's "findings present" status when --fail is not used
        # on some versions; still parse stdout. Other codes are tool failures.
        if not (r.stdout or "").strip():
            return {"ran": True, "rc": r.returncode or 1, "detail": f"trufflehog exited {r.returncode} with no JSON"}
    leftover = []
    raw_n = 0
    for line in (r.stdout or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not (obj.get("DetectorName") or obj.get("DetectorType") or obj.get("Raw") or obj.get("RawV2")):
            continue
        raw_n += 1
        path = _trufflehog_finding_path(obj)
        if not _scanner_path_allowed(path):
            leftover.append(Path(path).name or path)
    summary = f"{len(leftover)} findings after test-fixture allowlist ({raw_n} raw)"
    if leftover:
        summary += " " + ", ".join(leftover[:12])
    return {"ran": True, "rc": (1 if leftover else 0), "detail": summary}


def _scanner_fail(scanner: dict) -> bool:
    """A missing scanner or a non-zero scanner exit fails the export (safer default for publication)."""
    if not scanner.get("ran"):
        return True
    return scanner.get("rc") not in (0, None)


def _make_squash_commit(tree: Path, out: Path) -> dict:
    """Create a single orphan squashed commit in a fresh repo under out/repo."""
    repo_dir = out / "repo"
    if repo_dir.exists():
        shutil.rmtree(repo_dir)
    repo_dir.mkdir(parents=True)
    shutil.copytree(tree, repo_dir, dirs_exist_ok=True, symlinks=True)
    _run(["git", "init", "-q", "-b", "main"], cwd=repo_dir)
    _run(["git", "add", "-A"], cwd=repo_dir)
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S") + "+0000"
    env = dict(os.environ)
    env.update({
        "GIT_AUTHOR_NAME": EXPORT_AUTHOR,
        "GIT_AUTHOR_EMAIL": EXPORT_AUTHOR_EMAIL,
        "GIT_COMMITTER_NAME": EXPORT_AUTHOR,
        "GIT_COMMITTER_EMAIL": EXPORT_AUTHOR_EMAIL,
        "GIT_AUTHOR_DATE": ts,
        "GIT_COMMITTER_DATE": ts,
    })
    msg = "Squashed OSS export of local-llm-software-factory (dry-run artifact)\n\n"
    msg += "Author/committer: jaingxyz <256215159+jaingxyz@users.noreply.github.com>\n"
    msg += f"Export time: {ts} UTC\n"
    r = subprocess.run(["git", "commit", "-q", "-m", msg], cwd=repo_dir, env=env, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"squash commit failed: {r.stderr.strip()}")
    sha = _run(["git", "rev-parse", "HEAD"], cwd=repo_dir).stdout.strip()
    return {"sha": sha, "repo_dir": str(repo_dir), "author": EXPORT_AUTHOR, "author_email": EXPORT_AUTHOR_EMAIL, "ts": ts}


def _write_report(report_path: Path, data: dict) -> None:
    lines = [
        "# OSS export leak report",
        "",
        f"Proposed public repo: {EXPORT_NAME} (not created)",
        f"Export time (UTC): {data['ts']}",
        f"Squashed commit: {data['commit']['sha']} (author/committer jaingxyz <{EXPORT_AUTHOR_EMAIL}>)",
        "",
        "## Transforms applied",
    ]
    for f in data["report"]["transforms"]:
        lines.append(f"- {f}")
    lines += ["", "## Excluded files"]
    for f in data["report"]["excluded"]:
        lines.append(f"- {f}")
    if not data["report"]["excluded"]:
        lines.append("(none)")
    lines += ["", "## Forbid-list leak hits"]
    hits = data["leaks"]
    exceptions = [h for h in hits if _is_allowed(h)]
    real_hits = [h for h in hits if not _is_allowed(h)]
    if real_hits:
        for h in real_hits:
            lines.append(f"- {h['file']}:{h['line']} [{h['kind']}] {h['match']}")
        if exceptions:
            lines.append("")
            lines.append("Documented exceptions (synthetic, not real addresses):")
            for h in exceptions:
                lines.append(f"- {h['file']}:{h['line']} [{h['kind']}] {h['match']}")
    elif exceptions:
        lines.append("(none beyond documented exceptions)")
        lines.append("")
        lines.append("Documented exceptions (synthetic, not real addresses):")
        for h in exceptions:
            lines.append(f"- {h['file']}:{h['line']} [{h['kind']}] {h['match']}")
    else:
        lines.append("(none)")
    lines += ["", "## Scanner results"]
    lines.append(f"- gitleaks: {data['gitleaks']['detail']} (rc={data['gitleaks'].get('rc', 'n/a')})")
    lines.append(f"- trufflehog: {data['trufflehog']['detail']} (rc={data['trufflehog'].get('rc', 'n/a')})")
    lines += ["", "## Skill text"]
    lines.append("- no skill text exported: config/factory-skills.lock, config/skill-packs.yaml, "
                 "factory/runner/skill_packs.py and the docs are carried; skills repo text is NOT included")
    lines += ["", "## Fresh-install gate"]
    lines.append(f"- exported tree hash: {data['tree']}")
    lines.append(f"- fresh-install result: {data['fresh_install']} " + {
        "pass": "(passed in the last 7 days for this exact tree)",
        "fail": "(FAILED for this exact tree: export unsuccessful)",
    }.get(data["fresh_install"], "(no passing fresh-install e2e recorded for this tree in the last 7 days; "
                                 "run scripts/factory-fresh-install-check.sh before this export is publication-ready)"))
    lines += ["", "## Push"]
    lines.append("- push: not performed (dry-run default; push requires the maintainer's sign-off and the explicit flag)")
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _push() -> int:
    print("push refused: OSS export push requires the maintainer's explicit sign-off "
          "(the --push flag existing is not sign-off). No remote was created and nothing was pushed.", file=sys.stderr)
    return 2


def cmd_export(args) -> int:
    repo = Path(args.repo).resolve()
    out = Path(args.out).resolve()
    report_path = Path(args.report).resolve() if args.report else out / "leak-report.md"
    if args.push:
        gate = "unknown"
        if (out / "repo" / ".git").exists():
            gate = fresh_install.gate_status(fresh_install.record_path(), fresh_install.tree_hash(out / "repo"),
                                             datetime.now(timezone.utc))
        if gate != "pass":
            print(f"push refused: the fresh-install e2e gate is {gate!r} for the artifact in {out} "
                  "(a pass for this exact tree in the last 7 days is required)", file=sys.stderr)
            return 1
        return _push()
    if args.fresh_install_result == "fail":
        print("export refused: the fresh-install e2e FAILED; refusing to produce a publication-ready artifact", file=sys.stderr)
        return 1

    tree = out / "tree"
    if tree.exists():
        shutil.rmtree(tree)
    report = _copy_tree(repo, args.base, tree)
    missing = _missing_required(tree)
    if missing:
        print(
            "export refused: required file(s) missing from the exported tree: "
            + ", ".join(missing),
            file=sys.stderr,
        )
        # Drop a previous squash repo/report so a refused run cannot leave a stale artifact.
        repo_dir = out / "repo"
        if repo_dir.exists():
            shutil.rmtree(repo_dir)
        if report_path.exists():
            report_path.unlink()
        return 1

    leaks = _scan_tree(tree)
    gitleaks = _gitleaks(tree)
    trufflehog = _trufflehog(tree)

    commit = _make_squash_commit(tree, out)
    tree_id = fresh_install.tree_hash(Path(commit["repo_dir"]))
    gate = args.fresh_install_result
    if gate == "auto":
        gate = fresh_install.gate_status(fresh_install.record_path(), tree_id, datetime.now(timezone.utc))
    data = {
        "tree": tree_id,
        "report": report,
        "leaks": leaks,
        "gitleaks": gitleaks,
        "trufflehog": trufflehog,
        "commit": commit,
        "ts": commit["ts"],
        "fresh_install": gate,
    }
    _write_report(report_path, data)

    real_hits = [h for h in leaks if not _is_allowed(h)]
    print(f"dry-run export written to {out}")
    print(f"  squashed commit: {commit['sha']}")
    print(f"  files: {len(report['files'])} ({len(report['excluded'])} excluded, {len(report['transforms'])} transformed)")
    print(f"  forbid-list leak hits: {len(real_hits)} (+{len(leaks) - len(real_hits)} documented exceptions)")
    print(f"  gitleaks: {gitleaks['detail']} (rc={gitleaks.get('rc')})")
    print(f"  trufflehog: {trufflehog['detail']} (rc={trufflehog.get('rc')})")
    print(f"  report: {report_path}")
    print(f"  tree hash: {tree_id}; fresh-install gate: {gate}")
    scanner_fail = _scanner_fail(gitleaks) or _scanner_fail(trufflehog)
    publication_ready = (
        not real_hits
        and not scanner_fail
        and gate == "pass"
    )
    if not publication_ready:
        print("  export is NOT publication-ready (see report)", file=sys.stderr)
    if real_hits:
        print("  NOTE: leak report lists forbid-list hits; review before any push", file=sys.stderr)
    if gate == "fail":
        print("  export UNSUCCESSFUL: the fresh-install e2e failed for this exact tree", file=sys.stderr)
    if real_hits or scanner_fail or gate == "fail":
        return 1
    return 0


def cmd_leak_check(args) -> int:
    repo = Path(args.repo).resolve()
    out = Path(args.out).resolve()
    tree = out / "tree"
    if tree.exists():
        shutil.rmtree(tree)
    report = _copy_tree(repo, args.base, tree)
    leaks = _scan_tree(tree)
    real = [h for h in leaks if not _is_allowed(h)]
    for h in real:
        print(f"LEAK {h['file']}:{h['line']} [{h['kind']}] {h['match']}")
    print(f"{len(real)} forbid-list hit(s) ({len(leaks) - len(real)} documented exceptions); {len(report['excluded'])} file(s) excluded")
    return 1 if real else 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m factory.export_pipeline")
    sub = p.add_subparsers(dest="cmd")
    e = sub.add_parser("export")
    e.add_argument("--repo", default=str(REPO_ROOT))
    e.add_argument("--base", default="main")
    e.add_argument("--out", default=None)
    e.add_argument("--report")
    e.add_argument("--push", action="store_true", help="attempt a push (refuses unless the maintainer signs off)")
    # auto = read the fresh-install record for this tree hash; there is no manual "pass" (only a recorded run counts)
    e.add_argument("--fresh-install-result", choices=["auto", "fail", "unknown"], default="auto")
    e.set_defaults(func=cmd_export)
    lc = sub.add_parser("leak-check")
    lc.add_argument("--repo", default=str(REPO_ROOT))
    lc.add_argument("--base", default="main")
    lc.add_argument("--out", default=None)
    lc.set_defaults(func=cmd_leak_check)
    # default subcommand: export (dry-run default)
    p.set_defaults(func=cmd_export, cmd="export", push=False, fresh_install_result="auto", report=None, base="main", repo=str(REPO_ROOT), out=None)
    return p


def main(argv=None) -> int:
    p = build_parser()
    args = p.parse_args(argv)
    if args.cmd == "leak-check" and args.out is None:
        args.out = str(Path(os.environ.get("TMPDIR", "/tmp")) / "oss-export-leak-check-tmp")
    if args.out is None:
        args.out = default_out()
    if not hasattr(args, "func") or args.func is None:
        p.print_help()
        return 2
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
