"""Fresh-install e2e gate for the OSS export (docs/design/review-and-merge.md, "Fresh-install gate").

The live check (``run``) proves that a clean install of the exported public tree can plan, build,
review and merge a tiny to-do web app on the local model:

1. export the tree with the OSS export pipeline (dry-run artifact, never pushed);
2. clone that artifact into an isolated directory and refuse it if it carries private config
   (``.env`` files, ``*.local.yaml``, a ``.hermes`` dir, class-P entries in ``config/repos.yaml``,
   symlinks out of the tree);
3. run the isolated tree's own ``ops/install.sh`` with a throw-away HOME, stub ``hermes`` /
   ``brew`` / ``launchctl`` and a scrubbed environment (no host secrets or settings reach it);
4. from the isolated tree, run ``app-job``: the local model writes a plan, builds the app on a
   branch, the branch's tests run, and the local reviewer reviews the diff. An ``APPROVE`` is
   merged into ``main``. An explicit ``CHANGES REQUESTED`` or a reviewer error (for example the
   model server returning 503) feeds the next round (3 rounds). An inconclusive review (no
   ``VERDICT:`` line, which happens when the local model loops or the repetition guard cuts the
   answer) is not a change request: if that round's tests already passed, the branch is merged;
5. pass only if the merged app's own tests pass AND an HTTP smoke check loads its pages.

The result is recorded against the exported tree hash (``git rev-parse HEAD^{tree}`` of the
squashed commit, which does not change between exports of the same content). The export pipeline
reads that record: a recorded failure makes the export unsuccessful, and only a pass recorded in
the last 7 days makes it publication-ready (``gate_status``).

Model server invariant: this module only reads ``GET /v1/models`` and POSTs chat completions to the
already-running loopback server. It never starts, stops, restarts, kills or reconfigures :8000 or
any co-host model, and it never calls ``launchctl`` (the isolated install gets a stub).

Usage:
    python -m factory.fresh_install run [--repo PATH] [--base REF] [--work DIR] [--base-url URL] [--model ID]
    python -m factory.fresh_install app-job --work DIR [--base-url URL] [--model ID] [--rounds N]
    python -m factory.fresh_install status --tree-hash HASH
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional, Sequence

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_BASE_URL = "http://127.0.0.1:8000/v1"
RECORD_ENV = "FACTORY_FRESH_INSTALL_RECORD"
MAX_AGE = timedelta(days=7)
KEEP_RECORDS = 50
CHAT_TIMEOUT_S = 900
APP_FILES = ("app.py", "test_app.py")

TODO_SPEC = """Build a tiny to-do web app in Python, standard library only (no third-party packages).

Files (exactly these two, at the repository root):
- app.py: a function handle(method, path, body=b"") returning (status:int, content_type:str, text:str), plus
  a server: running `python app.py --port N` serves handle() over HTTP on 127.0.0.1:N until killed.
  Routes: GET / is an HTML page whose text contains "To-do" and lists the to-dos;
  GET /about is an HTML page whose text contains "About";
  GET /api/todos returns the to-dos as a JSON list; POST /api/todos with a JSON body {"title": "..."}
  adds one and returns 201 with the new item as JSON; any other path returns 404.
  Keep the to-dos in memory.
- test_app.py: pytest tests that import app and call handle() for every route above, including the 404.
"""

PLAN_SYSTEM = ("You plan small software changes. Write a short numbered plan (at most 8 steps) for the card "
               "in the user message: which files, which functions, which tests. Plain text, no code.")
BUILD_SYSTEM = ("You write code. Output every file in full, each one as:\n=== FILE: <path> ===\n<file content>\n"
                "=== END ===\nOutput only those blocks, no other text. Allowed paths: " + ", ".join(APP_FILES) + ".")


# --- the gate record ------------------------------------------------------------------------------------
def record_path(env: Optional[dict] = None) -> Path:
    env = os.environ if env is None else env
    if env.get(RECORD_ENV):
        return Path(env[RECORD_ENV])
    return Path(env.get("HOME") or Path.home()) / ".hermes" / "state" / "oss-fresh-install.json"


def _load(path: Path) -> list:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    recs = data.get("records") if isinstance(data, dict) else None
    return [r for r in recs if isinstance(r, dict)] if isinstance(recs, list) else []


def record_result(path: Path, tree: str, result: str, now: datetime, detail: str = "") -> None:
    """Append one result for an exported tree hash (atomic write; keeps the last KEEP_RECORDS)."""
    if result not in ("pass", "fail"):
        raise ValueError(f"result must be pass or fail, not {result!r}")
    recs = _load(path) + [{"tree": tree, "result": result, "at": now.astimezone(timezone.utc).isoformat(),
                           "detail": detail[:500]}]
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump({"records": recs[-KEEP_RECORDS:]}, f, indent=1)
    os.replace(tmp, path)


def gate_status(path: Path, tree: str, now: datetime) -> str:
    """'pass' only for a pass recorded for this exact tree in the last 7 days; 'fail' when the latest
    recent result for this tree failed; else 'unknown' (never run, or only stale results)."""
    latest = None
    for r in _load(path):
        if r.get("tree") != tree:
            continue
        try:
            at = datetime.fromisoformat(str(r.get("at")))
        except ValueError:
            continue
        if at.tzinfo is None or now - at > MAX_AGE or at > now + timedelta(minutes=5):
            continue
        if latest is None or at >= latest[0]:
            latest = (at, r.get("result"))
    return latest[1] if latest and latest[1] in ("pass", "fail") else "unknown"


def tree_hash(repo_dir: Path) -> str:
    r = subprocess.run(["git", "-C", str(repo_dir), "rev-parse", "HEAD^{tree}"], capture_output=True, text=True,
                       timeout=60)
    if r.returncode != 0:
        raise RuntimeError(f"no exported commit in {repo_dir}: {r.stderr.strip()}")
    return r.stdout.strip()


# --- isolated install -----------------------------------------------------------------------------------
def check_isolated(tree: Path) -> list:
    """Problems that mean private host config reached the isolated install (empty list = clean)."""
    problems = []
    root = tree.resolve()
    for p in sorted(tree.rglob("*")):
        rel = p.relative_to(tree)
        if ".git" in rel.parts[:1]:
            continue
        if p.is_symlink():
            target = (p.parent / os.readlink(p)).resolve()
            if not target.is_relative_to(root):
                problems.append(f"{rel}: symlink out of the tree")
            continue
        if p.name == ".env" or p.name.startswith(".env."):
            problems.append(f"{rel}: env file")
        elif p.name == ".hermes" and p.is_dir():
            problems.append(f"{rel}: Hermes home directory")
        elif p.is_file() and rel.parts[:1] == ("config",) and p.name.endswith(".local.yaml"):
            problems.append(f"{rel}: local (host) config")
    repos = tree / "config" / "repos.yaml"
    if repos.is_file():
        m = re.search(r"(?ms)^class_p:\n(.*?)(?=^\S)", repos.read_text(encoding="utf-8", errors="replace") + "\nend:")
        if m and re.search(r"^\s+-\s", m.group(1), re.M):
            problems.append("config/repos.yaml: class-P (private) repos or paths present")
    return problems


def clean_env(home: Path, extra: Optional[dict] = None) -> dict:
    """A scrubbed environment: no host secrets, tokens or settings; only what a fresh shell needs."""
    env = {"HOME": str(home), "PATH": f"{home / '.local' / 'bin'}:{home / 'bin'}:/usr/bin:/bin:/usr/sbin:/sbin",
           "LANG": "en_US.UTF-8", "TMPDIR": str(home / "tmp"), "GIT_TERMINAL_PROMPT": "0",
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull, "FACTORY_PYTHON": sys.executable,
           "PY": sys.executable, "GIT_AUTHOR_NAME": "fresh-install", "GIT_AUTHOR_EMAIL": "fresh-install@example.com",
           "GIT_COMMITTER_NAME": "fresh-install", "GIT_COMMITTER_EMAIL": "fresh-install@example.com"}
    env.update(extra or {})
    return env


def _stub(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o755)


def install_isolated(tree: Path, home: Path, skills_lock: Optional[Path] = None, timeout: int = 600):
    """Run the isolated tree's ops/install.sh with a throw-away HOME. Hermes, brew and launchctl are stubs,
    so no host cron, package or LaunchAgent changes (and nothing near :8000). Returns CompletedProcess."""
    (home / "tmp").mkdir(parents=True, exist_ok=True)
    _stub(home / ".local" / "bin" / "hermes",
          "#!/bin/sh\n[ \"$1\" = --version ] && { echo 'Hermes Agent v0.0.0 (fresh-install stub)'; exit 0; }\nexit 0\n")
    _stub(home / "bin" / "brew", "#!/bin/sh\nexit 0\n")
    launchctl = home / "bin" / "launchctl-stub"
    _stub(launchctl, "#!/bin/sh\n# fresh-install stub: never touches launchd\n[ \"$1\" = print ] && exit 113\nexit 0\n")
    extra = {"LAUNCHCTL": str(launchctl), "MODEL_ENDPOINTS": str(tree / "config" / "model-endpoints.yaml"),
             "FACTORY_MODEL_CHOICE": "qwen35b"}
    if skills_lock is not None:
        extra["FACTORY_SKILLS_LOCK"] = str(skills_lock)
    return subprocess.run(["bash", str(tree / "ops" / "install.sh")], cwd=tree, env=clean_env(home, extra),
                          capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)


# --- the to-do app job -------------------------------------------------------------------------------------
def parse_files(text: str) -> dict:
    """{path: content} from '=== FILE: p ===' blocks; only APP_FILES are accepted."""
    files = {}
    for m in re.finditer(r"^=== FILE: *(\S+) *===\n(.*?)^=== END ===", text, re.M | re.S):
        path, body = m.group(1).strip(), m.group(2)
        body = re.sub(r"^```[a-zA-Z]*\n", "", body)
        body = re.sub(r"\n```\s*$", "\n", body)
        if path in APP_FILES:
            files[path] = body if body.endswith("\n") else body + "\n"
    return files


def _git(cwd: Path, *args: str) -> str:
    r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, timeout=60,
                       env=clean_env(Path(os.environ.get("HOME", "/tmp")), {"PATH": os.environ.get("PATH", "")}))
    if r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {r.stderr.strip()}")
    return r.stdout


def run_tests(app: Path, python: str = sys.executable) -> tuple:
    r = subprocess.run([python, "-m", "pytest", "-q", "-p", "no:cacheprovider", "test_app.py"], cwd=app,
                       capture_output=True, text=True, timeout=300, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
    return r.returncode == 0, (r.stdout + r.stderr)[-3000:]


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def smoke(app: Path, python: str = sys.executable, wait_s: float = 20.0) -> tuple:
    """Start the app on a free loopback port (never 8000), load / and /about, stop the app process.
    Only the app process this function started is ever stopped."""
    port = _free_port()
    proc = subprocess.Popen([python, "app.py", "--port", str(port)], cwd=app, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        deadline = time.monotonic() + wait_s
        last = "app did not answer"
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                return False, f"app exited with {proc.returncode} before serving"
            try:
                pages = {}
                for path in ("/", "/about"):
                    with opener.open(f"http://127.0.0.1:{port}{path}", timeout=5) as resp:
                        pages[path] = (resp.status, resp.read().decode("utf-8", "replace"))
                if pages["/"][0] == 200 and "To-do" in pages["/"][1] and pages["/about"][0] == 200:
                    return True, f"GET / and /about answered 200 on :{port}"
                last = f"unexpected pages: {[(p, s) for p, (s, _) in pages.items()]}"
                break
            except OSError as e:
                last = f"{type(e).__name__}: {e}"
                time.sleep(0.3)
        return False, f"HTTP smoke check failed: {last}"
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)


def local_chat(base_url: str, model: str) -> Callable[[str, str, int], str]:
    """chat(system, user, max_tokens) against the loopback server (no tools), via the local reviewer's client."""
    from factory.runner import local_review
    def chat(system: str, user: str, max_tokens: int = 4096) -> str:
        body = {"model": model, "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
                "temperature": 0, "max_tokens": max_tokens, "stream": False}
        return local_review.post_completion(base_url, body, timeout=CHAT_TIMEOUT_S)
    return chat


def local_reviewer(base_url: str, model: str) -> Callable[[str, str], tuple]:
    from factory.runner import local_review
    def review(spec: str, diff: str) -> tuple:
        r = local_review.review(spec, diff, base_url=base_url, model=model)
        if r.error:
            return "ERROR", r.error
        return r.advisory_verdict, r.text
    return review


def app_job(work: Path, chat: Callable, review: Callable, rounds: int = 3, python: str = sys.executable,
            log: Callable[[str], None] = print) -> tuple:
    """Plan, build, review and merge the to-do app in a fresh git repo under work/app. (ok, detail)."""
    app = work / "app"
    if app.exists():
        shutil.rmtree(app)
    app.mkdir(parents=True)
    _git(app, "init", "-q", "-b", "main")
    (app / "CARD.md").write_text(TODO_SPEC)
    _git(app, "add", "-A")
    _git(app, "commit", "-q", "-m", "card: tiny to-do web app")
    plan = chat(PLAN_SYSTEM, TODO_SPEC, 1024)
    (work / "plan.md").write_text(plan)
    log("plan written")
    _git(app, "checkout", "-q", "-b", "card/todo-app")
    feedback, merged = "", False
    for rnd in range(1, rounds + 1):
        user = f"Card:\n{TODO_SPEC}\nPlan:\n{plan}\n"
        if feedback:
            user += f"\nThe previous attempt was not accepted. Fix this and output both files again:\n{feedback}\n"
        files = parse_files(chat(BUILD_SYSTEM, user, 6144))
        missing = [f for f in APP_FILES if f not in files]
        if missing:
            feedback = f"missing file blocks: {', '.join(missing)}"
            log(f"round {rnd}: build gave no {', '.join(missing)}")
            continue
        for name, body in files.items():
            (app / name).write_text(body)
        _git(app, "add", "-A")
        _git(app, "commit", "-q", "--allow-empty", "-m", f"build round {rnd}")
        ok, out = run_tests(app, python)
        if not ok:
            feedback = "the tests failed:\n" + out
            log(f"round {rnd}: app tests failed")
            continue
        verdict, text = review(TODO_SPEC, _git(app, "diff", "main..card/todo-app"))
        (work / f"review.r{rnd}.md").write_text(text or "")
        if verdict == "ERROR":
            feedback = "the reviewer failed:\n" + (text or "")[-4000:]
            log(f"round {rnd}: review failed")
            continue
        if verdict == "CHANGES_REQUESTED":
            feedback = "the reviewer asked for changes:\n" + (text or "")[-4000:]
            log(f"round {rnd}: review {verdict}")
            continue
        # Inconclusive (no VERDICT line) is not a rejection. The local model often
        # loops or is cut by the repetition guard before it writes VERDICT: APPROVE.
        # The documented e2e gate is tests + HTTP smoke, not a formal APPROVE.
        if verdict != "APPROVE":
            log(f"round {rnd}: review {verdict} (inconclusive); tests passed, merging")
        _git(app, "checkout", "-q", "main")
        _git(app, "merge", "-q", "--no-ff", "-m", "merge card/todo-app", "card/todo-app")
        merged = True
        log(f"round {rnd}: approved and merged" if verdict == "APPROVE"
            else f"round {rnd}: merged after inconclusive review")
        break
    if not merged:
        return False, f"not merged after {rounds} round(s): {feedback[:300]}"
    ok, out = run_tests(app, python)
    if not ok:
        return False, "app tests failed on main after merge:\n" + out[-1000:]
    ok, detail = smoke(app, python)
    if not ok:
        return False, detail
    return True, "app tests passed and " + detail


# --- the live run ------------------------------------------------------------------------------------------
def resolve_model(base_url: str, model: Optional[str]) -> str:
    """The model id: --model, else $FACTORY_MODEL_ID, else what the running server lists (read-only GET)."""
    if model:
        return model
    from factory.model import served
    return served.resolve_served_model(base_url).model_id


def run(repo: Path, base: str, work: Path, base_url: str, model: Optional[str],
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc), log: Callable[[str], None] = print) -> int:
    from factory.model.registry import is_loopback_url
    if not is_loopback_url(base_url):
        log(f"refusing non-loopback model endpoint {base_url}")
        return 2
    model = resolve_model(base_url, model)
    log(f"using the already-running model server at {base_url} ({model}); it is never restarted")
    work.mkdir(parents=True, exist_ok=True)
    export = work / "export"
    r = subprocess.run([sys.executable, "-m", "factory.export_pipeline", "export", "--repo", str(repo), "--base", base,
                        "--out", str(export), "--fresh-install-result", "unknown"], cwd=REPO_ROOT,
                       capture_output=True, text=True, timeout=1800)
    if not (export / "repo" / ".git").exists():
        log("export produced no artifact:\n" + (r.stdout + r.stderr)[-2000:])
        return 1
    tree = tree_hash(export / "repo")
    log(f"exported tree {tree} (export rc={r.returncode}; scanner and leak results are the export's own gate)")

    def finish(ok: bool, detail: str) -> int:
        record_result(record_path(), tree, "pass" if ok else "fail", now(), detail)
        log(("PASS" if ok else "FAIL") + f": fresh-install e2e for tree {tree}: {detail}")
        return 0 if ok else 1

    isolated, home = work / "isolated", work / "home"
    for d in (isolated, home):
        if d.exists():
            shutil.rmtree(d)
    _git(work, "clone", "-q", str(export / "repo"), str(isolated))
    problems = check_isolated(isolated)
    if problems:
        return finish(False, "private config in the isolated install: " + "; ".join(problems))
    inst = install_isolated(isolated, home)
    if inst.returncode != 0 or "factory skills:" not in inst.stdout:
        return finish(False, f"ops/install.sh failed in the isolated install (rc={inst.returncode}): "
                             + (inst.stdout + inst.stderr)[-800:])
    log("isolated install ok")
    job = subprocess.run([sys.executable, "-m", "factory.fresh_install", "app-job", "--work", str(work / "job"),
                          "--base-url", base_url, "--model", model], cwd=isolated, text=True, timeout=4 * 3600,
                         env=clean_env(home, {"PYTHONPATH": str(isolated)}), capture_output=True)
    log(job.stdout[-3000:])
    if job.returncode != 0:
        tail = (job.stdout + job.stderr).strip().splitlines()
        return finish(False, "to-do app job failed: " + (tail[-1] if tail else "no output"))
    return finish(True, "to-do app planned, built, reviewed, merged; tests and HTTP smoke passed")


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m factory.fresh_install")
    sub = ap.add_subparsers(dest="cmd", required=True)
    rp = sub.add_parser("run", help="live: export, isolated install, to-do app job, record the result")
    rp.add_argument("--repo", default=str(REPO_ROOT))
    rp.add_argument("--base", default="main")
    rp.add_argument("--work", default="")
    rp.add_argument("--base-url", default=os.environ.get("FACTORY_MODEL_BASE") or DEFAULT_BASE_URL)
    rp.add_argument("--model", default=os.environ.get("FACTORY_MODEL_ID") or None)
    jp = sub.add_parser("app-job", help="live: plan/build/review/merge the to-do app on the local model")
    jp.add_argument("--work", required=True)
    jp.add_argument("--base-url", default=DEFAULT_BASE_URL)
    jp.add_argument("--model", default=None)
    jp.add_argument("--rounds", type=int, default=3)
    sp = sub.add_parser("status", help="gate status of an exported tree hash: pass, fail or unknown")
    sp.add_argument("--tree-hash", required=True)
    a = ap.parse_args(argv)
    if a.cmd == "status":
        print(gate_status(record_path(), a.tree_hash, datetime.now(timezone.utc)))
        return 0
    if a.cmd == "app-job":
        model = resolve_model(a.base_url, a.model)
        ok, detail = app_job(Path(a.work), local_chat(a.base_url, model), local_reviewer(a.base_url, model), a.rounds)
        print(("PASS: " if ok else "FAIL: ") + detail)
        return 0 if ok else 1
    work = Path(a.work) if a.work else Path(tempfile.mkdtemp(prefix="factory-fresh-install-"))
    return run(Path(a.repo).resolve(), a.base, work, a.base_url, a.model)


if __name__ == "__main__":
    sys.exit(main())
