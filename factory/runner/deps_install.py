"""Networked dependency step: add a card's approved new dependency, outside the engine sandbox.

Builders run with no network, so a card that needs a new package cannot add it (and must not
hand-write lockfile hashes).  A ``deps_install`` request (ops/hermes/factory-requests.py, see
docs/hermes-inbox.md) runs this step on the host, in the card's own worktree on ``card/<card>``
(created from ``origin/<base>`` when it does not exist):

1. Validate the request (fail closed): card, ecosystem npm|pip|uv|cargo, 1-20 package specs
   ``name`` or ``name@version`` (exact versions only), and a non-empty ``approved_by``.
2. Refuse a dirty worktree, a worktree whose branch is not the card branch, and worktree config
   that could steer the tool away from the public registry (.npmrc, pip.conf, uv index/sources,
   .cargo/config, non-registry lockfile URLs).
3. Run the tool with an argument list and a minimal environment pinned to the public registry,
   with scripts / builds disabled where the tool allows:
   npm   ``npm install --save-exact --ignore-scripts --no-audit --no-fund <pkgs>``
   pip   resolve with ``pip install --dry-run --report --no-deps --only-binary=:all:`` (no build),
         then pin ``name==version`` in requirements.txt (pip has no lockfile)
   uv    ``uv add --no-sync --no-build name==version`` (versions resolved as for pip)
   cargo ``cargo add name@=version`` (latest from ``cargo search`` when no version is given)
4. Verify: only the manifest and lockfile changed, HEAD did not move, the new top-level entries
   are exactly the requested packages (pinned exactly; existing entries unchanged), and the tool
   output shows no install/build script.  Otherwise the worktree is restored and the request is
   rejected with the reason.
5. Commit "Add <pkgs> dependency (networked step)", push ``card/<card>`` (normal push, after the
   same private-visibility guard as the job; a GitHub outage keeps the commit and is recorded
   through factory.publish.github, any other push failure undoes the commit), and append the
   license and unpacked size of each new package to ``jobs/<card>.deps.json``.

It never starts a round, clears ``.failed``, changes a cap, or touches main or other branches.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Sequence, Tuple

try:  # Python 3.11+
    import tomllib
except ImportError:  # pragma: no cover
    tomllib = None  # type: ignore

ECOSYSTEMS = ("npm", "pip", "uv", "cargo")
MAX_PACKAGES = 20
MAX_SPEC = 214
TIMEOUT_S = 600
CARD_RE = re.compile(r"factory-[A-Za-z0-9._-]+")
VERSION_RE = re.compile(r"[0-9]+(?:\.[0-9]+){0,3}(?:[-+.]?[0-9A-Za-z]+(?:\.[0-9A-Za-z]+)*)?")
NAME_RE = {
    "npm": re.compile(r"(?:@[a-z0-9][a-z0-9._-]*/)?[a-z0-9][a-z0-9._-]*"),
    "pip": re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?"),
    "uv": re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?"),
    "cargo": re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*"),
}
NPM_REGISTRY = "https://registry.npmjs.org/"
PYPI_INDEX = "https://pypi.org/simple"
MANIFEST = {"npm": "package.json", "pip": "requirements.txt", "uv": "pyproject.toml", "cargo": "Cargo.toml"}
LOCKFILES = {"npm": ("package-lock.json",), "pip": (), "uv": ("uv.lock",), "cargo": ("Cargo.lock",)}
NPM_DEP_KEYS = ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies")
CARGO_DEP_KEYS = ("dependencies", "dev-dependencies", "build-dependencies")
# Tool output that means a lifecycle / build script ran.
SCRIPT_RE = re.compile(
    r"^> \S+@\S+ (?:preinstall|install|postinstall|prepare|prepublish)\b"
    r"|^\s*Running setup\.py|^\s*Building wheel|^\s*Building \S+ @|^\s*Running `.*build-script"
    r"|^\s*Compiling \S+ v", re.M)

Run = Callable[[Sequence[str], Optional[str], Optional[Dict[str, str]], int], Tuple[int, str]]


class Rejected(Exception):
    """The request cannot be applied; the message is the reason (no secrets)."""


def _real_run(argv: Sequence[str], cwd: Optional[str] = None, env: Optional[Dict[str, str]] = None,
              timeout: int = TIMEOUT_S) -> Tuple[int, str]:
    try:
        p = subprocess.run(list(argv), cwd=cwd, env=env, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except subprocess.TimeoutExpired:
        return 124, f"{argv[0]} timed out after {timeout}s"
    except OSError as e:
        return 127, f"{argv[0]}: {e}"


# --------------------------------------------------------------------------------------------
# Request validation
# --------------------------------------------------------------------------------------------

@dataclass
class Spec:
    name: str
    version: str = ""  # "" = latest stable, pinned exactly

    def __str__(self) -> str:
        return f"{self.name}@{self.version}" if self.version else self.name


def parse_spec(ecosystem: str, raw: object) -> Spec:
    if not isinstance(raw, str) or not raw or len(raw) > MAX_SPEC or raw != raw.strip():
        raise Rejected(f"bad package spec {str(raw)[:80]!r}")
    at = raw.rfind("@")
    name, version = (raw[:at], raw[at + 1:]) if at > 0 else (raw, "")
    if not NAME_RE[ecosystem].fullmatch(name):
        raise Rejected(f"bad {ecosystem} package name {name[:80]!r}")
    if at > 0 and not VERSION_RE.fullmatch(version):
        raise Rejected(f"version for {name} must be an exact version, not {version[:40]!r}")
    return Spec(name, version)


def validate(r: dict) -> str:
    """'' when the request is well formed, else the rejection reason."""
    card = r.get("card")
    if not isinstance(card, str) or not CARD_RE.fullmatch(card):
        return f"bad card name {str(card)[:80]!r}"
    eco = r.get("ecosystem")
    if eco not in ECOSYSTEMS:
        return f"ecosystem must be {'|'.join(ECOSYSTEMS)}"
    appr = r.get("approved_by")
    if not isinstance(appr, str) or not appr.strip():
        return "approved_by is required for deps_install (fail closed)"
    for k in ("note", "from", "approved_by"):
        v = r.get(k)
        if v is not None and (not isinstance(v, str) or "\x00" in v or len(v) > 4096):
            return f"{k} must be a short string"
    pk = r.get("packages")
    if not isinstance(pk, list) or not pk or len(pk) > MAX_PACKAGES:
        return f"packages must be a list of 1-{MAX_PACKAGES} package specs"
    try:
        specs = [parse_spec(eco, p) for p in pk]
    except Rejected as e:
        return str(e)
    names = [_norm(eco, s.name) for s in specs]
    if len(set(names)) != len(names):
        return "packages lists a package twice"
    return ""


def _norm(eco: str, name: str) -> str:
    """Name as the ecosystem compares it (PEP 503 for Python, '-'=='_' for cargo)."""
    if eco in ("pip", "uv"):
        return re.sub(r"[-_.]+", "-", name).lower()
    if eco == "cargo":
        return name.replace("_", "-")
    return name


# --------------------------------------------------------------------------------------------
# Worktree helpers
# --------------------------------------------------------------------------------------------

@dataclass
class Where:
    repo: str        # checkout the worktree belongs to
    worktree: str
    gh: str          # owner/name for the visibility guard
    base: str


def resolve_where(card: str, task_body: str, targets_config: str) -> Where:
    """The card's target from its first ``Repo:`` line (default target when there is none)."""
    from pathlib import Path

    from factory import targets

    m = re.search(r"^Repo:\s+([A-Za-z0-9_./-]+)", task_body or "", re.M)
    value = (m.group(1).rstrip(".") if m else "")
    try:
        if not value:
            import yaml
            with open(targets_config, encoding="utf-8") as f:
                value = str((yaml.safe_load(f) or {}).get("default") or "")
        t = targets.resolve(value, card=card, config_path=Path(targets_config))
    except (targets.UnknownTargetError, OSError, ValueError, KeyError) as e:
        raise Rejected(f"card target not resolvable: {str(e)[:200]}")
    return Where(str(t.path), str(t.worktree_dir), t.gh, t.base)


def _git(run: Run, cwd: str, *args: str) -> Tuple[int, str]:
    return run(["git", "-C", cwd, *args], None, None, 120)


def ensure_worktree(run: Run, where: Where, card: str) -> str:
    """Use the card worktree; create it on card/<card> from origin/<base> when missing."""
    branch = f"card/{card}"
    if not os.path.isdir(where.worktree):
        rc, out = _git(run, where.repo, "fetch", "-q", "origin", where.base)
        if rc != 0:
            raise Rejected(f"git fetch origin {where.base} failed: {_short(out)}")
        from factory.runner import branch_reuse
        import io
        buf = io.StringIO()
        if branch_reuse.ensure_worktree(where.repo, card, where.worktree, f"origin/{where.base}", out=buf) != 0:
            raise Rejected(f"could not create the card worktree: {_short(buf.getvalue())}")
        made = f"created {branch} worktree from origin/{where.base}"
    else:
        made = ""
    rc, cur = _git(run, where.worktree, "symbolic-ref", "-q", "--short", "HEAD")
    if rc != 0 or cur.strip() != branch:
        raise Rejected(f"worktree is on {cur.strip() or 'a detached HEAD'}, not {branch}")
    return made


def _status(run: Run, wt: str) -> List[str]:
    rc, out = _git(run, wt, "status", "--porcelain", "--untracked-files=all")
    if rc != 0:
        raise Rejected(f"git status failed: {_short(out)}")
    paths = []
    for line in out.splitlines():
        if len(line) > 3:
            p = line[3:]
            paths.append(p.split(" -> ")[-1].strip('"'))
    return paths


def _head(run: Run, wt: str) -> str:
    rc, out = _git(run, wt, "rev-parse", "HEAD")
    if rc != 0:
        raise Rejected(f"git rev-parse HEAD failed: {_short(out)}")
    return out.strip()


def restore(run: Run, wt: str, head: str) -> None:
    """Undo the tool's changes: back to ``head`` and remove new untracked (not ignored) files.
    The worktree was clean before the step, so nothing else is lost."""
    _git(run, wt, "reset", "-q", "--hard", head)
    _git(run, wt, "clean", "-fdq")


def _short(text: str, limit: int = 300) -> str:
    try:
        from factory.publish.github import redact
        return redact(text or "", limit)
    except Exception:  # pragma: no cover
        return " ".join((text or "").split())[:limit]


def config_refusal(eco: str, wt: str) -> str:
    """Worktree config that could steer an unsandboxed tool away from the public registry."""
    if eco == "npm":
        from factory.runner.target_setup import refusal
        return refusal(wt)
    if eco in ("pip", "uv"):
        for name in ("pip.conf", "pip.ini", "uv.toml"):
            if os.path.lexists(os.path.join(wt, name)):
                return f"worktree {name} present"
        if eco == "uv":
            data = _toml(os.path.join(wt, "pyproject.toml"))
            uvcfg = (data.get("tool") or {}).get("uv") or {}
            if any(k in uvcfg for k in ("index", "index-url", "extra-index-url", "sources", "find-links")):
                return "pyproject.toml [tool.uv] sets an index or sources"
        return ""
    for name in (".cargo/config", ".cargo/config.toml"):
        if os.path.lexists(os.path.join(wt, name)):
            return f"worktree {name} present"
    return ""


def _toml(path: str) -> dict:
    if tomllib is None:
        raise Rejected("tomllib unavailable (Python 3.11+ needed)")
    try:
        with open(path, "rb") as f:
            return tomllib.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        raise Rejected(f"{os.path.basename(path)} unreadable: {type(e).__name__}")


# --------------------------------------------------------------------------------------------
# Top-level entries per ecosystem
# --------------------------------------------------------------------------------------------

def top_level(eco: str, wt: str) -> Dict[str, str]:
    """{normalized name: version spec} of the manifest's direct dependencies."""
    path = os.path.join(wt, MANIFEST[eco])
    out: Dict[str, str] = {}
    if eco == "npm":
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except FileNotFoundError:
            return out
        except (OSError, ValueError):
            raise Rejected("package.json unreadable")
        for key in NPM_DEP_KEYS:
            for n, v in ((data or {}).get(key) or {}).items():
                out[f"{key}:{n}"] = str(v)
        return out
    if eco == "pip":
        try:
            lines = open(path, encoding="utf-8").read().splitlines()
        except FileNotFoundError:
            return out
        for line in lines:
            s = line.split("#", 1)[0].strip()
            m = re.match(r"([A-Za-z0-9][A-Za-z0-9._-]*)\s*(.*)$", s)
            if m and not s.startswith("-"):
                out[_norm(eco, m.group(1))] = m.group(2).split(";")[0].strip()
        return out
    data = _toml(path)
    if eco == "uv":
        for dep in (data.get("project") or {}).get("dependencies") or []:
            m = re.match(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*(.*)$", str(dep))
            if m:
                out[_norm(eco, m.group(1))] = m.group(2).split(";")[0].strip()
        return out
    for key in CARGO_DEP_KEYS:
        for n, v in (data.get(key) or {}).items():
            out[f"{key}:{_norm(eco, n)}"] = str(v.get("version", "") if isinstance(v, dict) else v)
    return out


def _bare(eco: str, key: str) -> str:
    return key.split(":", 1)[1] if eco in ("npm", "cargo") else key


def _exact(eco: str, spec: str) -> str:
    """The pinned version in a manifest entry, or '' when the entry is not an exact pin."""
    s = spec.strip()
    if eco == "npm":
        return s if VERSION_RE.fullmatch(s) else ""
    if eco in ("pip", "uv"):
        m = re.fullmatch(r"==\s*(\S+)", s)
        return m.group(1) if m and VERSION_RE.fullmatch(m.group(1)) else ""
    m = re.fullmatch(r"=\s*(\S+)", s)
    return m.group(1) if m and VERSION_RE.fullmatch(m.group(1)) else ""


def check_entries(eco: str, before: Dict[str, str], after: Dict[str, str], specs: List[Spec]) -> Dict[str, str]:
    """Raise Rejected unless the new top-level entries are exactly ``specs``, each pinned exactly
    (to the requested version when one was given), and no existing entry changed.
    Returns {requested name: pinned version}."""
    changed = sorted(_bare(eco, k) for k in before if k in after and after[k] != before[k])
    removed = sorted(_bare(eco, k) for k in before if k not in after)
    if changed or removed:
        raise Rejected(f"existing top-level dependencies changed: {', '.join(changed + removed)[:200]}")
    added = {k: v for k, v in after.items() if k not in before}
    want = {_norm(eco, s.name): s for s in specs}
    got = {_norm(eco, _bare(eco, k)): v for k, v in added.items()}
    extra = sorted(set(got) - set(want))
    if extra:
        raise Rejected(f"unrequested top-level dependencies appeared: {', '.join(extra)[:200]}")
    missing = sorted(set(want) - set(got))
    if missing:
        raise Rejected(f"requested packages not added: {', '.join(missing)[:200]}")
    pinned = {}
    for n, s in want.items():
        v = _exact(eco, got[n])
        if not v:
            raise Rejected(f"{s.name} is not pinned to an exact version ({got[n][:40]!r})")
        if s.version and v != s.version:
            raise Rejected(f"{s.name} pinned to {v}, not the requested {s.version}")
        pinned[s.name] = v
    return pinned


# --------------------------------------------------------------------------------------------
# Tool steps
# --------------------------------------------------------------------------------------------

def tool_env(eco: str, home: str) -> Dict[str, str]:
    """Minimal environment: PATH, HOME (the tool's default cache), locale, registry pinned."""
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": home, "LANG": "C.UTF-8"}
    if eco == "npm":
        env.update(npm_config_registry=NPM_REGISTRY, npm_config_ignore_scripts="true",
                   npm_config_audit="false", npm_config_fund="false", npm_config_update_notifier="false")
    elif eco in ("pip", "uv"):
        env.update(PIP_CONFIG_FILE=os.devnull, PIP_INDEX_URL=PYPI_INDEX, PIP_DISABLE_PIP_VERSION_CHECK="1",
                   UV_NO_CONFIG="1", UV_DEFAULT_INDEX=PYPI_INDEX)
    else:
        env.update(CARGO_REGISTRIES_CRATES_IO_PROTOCOL="sparse", CARGO_TERM_COLOR="never")
    return env


def _check(rc: int, out: str, what: str) -> str:
    if SCRIPT_RE.search(out or ""):
        raise Rejected(f"{what}: an install/build script ran or was attempted")
    if rc != 0:
        raise Rejected(f"{what} failed (rc={rc}): {_short(out)}")
    return out


def pip_resolve(run: Run, specs: List[Spec], wt: str, env: Dict[str, str], python: str) -> Dict[str, dict]:
    """{normalized name: {version, license}} from pip's dry-run report (wheels only: no build)."""
    fd, rep = tempfile.mkstemp(prefix="deps-report-", suffix=".json")
    os.close(fd)
    try:
        argv = [python, "-m", "pip", "install", "--dry-run", "--quiet", "--no-deps", "--ignore-installed",
                "--only-binary=:all:", "--report", rep] + [f"{s.name}=={s.version}" if s.version else s.name
                                                         for s in specs]
        _check(*run(argv, wt, env, TIMEOUT_S), what="pip resolve")
        try:
            data = json.load(open(rep, encoding="utf-8"))
        except (OSError, ValueError):
            raise Rejected("pip resolve wrote no readable report")
    finally:
        try:
            os.unlink(rep)
        except OSError:
            pass
    out = {}
    for item in data.get("install") or []:
        md = item.get("metadata") or {}
        if md.get("name") and md.get("version"):
            out[_norm("pip", md["name"])] = {
                "version": str(md["version"]),
                "license": md.get("license_expression") or (md.get("license") or "")[:80] or None}
    for s in specs:
        if _norm("pip", s.name) not in out:
            raise Rejected(f"pip resolve did not return {s.name}")
    return out


def _cargo_latest(run: Run, name: str, wt: str, env: Dict[str, str]) -> str:
    rc, out = run(["cargo", "search", "--limit", "1", "--", name], wt, env, 120)
    m = re.search(rf'^{re.escape(name)}\s*=\s*"([^"]+)"', out or "", re.M)
    if rc != 0 or not m or not VERSION_RE.fullmatch(m.group(1)):
        raise Rejected(f"cargo search found no version for {name}")
    return m.group(1)


def install(run: Run, eco: str, specs: List[Spec], wt: str, env: Dict[str, str], python: str) -> Dict[str, dict]:
    """Run the tool; returns per-package facts already known (license from pip metadata)."""
    facts: Dict[str, dict] = {}
    if eco == "npm":
        argv = ["npm", "install", "--save-exact", "--ignore-scripts", "--no-audit", "--no-fund", "--"]
        _check(*run(argv + [str(s) for s in specs], wt, env, TIMEOUT_S), what="npm install")
        return facts
    if eco in ("pip", "uv"):
        res = pip_resolve(run, specs, wt, env, python)
        pins = []
        for s in specs:
            f = res[_norm("pip", s.name)]
            facts[s.name] = {"license": f["license"]}
            pins.append(f"{s.name}=={f['version']}")
        if eco == "pip":
            path = os.path.join(wt, MANIFEST["pip"])
            text = open(path, encoding="utf-8").read() if os.path.exists(path) else ""
            with open(path, "a", encoding="utf-8") as f:
                f.write(("" if not text or text.endswith("\n") else "\n") + "\n".join(pins) + "\n")
            return facts
        _check(*run(["uv", "add", "--no-sync", "--no-build", "--"] + pins, wt, env, TIMEOUT_S), what="uv add")
        return facts
    pins = [f"{s.name}@={s.version or _cargo_latest(run, s.name, wt, env)}" for s in specs]
    _check(*run(["cargo", "add", "--"] + pins, wt, env, TIMEOUT_S), what="cargo add")
    return facts


def package_facts(run: Run, eco: str, name: str, version: str, wt: str, env: Dict[str, str]) -> dict:
    """License and unpacked size (bytes) of one new package; None where the registry does not say."""
    if eco == "npm":
        rc, out = run(["npm", "view", "--json", "--", f"{name}@{version}", "license", "dist.unpackedSize"],
                      wt, env, 120)
        try:
            d = json.loads(out) if rc == 0 else {}
        except ValueError:
            d = {}
        size = d.get("dist.unpackedSize") if isinstance(d, dict) else None
        lic = d.get("license") if isinstance(d, dict) else None
        return {"license": str(lic)[:80] if lic else None, "unpacked_size": size if isinstance(size, int) else None}
    if eco == "cargo":
        rc, out = run(["cargo", "info", "--", f"{name}@{version}"], wt, env, 120)
        m = re.search(r"^license:\s*(.+)$", out or "", re.M) if rc == 0 else None
        return {"license": m.group(1).strip()[:80] if m else None, "unpacked_size": None}
    return {"license": None, "unpacked_size": None}


# --------------------------------------------------------------------------------------------
# Push (same guards and outage handling as the job)
# --------------------------------------------------------------------------------------------

def push(run: Run, wt: str, card: str, gh_slug: str, jobs_dir: str, report=None) -> str:
    """'pushed', or 'pending (GitHub unavailable: <kind>)'.  Raise Rejected on any other failure."""
    from factory.publish import github
    rc, out = run(["gh", "api", f"repos/{gh_slug}", "--jq", ".visibility"], wt, None, 60)
    vis = out.strip() if rc == 0 else ""
    if not vis:
        kind = github.classify(out)
        if kind:
            github.note_outage(jobs_dir, kind, out, "deps-install:visibility", report=report)
            return f"pending (GitHub unavailable: {kind})"
        raise Rejected(f"could not read {gh_slug} visibility: {_short(out)}")
    if vis != "private":
        raise Rejected(f"repo {gh_slug} visibility is {vis!r}, not private; not pushing")
    rc, url = _git(run, wt, "remote", "get-url", "origin")
    u = url.strip()
    if rc != 0 or not (u.endswith(f"/{gh_slug}") or u.endswith(f"/{gh_slug}.git")
                       or u.endswith(f":{gh_slug}") or u.endswith(f":{gh_slug}.git")):
        raise Rejected(f"origin remote is not {gh_slug}; not pushing")
    b = f"card/{card}"
    rc, out = _git(run, wt, "push", "-q", "origin", f"{b}:refs/heads/{b}")
    if rc == 0:
        github.note_up(jobs_dir, report=report)
        return "pushed"
    kind = github.classify(out)
    if kind:
        github.note_outage(jobs_dir, kind, out, "deps-install:push", report=report)
        return f"pending (GitHub unavailable: {kind})"
    raise Rejected(f"git push of {b} failed: {_short(out)}")


# --------------------------------------------------------------------------------------------
# The step
# --------------------------------------------------------------------------------------------

@dataclass
class Ctx:
    tasks_dir: str
    jobs_dir: str
    targets_config: str
    home: str = field(default_factory=lambda: os.path.expanduser("~"))
    python: str = "python3"
    run: Run = _real_run
    report: Optional[Callable[[str, str, str], None]] = None


def record(jobs_dir: str, card: str, entry: dict) -> str:
    path = os.path.join(jobs_dir, f"{card}.deps.json")
    try:
        data = json.load(open(path, encoding="utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("installs"), list):
            data = {"card": card, "installs": []}
    except (OSError, ValueError):
        data = {"card": card, "installs": []}
    data["installs"].append(entry)
    os.makedirs(jobs_dir, exist_ok=True)
    tmp = path + ".part"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1, sort_keys=True)
        f.write("\n")
    os.replace(tmp, path)
    return path


def apply(r: dict, ctx: Ctx) -> str:
    """Run the step for a validated request.  Returns the result message; raises Rejected."""
    err = validate(r)
    if err:
        raise Rejected(err)
    card, eco = r["card"], r["ecosystem"]
    specs = [parse_spec(eco, p) for p in r["packages"]]
    try:
        body = open(os.path.join(ctx.tasks_dir, f"{card}.md"), encoding="utf-8").read()
    except OSError:
        raise Rejected(f"unknown card {card!r}")
    run = ctx.run
    where = resolve_where(card, body, ctx.targets_config)
    made = ensure_worktree(run, where, card)
    wt = where.worktree
    if _status(run, wt):
        raise Rejected("card worktree has uncommitted changes; commit or discard them first")
    if not os.path.isfile(os.path.join(wt, MANIFEST[eco])) and eco != "pip":
        raise Rejected(f"no {MANIFEST[eco]} at the worktree root")
    why = config_refusal(eco, wt)
    if why:
        raise Rejected(f"refused: {why}")
    head = _head(run, wt)
    before = top_level(eco, wt)
    env = tool_env(eco, ctx.home)
    try:
        facts = install(run, eco, specs, wt, env, ctx.python)
        if _head(run, wt) != head:
            raise Rejected("the tool moved HEAD")
        allowed = {MANIFEST[eco], *LOCKFILES[eco]}
        changed = _status(run, wt)
        stray = sorted(p for p in changed if p not in allowed)
        if stray:
            raise Rejected(f"files other than the manifest and lockfile changed: {', '.join(stray)[:200]}")
        if MANIFEST[eco] not in changed:
            raise Rejected(f"{MANIFEST[eco]} did not change")
        pinned = check_entries(eco, before, top_level(eco, wt), specs)
        names = " ".join(f"{n}@{v}" for n, v in pinned.items())
        rc, out = _git(run, wt, "add", "--", *sorted(changed))
        if rc != 0:
            raise Rejected(f"git add failed: {_short(out)}")
        rc, out = _git(run, wt, "commit", "-q", "-m", f"Add {names} dependency (networked step)")
        if rc != 0:
            raise Rejected(f"git commit failed: {_short(out)}")
        sha = _head(run, wt)
    except Rejected:
        restore(run, wt, head)
        raise
    except Exception as e:
        restore(run, wt, head)
        raise Rejected(f"{type(e).__name__}: {_short(str(e))}")
    pkgs = []
    for n, v in pinned.items():
        f = package_facts(run, eco, n, v, wt, env)
        if not f.get("license") and facts.get(n, {}).get("license"):
            f["license"] = facts[n]["license"]
        pkgs.append({"name": n, "version": v, **f})
    try:
        pushed = push(run, wt, card, where.gh, ctx.jobs_dir, report=ctx.report)
    except Rejected as e:
        restore(run, wt, head)  # undo the local commit: a re-filed request starts clean
        raise Rejected(f"{e}; commit undone")
    entry = {"id": r.get("id"), "ts": time.strftime("%F %T %Z"), "ecosystem": eco, "packages": pkgs,
             "commit": sha, "branch": f"card/{card}", "push": pushed, "approved_by": r["approved_by"],
             "from": r.get("from"), "note": r.get("note")}
    path = record(ctx.jobs_dir, card, entry)
    facts_s = "; ".join(f"{p['name']}@{p['version']} license={p['license'] or 'unknown'} "
                        f"unpacked_size={p['unpacked_size'] if p['unpacked_size'] is not None else 'unknown'}"
                        for p in pkgs)
    msg = (f"added {names} to card/{card} ({eco}) commit {sha[:12]}, push {pushed}; {facts_s}; "
           f"record {path}")
    return f"{made}; {msg}" if made else msg
