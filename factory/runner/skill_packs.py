"""Factory skills for prompts (docs/design/skills-hub-and-spoke.md).

The factory uses its own small skills, kept in a separate repository and pinned by
``config/factory-skills.lock``; ``ops/install.sh`` fetches that release into ``~/.hermes/skills-factory``
(Agent Skills format: one directory per skill, ``SKILL.md`` with frontmatter). They reach the agents as injected text, because Hermes builder
rounds have no skills tool and ``claude -p`` review runs are read-only:

* **full set** (``full_set: on``, the default; factory-171): every installed builder skill (hub and all spokes)
  goes into every builder prompt and every installed reviewer skill into every review prompt, for any target
  repo; no chooser call. Each record gets ``expected`` and a ``check`` (``ok``, ``missing``, ``reason``);
  ``skill_packs check`` prints it and exits 1 when the expected set was not loaded (skills off, not installed,
  dropped over a ceiling, or the local-factory rules missing). With ``full_set: off`` the chooser below applies.
* **hub** (``factory-hub``): always in every builder prompt.
* **spokes** (``factory-ui-web``, ``-mobile``, ``-security-build``, ``-python``, ``-rust``, ``-ops``,
  ``-debugging``): Hermes (the local model) picks at most ``max_spokes`` per card. Its answer is parsed
  and validated; a missing, unusable or over-budget answer falls back to deterministic rules
  (keywords and file patterns from each skill's frontmatter). The choice and reasons are written to
  ``<jobs>/<card>.r<N>.skills.json``. Paths the card names (and, on fix rounds, the previous round's diff)
  also pick spokes through ``PATH_TABLE``, appended with the reason ``touched path <glob>``.
* **reviewer skills** (``factory-review-core``, ``-diff-security``, ``-ui-review``): always attached to
  the Claude review prompt (ui-review only for UI diffs); never offered to the local model.

Local builders get each skill's ``SKILL.md`` body (condensed); Claude builders also get its
``references/claude.md``. Token ceilings (config/skill-packs.yaml) are enforced here and in tests.
``FACTORY_SKILL_PACKS=off`` switches everything off. Nothing here may fail a round: the CLI prints
an empty block and exits 0 on any error.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

REPO_ROOT = Path(__file__).resolve().parents[2]
CONFIG_REL = Path("config") / "skill-packs.yaml"
INSTALLED_REL = Path(".hermes") / "skills-factory"
HUB = "factory-hub"
CHARS_PER_TOKEN = 3.6  # conservative; the Qwen tokenizer measures ~4.2 chars/token on these files
SPOKE_ORDER = ["factory-security-build", "factory-ops", "factory-ui-web", "factory-mobile",
               "factory-rust", "factory-python", "factory-debugging"]
FIX_ROUND_SPOKE = "factory-debugging"

DEFAULTS: Dict[str, Any] = {
    "skill_packs": "on",            # on | off
    "chooser": "hermes",            # hermes | rules
    "chooser_timeout_sec": 30,
    "full_set": "on",               # on = every installed skill for the role, each round (no chooser); off = hub + chosen spokes
    "max_spokes": 2,
    "hub_max_tokens": 450,
    "spoke_max_tokens": 900,
    "builder_max_tokens": 7000,     # local builder: hub + every spoke (full set)
    "claude_builder_max_tokens": 16000,
    "reviewer_max_tokens": 8000,
    "context_share": 0.12,          # never more than this share of the served window
    "skills": {},                   # skill name -> on|off (missing = on)
}

PATH_RE = re.compile(r"(?<![\w/.-])((?:[\w.-]+/)+[\w.-]+\.[A-Za-z0-9]{1,6}|[\w-]+\.(?:py|sh|md|ya?ml|json|toml|html|css|js|tsx?|jsx|rs))\b")


class ChoiceError(ValueError):
    """The chooser's answer cannot be used (reason in the message)."""


@dataclass
class Skill:
    name: str
    dir: str
    kind: str                 # hub | spoke | reviewer
    description: str
    license: str = ""
    version: str = ""
    sources: str = ""
    keywords: str = ""
    files: str = ""
    has_claude_ref: bool = False
    meta: Dict[str, str] = field(default_factory=dict)


# --- config / locations ---------------------------------------------------------------------------------

def _onoff(v: Any) -> str:
    """YAML 1.1 reads bare on/off as booleans."""
    if isinstance(v, bool):
        return "on" if v else "off"
    return str(v).strip().lower()


def load_config(repo: Optional[Path] = None, home: Optional[Path] = None, env: Optional[dict] = None) -> Dict[str, Any]:
    env = os.environ if env is None else env
    h = Path(home) if home is not None else Path(env.get("HOME") or Path.home())
    cands: List[Path] = []
    if env.get("FACTORY_SKILL_PACKS_CONFIG"):
        cands.append(Path(env["FACTORY_SKILL_PACKS_CONFIG"]))
    cands += [h / ".hermes" / "config" / "skill-packs.yaml", Path(repo or REPO_ROOT) / CONFIG_REL]
    cfg = dict(DEFAULTS)
    cfg["skills"] = {}
    for p in cands:
        if not p.is_file():
            continue
        try:
            import yaml
            data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        except Exception:  # noqa: BLE001 — unreadable config => defaults
            data = {}
        for k, v in (data.items() if isinstance(data, dict) else []):
            if k == "skills" and isinstance(v, dict):
                cfg["skills"] = {str(a): _onoff(b) for a, b in v.items()}
            elif k in DEFAULTS:
                cfg[k] = v
        break
    if _onoff(env.get("FACTORY_SKILL_PACKS", "")) == "off":
        cfg["skill_packs"] = "off"
    if env.get("FACTORY_SKILL_PACKS_CHOOSER"):
        cfg["chooser"] = env["FACTORY_SKILL_PACKS_CHOOSER"]
    if env.get("FACTORY_SKILL_FULL_SET"):
        cfg["full_set"] = env["FACTORY_SKILL_FULL_SET"]
    cfg["skill_packs"] = _onoff(cfg["skill_packs"])
    cfg["full_set"] = _onoff(cfg["full_set"])
    cfg["chooser"] = str(cfg["chooser"]).lower()
    return cfg


def skills_root(repo: Optional[Path] = None, home: Optional[Path] = None, env: Optional[dict] = None) -> Optional[Path]:
    env = os.environ if env is None else env
    h = Path(home) if home is not None else Path(env.get("HOME") or Path.home())
    cands: List[Path] = []
    if env.get("FACTORY_SKILLS_DIR"):
        cands.append(Path(env["FACTORY_SKILLS_DIR"]))
    cands.append(h / INSTALLED_REL)  # the pinned release installed by ops/install.sh; no copy lives in this repo
    for c in cands:
        if (c / HUB / "SKILL.md").is_file():
            return c
    return None


def split_frontmatter(text: str) -> Tuple[Dict[str, Any], str]:
    if not text.startswith("---"):
        return {}, text.strip()
    end = text.find("\n---", 3)
    if end < 0:
        return {}, text.strip()
    import yaml
    meta = yaml.safe_load(text[3:end]) or {}
    return (meta if isinstance(meta, dict) else {}), text[end + 4:].strip()


def load_catalog(root: Path, cfg: Optional[Dict[str, Any]] = None) -> List[Skill]:
    cfg = cfg or DEFAULTS
    off = {k for k, v in (cfg.get("skills") or {}).items() if v == "off"}
    out: List[Skill] = []
    for d in sorted(Path(root).iterdir()):
        md = d / "SKILL.md"
        if not md.is_file() or d.name in off:
            continue
        try:
            meta, _ = split_frontmatter(md.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        m = {str(k): str(v) for k, v in (meta.get("metadata") or {}).items()}
        out.append(Skill(name=str(meta.get("name") or d.name), dir=d.name, kind=m.get("kind", "spoke"),
                         description=str(meta.get("description", "")), license=str(meta.get("license", "")),
                         version=m.get("version", ""), sources=m.get("sources", ""),
                         keywords=m.get("trigger-keywords", ""), files=m.get("trigger-files", ""),
                         has_claude_ref=(d / "references" / "claude.md").is_file(), meta=m))
    return out


def tokens(text: str) -> int:
    return int(len(text) / CHARS_PER_TOKEN) + 1


def skill_text(root: Path, s: Skill, claude: bool = False) -> str:
    _, body = split_frontmatter((Path(root) / s.dir / "SKILL.md").read_text(encoding="utf-8"))
    out = f"### {s.name}\n\n{body}\n"
    if claude and s.has_claude_ref:
        out += "\n" + (Path(root) / s.dir / "references" / "claude.md").read_text(encoding="utf-8").strip() + "\n"
    return out


# --- card signals -----------------------------------------------------------------------------------------

def signal_text(task: str) -> str:
    """The part of a card that says what to build: its Goal and Scope sections (else the text without
    the boilerplate header lines), so words like 'token' in standing rules do not trigger spokes."""
    secs = re.findall(r"(?:^|\n)## (?:Goal|Scope)[^\n]*\n(.*?)(?=\n## |\Z)", task or "", flags=re.S)
    if secs:
        return "\n".join(secs)[:4000]
    lines = [ln for ln in (task or "").splitlines() if not re.match(r"^(Repo:|Engine:|Depends:|Base:|\$0|Never )", ln)]
    return "\n".join(lines)[:4000]


def files_from_text(text: str) -> List[str]:
    seen: List[str] = []
    for m in PATH_RE.finditer(text or ""):
        if m.group(1) not in seen:
            seen.append(m.group(1))
    return seen[:60]


def files_from_git(worktree: str, base: str) -> List[str]:
    try:
        r = subprocess.run(["git", "-C", worktree, "diff", "--name-only", f"{base}...HEAD"],
                           capture_output=True, text=True, timeout=20)
        return [ln for ln in r.stdout.splitlines() if ln.strip()][:200]
    except Exception:  # noqa: BLE001
        return []


# --- path-picked spokes -------------------------------------------------------------------------------------
# Paths a card names or touches pick spokes deterministically, on top of the token/Hermes choice. First match
# wins; ``X/**`` is a directory prefix, ``*.ext`` and bare names match the file name anywhere. No UI row: the
# repo has no UI directories, and a mapping is not invented for paths that do not exist.
PATH_TABLE: List[Tuple[str, str]] = [
    ("ops/**", "factory-ops"), ("*.sh", "factory-ops"),
    ("controller/**", "factory-rust"), ("rust/**", "factory-rust"), ("*.rs", "factory-rust"),
    ("Cargo.toml", "factory-rust"), ("Cargo.lock", "factory-rust"),
    ("*.py", "factory-python"),
]
PATH_ALIASES = {"rust"}  # the Rust tree lives under controller/; cards still say rust/...
_PUNCT_LEAD = "`'\"(<["
_PUNCT_TRAIL = "`'\".,;:!?)>]"


def extract_paths(text: str, repo: Optional[Path] = None) -> List[str]:
    """Repo paths named in card text, in text order. A path ending in ``/`` or ``/...`` is a directory prefix
    (returned with a trailing ``/``). The first segment must be a real top-level entry of the repo or an alias;
    glob tokens (``*``) and bare names that are not top-level files are rejected. Case-sensitive."""
    root = Path(repo or REPO_ROOT)
    try:
        top = {p.name for p in root.iterdir()}
    except OSError:
        top = set()
    out: List[str] = []
    for tok in (text or "").split():
        t = tok.lstrip(_PUNCT_LEAD).rstrip(_PUNCT_TRAIL)  # `rust/...` -> rust/ (the dots are trailing punctuation)
        is_dir = False
        if t.startswith("./"):
            t = t[2:]
        if t.endswith("/"):
            t, is_dir = t.rstrip("/"), True
        if not t or "*" in t or "?" in t:
            continue
        first = t.split("/", 1)[0]
        if "/" not in t and not is_dir and not (first in top and (root / first).is_file()):
            continue  # bare name: only an existing top-level file counts
        if first not in top and first not in PATH_ALIASES:
            continue
        p = t + "/" if is_dir else t
        if p not in out:
            out.append(p)
    return out


def path_glob(path: str) -> Optional[Tuple[str, str]]:
    """(glob, skill) of the first table row that matches ``path`` (a ``dir/`` prefix matches only ``dir/**``)."""
    is_dir = path.endswith("/")
    p = path.rstrip("/")
    name = p.rsplit("/", 1)[-1]
    for glob, skill in PATH_TABLE:
        if glob.endswith("/**"):
            d = glob[:-3]
            if p == d or p.startswith(d + "/"):
                return glob, skill
        elif is_dir:
            continue
        elif glob.startswith("*."):
            if name.endswith(glob[1:]):
                return glob, skill
        elif name == glob:
            return glob, skill
    return None


def path_picks(paths: Sequence[str]) -> List[Tuple[str, str, str]]:
    """[(skill, glob, path)] in table order; each skill's reason comes from the first path (in the given
    order) that maps to it."""
    first: Dict[str, Tuple[str, str]] = {}
    for p in paths:
        hit = path_glob(p)
        if hit and hit[1] not in first:
            first[hit[1]] = (hit[0], p)
    order: List[str] = []
    for _, skill in PATH_TABLE:
        if skill not in order:
            order.append(skill)
    return [(s, first[s][0], first[s][1]) for s in order if s in first]


def _git(worktree: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", worktree, *args], capture_output=True, text=True, timeout=20)


def fix_round_paths(worktree: Optional[str], base: Optional[str], prior: Optional[Dict[str, Any]]) -> Tuple[List[str], str]:
    """Paths the previous round touched, and where they came from. The head is the previous round's recorded
    ``head_sha`` when its record has one, else the branch head (the job calls this before the engine runs, so
    the branch head is the previous round's last commit). Renames give the old and the new path. On any
    failure the result is empty and the note says the selection is from the spec only."""
    if not worktree or not base:
        return [], "spec only: no prior-round artifact (no worktree/base)"
    recorded = str((prior or {}).get("head_sha") or "")
    where = "prior-round record" if recorded else "branch head"
    try:
        r = _git(worktree, "rev-parse", "--verify", "--quiet", f"{recorded or 'HEAD'}^{{commit}}")
        head = r.stdout.strip()
        if r.returncode != 0 or not head:
            return [], f"spec only: prior-round head SHA cannot be resolved ({where})"
        r = _git(worktree, "diff", "--name-status", "-M", f"{base}...{head}")
        if r.returncode != 0:
            return [], f"spec only: git diff {base}...{head} failed"
    except Exception as e:  # noqa: BLE001
        return [], f"spec only: {type(e).__name__}"
    out: List[str] = []
    for ln in r.stdout.splitlines():
        for p in ln.split("\t")[1:]:
            if p and p not in out:
                out.append(p)
    return out[:200], f"git diff --name-status {base}...{head} ({where})"


def spoke_score(s: Skill, text: str, files: Sequence[str]) -> int:
    score = 0
    if s.keywords:
        try:
            hits = {m.group(0).lower() for m in re.finditer(s.keywords, text, flags=re.I)}
            score += min(3, len(hits))
        except re.error:
            pass
    if s.files:
        try:
            if any(re.search(s.files, f) for f in files):
                score += 2
        except re.error:
            pass
    return score


def rules_choice(task: str, files: Sequence[str], round_num: int, spokes: Sequence[Skill], max_spokes: int) -> List[Tuple[str, str]]:
    text = signal_text(task)
    scored: List[Tuple[int, int, Skill]] = []
    for s in spokes:
        sc = spoke_score(s, text, files)
        if round_num > 1 and s.name == FIX_ROUND_SPOKE:
            sc += 3
        if sc > 0:
            order = SPOKE_ORDER.index(s.name) if s.name in SPOKE_ORDER else len(SPOKE_ORDER)
            scored.append((-sc, order, s))
    scored.sort(key=lambda t: (t[0], t[1]))
    return [(s.name, f"rules: score {-neg}") for neg, _, s in scored[:max_spokes]]


def detect_ui(task: str, files: Sequence[str], spokes: Sequence[Skill]) -> bool:
    ui = next((s for s in spokes if s.name == "factory-ui-web"), None)
    return bool(ui and spoke_score(ui, signal_text(task), files) > 0)


# --- Hermes chooser ---------------------------------------------------------------------------------------

def chooser_prompt(task: str, files: Sequence[str], round_num: int, spokes: Sequence[Skill], max_spokes: int) -> str:
    lines = [f"- {s.name}: {s.description}" for s in spokes]
    return (
        "You choose which short guideline sheets a coding agent gets for ONE software card.\n"
        "A general rules sheet is always added; do not list it.\n"
        f"Pick at most {max_spokes} of the sheets below, only those that clearly apply to this card's task and files. "
        "Pick none if none apply. Prefer fewer.\n\nAvailable sheets:\n" + "\n".join(lines) + "\n\n"
        f"Round: {round_num}\nFiles the card touches (may be empty): {', '.join(files[:40]) or '(none yet)'}\n\n"
        "Card task (truncated):\n" + signal_text(task)[:2500] + "\n\n"
        'Answer with ONLY a JSON object: {"spokes": [{"name": "<sheet name>", "reason": "<one short sentence>"}]}'
    )


def parse_choice(answer: str, spokes: Sequence[Skill], max_spokes: int = 2) -> List[Tuple[str, str]]:
    """Validate the chooser's answer; raises ChoiceError when unusable. Unknown names are dropped (an
    answer that names only unknown spokes is invalid); an explicit empty list is a valid choice."""
    if not isinstance(answer, str) or not answer.strip():
        raise ChoiceError("empty answer")
    text = re.sub(r"<think>.*?</think>", "", answer, flags=re.S | re.I)
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.S)
    cand = fence.group(1) if fence else text
    a, b = cand.find("{"), cand.rfind("}")
    if a < 0 or b <= a:
        raise ChoiceError("no JSON object")
    try:
        data = json.loads(cand[a:b + 1])
    except json.JSONDecodeError as e:
        raise ChoiceError(f"bad JSON: {e.msg}") from e
    items = data.get("spokes") if isinstance(data, dict) else None
    if not isinstance(items, list):
        raise ChoiceError("missing 'spokes' list")
    names = {s.name for s in spokes}
    out: List[Tuple[str, str]] = []
    unknown = 0
    for it in items:
        if isinstance(it, str):
            it = {"name": it}
        if not isinstance(it, dict) or not isinstance(it.get("name"), str):
            unknown += 1
            continue
        n = it["name"].strip()
        n = n if n.startswith("factory-") else f"factory-{n}"
        if n not in names:
            unknown += 1
            continue
        if n not in dict(out):
            out.append((n, str(it.get("reason") or "").strip()[:240] or "chosen by Hermes"))
    if items and not out and unknown:
        raise ChoiceError(f"no valid spoke names ({unknown} unknown)")
    return out[:max_spokes]


def _loopback_chat(base_url: str, model: str, prompt: str, timeout: float) -> str:
    if not re.match(r"^http://(127\.0\.0\.1|localhost|\[::1\]):\d+/", base_url + "/"):
        raise ChoiceError("chooser endpoint must be loopback")
    body = json.dumps({"model": model, "temperature": 0, "max_tokens": 800,
                       "messages": [{"role": "user", "content": prompt}]}).encode()
    req = urllib.request.Request(base_url.rstrip("/") + "/chat/completions", data=body,
                                 headers={"Content-Type": "application/json"})
    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):  # a redirect could leave the machine
            return None
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)  # ignore http_proxy / system proxies
    with opener.open(req, timeout=timeout) as r:
        data = json.loads(r.read().decode("utf-8", "replace"))
    return (data.get("choices") or [{}])[0].get("message", {}).get("content") or ""


def served_model_info(env: Optional[dict] = None) -> Tuple[str, int]:
    try:
        from factory.model import served
        sm = served.resolve_served_model(env=env)
        return sm.model_id, int(sm.context_length)
    except Exception:  # noqa: BLE001
        return "", 65536


# --- rendering --------------------------------------------------------------------------------------------

def block(text: str, source: str, card: str, round_num: int, role: str) -> str:
    if not text.strip():
        return ""
    who = "builder" if role == "builder" else "reviewer"
    return (f"## Factory skills for this {who} round (chosen by {source}; record: {card}.r{round_num}.skills.json)\n"
            "Standing guidance. Apply what is relevant; the card spec and the repo's own rules win on any conflict.\n\n"
            + text.strip() + "\n")


def _ceiling(cfg: Dict[str, Any], key: str, context_tokens: int, local: bool = True) -> int:
    """The configured ceiling; a local model's builder prompt is also capped at ``context_share`` of its served
    window. A Claude builder has its own large window, so only the configured ceiling applies to it."""
    if not local:
        return int(cfg[key])
    return max(500, min(int(cfg[key]), int(context_tokens * float(cfg["context_share"]))))


def render(root: Path, skills: Sequence[Skill], order: Sequence[Tuple[str, str]], ceiling: int,
           claude: bool) -> Tuple[str, List[Dict[str, Any]], List[Dict[str, Any]]]:
    """(text, used, dropped). The hub (first) is never dropped; a spoke that would push the total over
    the ceiling is dropped whole, never truncated."""
    have = {s.name: s for s in skills}
    parts: List[str] = []
    used: List[Dict[str, Any]] = []
    dropped: List[Dict[str, Any]] = []
    total = 0
    for name, why in order:
        s = have.get(name)
        if s is None:
            continue
        t = skill_text(root, s, claude=claude)
        n = tokens(t)
        if total + n > ceiling and s.kind != "hub":
            dropped.append({"name": name, "tokens": n, "why": "over budget"})
            continue
        parts.append(t)
        total += n
        used.append({"name": name, "reason": why, "tokens": n})
    return "\n".join(parts), used, dropped


# --- loaded-set check (factory-171) ---------------------------------------------------------------------------

LOCAL_FACTORY = "local-factory"   # the standing-rules skill factory-job.sh adds through factory_skill_prompt
FULL_SET_REASON = "full installed set"


def full_order(skills: Sequence[Skill]) -> List[str]:
    """Spoke names in SPOKE_ORDER, then any other installed spoke by name."""
    rank = {n: i for i, n in enumerate(SPOKE_ORDER)}
    return [s.name for s in sorted(skills, key=lambda s: (rank.get(s.name, len(SPOKE_ORDER)), s.name))]


def loaded_check(rec: Dict[str, Any]) -> Dict[str, Any]:
    """Did the round really load the expected set? ``expected`` is the full installed set for the role
    (plus local-factory for a builder when the job asked for it); ``loaded`` is what went into the prompt."""
    loaded = [u["name"] for u in rec.get("skills", [])] + list(rec.get("extra_loaded", []))
    expected = list(rec.get("expected", []))
    missing = [n for n in expected if n not in loaded]
    out: Dict[str, Any] = {"expected": expected, "loaded": loaded, "missing": missing}
    if rec.get("source") == "off":
        out.update(ok=False, reason="skill packs are off: no factory skills were loaded")
    elif rec.get("source") == "unavailable":
        out.update(ok=False, reason="no installed factory skills found: none were loaded")
    elif not expected:
        out.update(ok=False, reason="no expected skill set")
    elif missing:
        dropped = {d["name"]: d.get("why", "") for d in rec.get("dropped", [])}
        why = ", ".join(f"{n} ({dropped[n]})" if n in dropped else n for n in missing)
        out.update(ok=False, reason=f"missing {len(missing)} of {len(expected)}: {why}")
    else:
        out.update(ok=True, reason=f"all {len(expected)} expected skills loaded")
    return out


def check_line(role: str, chk: Dict[str, Any]) -> str:
    if chk.get("ok"):
        return f"skills check ok ({role}): {chk['reason']}: {', '.join(chk['loaded'])}"
    return f"skills check FAILED ({role}): {chk.get('reason', 'no record')}; loaded: {', '.join(chk.get('loaded') or []) or 'none'}"


def _finish(rec: Dict[str, Any]) -> Dict[str, Any]:
    rec["check"] = loaded_check(rec)
    return rec


# --- orchestration ----------------------------------------------------------------------------------------

def choose_builder(*, card: str, round_num: int, task: str, files: Sequence[str], engine: str = "hermes",
                   repo: Optional[Path] = None, home: Optional[Path] = None, env: Optional[dict] = None,
                   call_model: Optional[Callable[[str], str]] = None,
                   model_info: Optional[Callable[[], Tuple[str, int]]] = None,
                   prior: Optional[Dict[str, Any]] = None, diff_paths: Sequence[str] = (),
                   path_note: str = "", local_factory_loaded: Optional[bool] = None) -> Dict[str, Any]:
    """``local_factory_loaded``: None = not tracked here; True/False = the job did/did not add the local-factory
    standing rules, which then count in the expected set."""
    env = os.environ if env is None else env
    cfg = load_config(repo, home, env)
    rec: Dict[str, Any] = {"card": card, "round": round_num, "role": "builder", "engine": engine, "files": list(files)[:60]}
    lf_expected = [LOCAL_FACTORY] if local_factory_loaded is not None else []
    rec["extra_loaded"] = [LOCAL_FACTORY] if local_factory_loaded else []
    if cfg["skill_packs"] == "off":
        rec.update(source="off", skills=[], block="", expected=lf_expected)
        return _finish(rec)
    root = skills_root(repo, home, env)
    if root is None:
        rec.update(source="unavailable", note="no skills directory found", skills=[], block="", expected=lf_expected)
        return _finish(rec)
    catalog = load_catalog(root, cfg)
    spokes = [s for s in catalog if s.kind == "spoke"]
    hub = [s for s in catalog if s.kind == "hub"]
    model_id, ctx = (model_info or (lambda: served_model_info(env)))()
    is_claude = engine == "claude"
    ceiling = _ceiling(cfg, "claude_builder_max_tokens" if is_claude else "builder_max_tokens", ctx, local=not is_claude)
    max_spokes = int(cfg["max_spokes"])
    rec.update(ui=detect_ui(task, files, spokes), ceiling_tokens=ceiling, context_tokens=ctx, chooser=cfg["chooser"],
               expected=[s.name for s in hub] + full_order(spokes) + lf_expected, full_set=cfg["full_set"])
    if cfg["full_set"] == "on":
        # factory-171: every installed builder skill, every round, for every target; no chooser call.
        order = [(s.name, "always on") for s in hub] + [(n, FULL_SET_REASON) for n in full_order(spokes)]
        body, used, dropped = render(root, catalog, order, ceiling, claude=is_claude)
        rec.update(source="full set", skills=used, dropped=dropped, tokens=sum(u["tokens"] for u in used),
                   block=block(body, "full set", card, round_num, "builder"))
        return _finish(rec)
    chosen: Optional[List[Tuple[str, str]]] = None
    source = "rules"
    if prior is not None:
        kept = [(u["name"], u.get("reason", "")) for u in prior.get("skills", []) if u["name"] != HUB and u["name"] != FIX_ROUND_SPOKE]
        chosen = (kept[:1] + [(FIX_ROUND_SPOKE, "fix round: root cause before patching")]) if round_num > 1 else kept
        chosen = chosen[:max_spokes]
        source = f"{prior.get('source', 'rules')} (reused)"
        rec["reused_from_round"] = prior.get("round", round_num - 1)
    elif cfg["chooser"] == "hermes":
        try:
            prompt = chooser_prompt(task, files, round_num, spokes, max_spokes)
            call = call_model or (lambda p: _loopback_chat("http://127.0.0.1:8000/v1", model_id, p, float(cfg["chooser_timeout_sec"])))
            picked = parse_choice(call(prompt), spokes, max_spokes)
            _, _, dropped_try = render(root, catalog, [(s.name, "") for s in hub] + picked, ceiling, claude=is_claude)
            if dropped_try:
                raise ChoiceError("over the token ceiling: " + ", ".join(d["name"] for d in dropped_try))
            chosen, source = picked, "hermes"
            rec["model"] = model_id
        except Exception as e:  # noqa: BLE001 - any chooser failure must fall back to the rules, never lose the hub
            rec["fallback_reason"] = f"{type(e).__name__}: {e}"[:300]
    if chosen is None:
        chosen = rules_choice(task, files, round_num, spokes, max_spokes)
        source = "rules" if cfg["chooser"] != "hermes" else "rules (fallback)"
    order = [(s.name, "always on") for s in hub] + chosen
    # Path-picked spokes: appended after today's choice, in table order, when not already chosen. The drop rule is
    # unchanged (whole skills, in order, while over the ceiling); a dropped path pick records its triggering path.
    names = {s.name for s in spokes}
    picks = [p for p in path_picks(extract_paths(signal_text(task), repo) + list(diff_paths))
             if p[0] in names and p[0] not in dict(order)]
    order += [(s, f"touched path {g}") for s, g, _ in picks]
    if path_note:
        rec["path_source"] = path_note
    body, used, dropped = render(root, catalog, order, ceiling, claude=is_claude)
    hits = {s: (g, p) for s, g, p in picks}
    for d in dropped:
        if d["name"] in hits:
            d["glob"], d["path"] = hits[d["name"]]
    rec.update(source=source, skills=used, dropped=dropped, tokens=sum(u["tokens"] for u in used),
               block=block(body, source, card, round_num, "builder"))
    return _finish(rec)


def reviewer_selection(*, card: str, round_num: int, task: str, files: Sequence[str], builder_rec: Optional[Dict[str, Any]],
                       repo: Optional[Path] = None, home: Optional[Path] = None, env: Optional[dict] = None) -> Dict[str, Any]:
    env = os.environ if env is None else env
    cfg = load_config(repo, home, env)
    rec: Dict[str, Any] = {"role": "reviewer", "card": card, "round": round_num}
    if cfg["skill_packs"] == "off":
        rec.update(source="off", skills=[], block="", expected=[])
        return _finish(rec)
    root = skills_root(repo, home, env)
    if root is None:
        rec.update(source="unavailable", skills=[], block="", expected=[])
        return _finish(rec)
    catalog = load_catalog(root, cfg)
    spokes = [s for s in catalog if s.kind == "spoke"]
    reviewers = [s for s in catalog if s.kind == "reviewer"]
    ui = detect_ui(task, files, spokes) or bool((builder_rec or {}).get("ui"))
    core = ["factory-review-core", "factory-diff-security"]
    if cfg["full_set"] == "on":
        # factory-171: every installed reviewer skill, UI diff or not.
        want = [n for n in core if n in {s.name for s in reviewers}] + sorted(s.name for s in reviewers if s.name not in core)
        source = "full set"
    else:
        want = core + (["factory-ui-review"] if ui else [])
        source = "rules (reviewer skills always attached)"
    order = [(n, "reviewer skill: always attached for the Claude reviewer" if n != "factory-ui-review"
              else ("UI diff" if ui else FULL_SET_REASON)) for n in want]
    ceiling = int(cfg["reviewer_max_tokens"])
    body, used, dropped = render(root, reviewers, order, ceiling, claude=True)
    rec.update(ui=ui, source=source, skills=used, dropped=dropped, full_set=cfg["full_set"],
               expected=[n for n in core if n in {s.name for s in reviewers}]
               + sorted(s.name for s in reviewers if s.name not in core),
               ceiling_tokens=ceiling, tokens=sum(u["tokens"] for u in used),
               block=block(body, "full set" if source == "full set" else "rules", card, round_num, "reviewer"))
    return _finish(rec)


def write_record(jobs_dir: Path, card: str, round_num: int, rec: Dict[str, Any], key: str) -> Path:
    path = Path(jobs_dir) / f"{card}.r{round_num}.skills.json"
    cur: Dict[str, Any] = {}
    if path.is_file():
        try:
            cur = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            cur = {}
    cur["card"], cur["round"] = card, round_num
    cur[key] = {k: v for k, v in rec.items() if k != "block"}
    path.write_text(json.dumps(cur, indent=1) + "\n", encoding="utf-8")
    return path


def read_record(jobs_dir: Path, card: str, round_num: int, key: str) -> Optional[Dict[str, Any]]:
    try:
        return json.loads((Path(jobs_dir) / f"{card}.r{round_num}.skills.json").read_text(encoding="utf-8")).get(key)
    except (OSError, ValueError):
        return None


def main(argv: Optional[Sequence[str]] = None) -> int:
    p = argparse.ArgumentParser(description="Print the factory-skills prompt block for a card round, or check "
                                            "that a round's record loaded the expected set (check: exit 1 if not)")
    p.add_argument("role", choices=["builder", "reviewer", "check"])
    p.add_argument("--card", required=True)
    p.add_argument("--round", type=int, required=True)
    p.add_argument("--task-file", default=None, help="the card (builder, reviewer)")
    p.add_argument("--jobs-dir", required=True)
    p.add_argument("--repo", default=None)
    p.add_argument("--worktree", default=None)
    p.add_argument("--base", default=None, help="git base for the diff file list (reviewer)")
    p.add_argument("--engine", default="hermes")
    p.add_argument("--local-factory", choices=["yes", "no", "auto"], default="auto",
                   help="builder: whether the job's prompt carries the local-factory rules (auto = look it up)")
    p.add_argument("--of", choices=["builder", "reviewer"], default="builder", help="check: which record to check")
    a = p.parse_args(argv)
    if a.role == "check":
        rec = read_record(Path(a.jobs_dir), a.card, a.round, a.of)
        chk = (rec or {}).get("check") or {"ok": False, "reason": f"no {a.of} skills record for this round"}
        print(check_line(a.of, chk))
        return 0 if chk.get("ok") else 1
    try:
        repo = Path(a.repo) if a.repo else None
        task = Path(a.task_file).read_text(encoding="utf-8", errors="replace")
        files = files_from_text(signal_text(task))
        if a.role == "reviewer" and a.worktree and a.base:
            files = sorted(set(files_from_git(a.worktree, a.base)) | set(files))
        if a.role == "builder":
            prior = read_record(Path(a.jobs_dir), a.card, a.round - 1, "builder") if a.round > 1 else None
            diff, note = fix_round_paths(a.worktree, a.base, prior) if a.round > 1 else ([], "")
            if prior and prior.get("source") in (None, "off", "unavailable"):
                prior = None
            if a.local_factory == "auto":
                from factory.runner import factory_skill_prompt  # the job adds local-factory with this same lookup
                lf = bool(factory_skill_prompt.prompt_block(repo=repo or REPO_ROOT))
            else:
                lf = a.local_factory == "yes"
            rec = choose_builder(card=a.card, round_num=a.round, task=task, files=files, engine=a.engine, repo=repo,
                                 prior=prior, diff_paths=diff, path_note=note, local_factory_loaded=lf)
        else:
            rec = reviewer_selection(card=a.card, round_num=a.round, task=task, files=files, repo=repo,
                                     builder_rec=read_record(Path(a.jobs_dir), a.card, a.round, "builder"))
        write_record(Path(a.jobs_dir), a.card, a.round, rec, a.role)
        sys.stdout.write(rec.get("block", ""))
    except Exception as e:  # noqa: BLE001 — never fail a round over skills
        sys.stderr.write(f"skill_packs: {type(e).__name__}: {e}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
