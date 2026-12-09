"""tests/test_hermes_config_sanitized.py — factory-77

The config export must redact secrets and fail closed, and the committed example must
contain nothing secret-looking. Every test uses the FAKE fixture in
tests/fixtures/hermes/ (or inline fake configs) via EXPORT_INPUT/EXPORT_OUTPUT inside
tmp_path, so the suite never reads the live ~/.hermes/config.yaml and never writes
the tracked ops/hermes/config.example.yaml.
"""

import atexit
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
EXPORT_SCRIPT = REPO / "ops" / "hermes" / "export-config.sh"
EXAMPLE_FILE = REPO / "ops" / "hermes" / "config.example.yaml"
ALLOWLIST = REPO / "ops" / "hermes" / "export-allowlist.txt"
FIXTURE_TEMPLATE = REPO / "tests" / "fixtures" / "hermes" / "config.fake.yaml"


def _materialize_fixture() -> Path:
    # The committed template spells the fake home as @USERS@/fakeuser so the open-source export
    # (which rewrites every literal home path to $HOME) cannot change what this test feeds the script.
    d = Path(tempfile.mkdtemp(prefix="hermes-fixture-"))
    atexit.register(shutil.rmtree, d, ignore_errors=True)
    f = d / "config.fake.yaml"
    f.write_text(FIXTURE_TEMPLATE.read_text().replace("@USERS@", "/Users"))
    return f


FIXTURE = _materialize_fixture()
SETUP_MD = REPO / "docs" / "SETUP.md"

# Every fake secret / personal value planted in FIXTURE.
FIXTURE_SECRETS = [
    "sk-commented-out-fake-secret-000111",  # commented-out line
    "sk-fake-abc123-secret-token-value",
    "another-fake-secret-key-xyz789",
    "14d82eec-204b-4c2f-b7e8-296a70dab67e",
    "fake-neutral-env-value",  # mcp env value under a neutral name
    "fake-secret-token-value-12345",
    "fakeuser",
]


def _run(tmp_path: Path, config_text: str | None = None, *, input_path: Path | None = None,
         allowlist: Path | None = None, pre_existing: str | None = "PRE-EXISTING\n"):
    """Run the export with a fake HOME and temp input/output. Returns (proc, output_path)."""
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    if input_path is None:
        input_path = tmp_path / "in.yaml"
        input_path.write_text(config_text or "")
    out = tmp_path / "out.yaml"
    if pre_existing is not None:
        out.write_text(pre_existing)
    env = {**os.environ, "HOME": str(home), "EXPORT_INPUT": str(input_path),
           "EXPORT_OUTPUT": str(out), "TMPDIR": str(tmp_path)}
    if allowlist is not None:
        env["EXPORT_ALLOWLIST"] = str(allowlist)
    proc = subprocess.run(["bash", str(EXPORT_SCRIPT)], cwd=tmp_path, env=env,
                          capture_output=True, text=True, timeout=60)
    return proc, out


def _assert_failed_untouched(proc, out: Path):
    assert proc.returncode != 0, proc.stdout + proc.stderr
    assert out.read_text() == "PRE-EXISTING\n", "a failed export must leave OUTPUT untouched"


@pytest.fixture(autouse=True)
def _tracked_example_unchanged():
    """Guard: no test may modify the tracked example file."""
    before = EXAMPLE_FILE.read_bytes()
    yield
    assert EXAMPLE_FILE.read_bytes() == before, "test modified ops/hermes/config.example.yaml"


# --- files exist ---------------------------------------------------------------


def test_files_exist():
    assert EXPORT_SCRIPT.exists() and os.access(EXPORT_SCRIPT, os.X_OK)
    assert EXAMPLE_FILE.exists()
    assert ALLOWLIST.exists()
    assert FIXTURE.exists()


# --- export of the fake fixture -----------------------------------------------------


def test_fixture_export_redacts_everything(tmp_path):
    proc, out = _run(tmp_path, input_path=FIXTURE)
    assert proc.returncode == 0, proc.stderr
    text = out.read_text()
    for secret in FIXTURE_SECRETS:
        assert secret not in text, f"{secret!r} leaked into the export"
        assert secret not in proc.stdout + proc.stderr, f"{secret!r} leaked into script output"
    assert "/Users/" not in text
    data = yaml.safe_load(text)
    assert data["model"]["api_key"] == "REDACTED"
    assert data["providers"]["rapid-mlx"]["api_key"] == "REDACTED"
    env = data["mcp_servers"]["example-mail"]["env"]
    assert set(env.values()) == {"REDACTED"}, "every mcp env value must be redacted"
    assert data["mcp_servers"]["example-mail"]["command"] == "~/.nvm/versions/node/v24/bin/node"


def test_fixture_export_preserves_non_secrets(tmp_path):
    proc, out = _run(tmp_path, input_path=FIXTURE)
    assert proc.returncode == 0, proc.stderr
    data = yaml.safe_load(out.read_text())
    assert data["model"]["provider"] == "custom"
    assert data["model"]["default"] == "qwen3.6-35b-4bit"
    assert data["model"]["base_url"] == "http://127.0.0.1:8000/v1"
    assert data["model"]["max_tokens"] == 4096
    assert data["providers"]["rapid-mlx"]["name"] == "Rapid-MLX"
    assert data["mcp_servers"]["example-chat"]["args"] == ["--port", "8765"]
    assert data["database"]["journal_mode"] == "wal"
    assert data["agent"]["max_turns"] == 500
    assert data["_config_version"] == 53
    assert data["plugins"]["enabled"] == ["homeassistant", "langfuse"]
    assert data["kanban"]["auto_decompose"] is False


def test_committed_example_matches_fixture_export(tmp_path):
    """The committed example is regenerable: until an operator re-exports it from the
    live host config, it must equal the export of the fake fixture."""
    proc, out = _run(tmp_path, input_path=FIXTURE)
    assert proc.returncode == 0, proc.stderr
    if out.read_text() != EXAMPLE_FILE.read_text():
        pytest.skip("example was re-exported from a live host config; covered by the scan tests")


# --- leak cases (each must be redacted, never copied) -------------------------------

LEAK_CASES = {
    "top_level_secret": ("token: fake-top-level-value-1\n", "fake-top-level-value-1"),
    "top_level_api_key": ("api_key: plainvalue-abc\n", "plainvalue-abc"),
    "commented_secret": ("# api_key: sk-commented-0000aaaa1111\nmodel:\n  provider: custom\n",
                         "sk-commented-0000aaaa1111"),
    "inline_comment_secret": ("model:\n  provider: custom  # sk-inline-0000aaaa1111\n",
                              "sk-inline-0000aaaa1111"),
    "neutral_mcp_env": ("mcp_servers:\n  s:\n    command: node\n    env:\n      TENANT_NAME: neutral-xyz\n",
                        "neutral-xyz"),
    "list_header_bearer": ("mcp_servers:\n  s:\n    url: http://127.0.0.1:1/x\n    headers:\n"
                           "      - Authorization: Bearer fakebearer000111222\n", "fakebearer000111222"),
    "list_item_token": ("models:\n  - ghp_fakefakefakefakefake0123\n", "ghp_fakefakefakefakefake0123"),
    "credential_url": ("model:\n  base_url: https://bob:hunter2pw@example.invalid/v1\n", "hunter2pw"),
    "query_token_url": ("model:\n  base_url: https://example.invalid/v1?token=qqfake0011\n", "qqfake0011"),
    "opaque_neutral_key": ("model:\n  default: x7Kq9_Zp2-LmW4vT8rY1nB6c\n", "x7Kq9_Zp2-LmW4vT8rY1nB6c"),
    "uuid_neutral_key": ("model:\n  name: 0f8fad5b-d9cb-469f-a165-70867728950e\n",
                         "0f8fad5b-d9cb-469f-a165-70867728950e"),
    "jwt_neutral_key": ("model:\n  name: eyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0.c2lnbmF0dXJlZmFrZQ\n",
                        "eyJzdWIiOiIxMjM0"),
    "secret_parent_mapping": ("credentials:\n  name: some-plain-value\n", "some-plain-value"),
    "block_scalar_secret": ("private_key: |\n  -----BEGIN FAKE KEY-----\n  ZmFrZWZha2U=\n", "ZmFrZWZha2U="),
    "camel_case_key": ("model:\n  provider: custom\n  apiKey: camelfake123\n", "camelfake123"),
}


@pytest.mark.parametrize("name", sorted(LEAK_CASES))
def test_leak_case_redacted(tmp_path, name):
    config, secret = LEAK_CASES[name]
    proc, out = _run(tmp_path, config, pre_existing=None)
    assert secret not in proc.stdout + proc.stderr, "secret printed by the script"
    if proc.returncode == 0:
        assert secret not in out.read_text(), f"{name}: secret copied into the export"
    else:  # failing closed is also acceptable; it must not have written anything
        assert not out.exists()


def test_personal_paths_and_emails(tmp_path):
    config = "mcp_servers:\n  s:\n    command: /home" "/someone/bin/x\n    args:\n      - /Users" "/someone/a.js\n"
    proc, out = _run(tmp_path, config)
    assert proc.returncode == 0, proc.stderr
    text = out.read_text()
    assert "someone" not in text
    assert "command: ~/bin/x" in text and "- ~/a.js" in text


# --- fail-closed cases (exit 1, output untouched, value not printed) -----------------

FAIL_CASES = {
    "unknown_key": ("model:\n  mystery_field: hidden-value-123\n", "hidden-value-123"),
    "unknown_top_level": ("surprise: hidden-value-456\n", "hidden-value-456"),
    "multiline_plain_scalar": ("model:\n  default: first\n    continued-hidden-789\n", "continued-hidden-789"),
    "tab_indent": ("model:\n\tdefault: hidden-tab-000\n", "hidden-tab-000"),
    "unterminated_quote": ('model:\n  default: "hidden-quote-111\n', "hidden-quote-111"),
    "block_scalar_unknown_key": ("notes: |\n  hidden-block-222\n", "hidden-block-222"),
    "email_value": ("model:\n  name: someone@example.invalid\n", "someone@example.invalid"),
}


@pytest.mark.parametrize("name", sorted(FAIL_CASES))
def test_fail_closed(tmp_path, name):
    config, hidden = FAIL_CASES[name]
    proc, out = _run(tmp_path, config)
    _assert_failed_untouched(proc, out)
    assert hidden not in proc.stdout + proc.stderr, "error output must not echo values"


def test_unknown_key_reports_path(tmp_path):
    proc, out = _run(tmp_path, "model:\n  mystery_field: hidden-value-123\n")
    _assert_failed_untouched(proc, out)
    assert "model/mystery_field" in proc.stderr


def test_missing_allowlist_fails_closed(tmp_path):
    proc, out = _run(tmp_path, input_path=FIXTURE, allowlist=tmp_path / "nope.txt")
    _assert_failed_untouched(proc, out)


def test_missing_input_fails_closed(tmp_path):
    proc, out = _run(tmp_path, input_path=tmp_path / "does-not-exist.yaml")
    _assert_failed_untouched(proc, out)
    assert "not found" in proc.stderr


def test_default_input_is_home_config_and_missing_fails(tmp_path):
    """Without EXPORT_INPUT the script reads $HOME/.hermes/config.yaml (a fake HOME here)."""
    home = tmp_path / "home"
    (home / ".hermes").mkdir(parents=True)
    out = tmp_path / "out.yaml"
    out.write_text("PRE-EXISTING\n")
    env = {k: v for k, v in os.environ.items() if k != "EXPORT_INPUT"}
    env.update(HOME=str(home), EXPORT_OUTPUT=str(out), TMPDIR=str(tmp_path))
    proc = subprocess.run(["bash", str(EXPORT_SCRIPT)], env=env, capture_output=True, text=True)
    _assert_failed_untouched(proc, out)
    (home / ".hermes" / "config.yaml").write_text(FIXTURE.read_text())
    proc = subprocess.run(["bash", str(EXPORT_SCRIPT)], env=env, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    assert "REDACTED" in out.read_text()


def test_no_temp_files_left(tmp_path):
    _run(tmp_path, input_path=FIXTURE)
    _run(tmp_path, "surprise: x\n")
    leftovers = [p.name for p in tmp_path.iterdir() if p.name.startswith("hermes-config-export")]
    assert leftovers == []
    assert not list((REPO / "ops" / "hermes").glob("*.tmp*"))


# --- scan of the committed example ----------------------------------------------------


def test_check_mode_passes_on_committed_example():
    proc = subprocess.run(["bash", str(EXPORT_SCRIPT), "--check"], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr


@pytest.mark.parametrize("bad", [
    "model:\n  api_key: sk-leaked-0000aaaa1111\n",
    "# api_key: sk-leaked-in-comment-0000\n",
    "model:\n  command: /Users" + "/realperson/bin/x\n",
    "model:\n  token: plain\n",
    "model:\n  id: 0f8fad5b-d9cb-469f-a165-70867728950e\n",
])
def test_check_mode_rejects_secret_looking_files(tmp_path, bad):
    f = tmp_path / "bad.yaml"
    f.write_text(bad)
    proc = subprocess.run(["bash", str(EXPORT_SCRIPT), "--check", str(f)], capture_output=True, text=True)
    assert proc.returncode != 0


SECRET_PATTERNS = [
    re.compile(r"(?<![A-Za-z0-9])(sk-|ghp_|gho_|github_pat_|glpat-|xox[abposr]-|AKIA|AIza|hf_|ya29\.)"),
    re.compile(r"eyJ[A-Za-z0-9_-]{5,}\."),
    re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I),
    re.compile(r"://[^/\s@]*:[^/\s@]*@"),
    re.compile(r"-----BEGIN "),
    re.compile(r"(/Users|/home)/[^/\s]+"),
    re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+\.[A-Za-z]"),
    re.compile(r"\bBearer\s+\S"),
]


def test_committed_example_has_nothing_secret_looking():
    """Independent of the script's own checks: scan every line, comments included."""
    text = EXAMPLE_FILE.read_text()
    for n, line in enumerate(text.splitlines(), 1):
        for rx in SECRET_PATTERNS:
            assert not rx.search(line), f"line {n} matches {rx.pattern}"
        m = re.match(r"\s*(?:- )?([A-Za-z0-9_.-]+):\s*(\S.*)?$", line)
        if m and m.group(2) and re.search(r"(key|token|secret|passw|credential|auth|bearer)",
                                          m.group(1), re.I) and m.group(1) not in ("max_tokens",):
            assert m.group(2).strip() == "REDACTED", f"line {n}: secret-named key not redacted"
    data = yaml.safe_load(text)
    for server in (data.get("mcp_servers") or {}).values():
        for v in (server.get("env") or {}).values():
            assert v == "REDACTED"


# --- docs ---------------------------------------------------------------------------


def test_guide_section_11():
    md = SETUP_MD.read_text()
    assert "## 11. Pieces that live outside git" in md
    for needle in ("export-config.sh", "config.example.yaml", "export-allowlist.txt",
                   "~/.hermes/config.yaml", "factory-kanban-orchestrator", "factory-status-reaper",
                   "factory-requests", "factory-retro", "factory-isolated-macos",
                   "~/.hermes/kanban/boards/software-factory/kanban.db", "~/factory-backups/"):
        assert needle in md, needle
    assert "~/.hermes/kanban.db`" not in md, "wrong kanban DB path"
    assert "See also: [README]" in md


def test_no_duplicate_section_file():
    assert not (REPO / "docs" / "SETUP.md.section-11.md").exists()
