import subprocess
from pathlib import Path

import pytest

import factory.export_pipeline as ep


@pytest.fixture(autouse=True)
def _isolated_fresh_install_record(tmp_path, monkeypatch):
    # never read the host's fresh-install record from a test
    monkeypatch.setenv("FACTORY_FRESH_INSTALL_RECORD", str(tmp_path / "fresh-install-record.json"))


def _git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout


def _small_repo(tmp_path, ci_text="name: from-base\n"):
    src = tmp_path / "src"
    src.mkdir()
    _git(src, "init", "-q", "-b", "main")
    (src / "README.md").write_text("hello\n")
    (src / "LICENSE").write_text("MIT License\nCopyright (c) 2026 jaingxyz\n")
    (src / "run.sh").write_text("#!/usr/bin/env bash\necho hi\n")
    (src / "run.sh").chmod(0o755)
    (src / "ops" / "oss").mkdir(parents=True)
    (src / "ops" / "oss" / "ci.yml").write_text(ci_text)
    (src / "ops" / "oss" / "image-build.yml").write_text("name: image-builds\n")
    (src / "ops" / "oss" / "dependabot.yml").write_text("version: 2\n")
    (src / "ops" / "oss" / "SECURITY.md").write_text("# Security Policy\n")
    _git(src, "add", "-A")
    _git(src, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "init")
    return src


def _stub_scanners(monkeypatch, rc=0, ran=True):
    res = {"ran": ran, "rc": rc if ran else None, "detail": "stub"}
    monkeypatch.setattr(ep, "_gitleaks", lambda tree: dict(res))
    monkeypatch.setattr(ep, "_trufflehog", lambda tree: dict(res))


def _forbid_push(monkeypatch):
    def boom():
        raise AssertionError("push must not be called on a dry-run")
    monkeypatch.setattr(ep, "_push", boom)


def test_push_flag_off_by_default():
    # the real parser: bare invocation and `export` both default to a dry-run export
    p = ep.build_parser()
    for argv in ([], ["export"]):
        args = p.parse_args(argv)
        assert args.push is False
        assert args.func is ep.cmd_export


def test_push_flag_refuses(tmp_path):
    rc = ep.main(["export", "--out", str(tmp_path), "--push"])
    assert rc != 0
    assert not (tmp_path / "repo").exists()


def test_default_out_is_under_home_not_repo(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    out = Path(ep.default_out())
    assert out.is_relative_to(tmp_path)
    assert not out.is_relative_to(ep.REPO_ROOT)


def test_bare_main_runs_dry_run_export_to_default_out(tmp_path, monkeypatch):
    src = _small_repo(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(ep, "REPO_ROOT", src)
    monkeypatch.setattr(ep, "default_out", lambda: str(tmp_path / "home" / "oss-export"))
    _stub_scanners(monkeypatch)
    _forbid_push(monkeypatch)
    # build_parser reads REPO_ROOT at call time, so the bare run exports the tmp repo
    rc = ep.main([])
    assert rc == 0  # fresh-install "unknown" is a warning, not a failure
    assert (tmp_path / "home" / "oss-export" / "leak-report.md").exists()


def test_dry_run_end_to_end(tmp_path, monkeypatch):
    src = _small_repo(tmp_path)
    out = tmp_path / "out"
    _stub_scanners(monkeypatch)
    _forbid_push(monkeypatch)
    rc = ep.main(["export", "--repo", str(src), "--out", str(out)])
    assert rc == 0
    report = (out / "leak-report.md").read_text()
    assert "no skill text exported" in report
    assert "push: not performed" in report
    repo = out / "repo"
    assert _git(repo, "rev-list", "--count", "HEAD").strip() == "1"
    assert _git(repo, "remote").strip() == ""
    assert _git(repo, "log", "-1", "--format=%an <%ae>|%cn <%ce>").strip().split("|") == [
        f"jaingxyz <{ep.EXPORT_AUTHOR_EMAIL}>"] * 2
    assert ep.EXPORT_AUTHOR_EMAIL == "256215159+jaingxyz@users.noreply.github.com"
    # Public templates are read from the base ref and placed only in the exported tree
    assert (repo / ".github/workflows/ci.yml").read_text() == "name: from-base\n"
    assert (repo / ".github/workflows/image-build.yml").read_text() == "name: image-builds\n"
    assert (repo / ".github/dependabot.yml").read_text() == "version: 2\n"
    assert (repo / "SECURITY.md").read_text() == "# Security Policy\n"
    assert (repo / "run.sh").stat().st_mode & 0o111
    assert (repo / "LICENSE").read_text() == "MIT License\nCopyright (c) 2026 jaingxyz\n"


def test_ci_template_comes_from_base_ref_not_worktree(tmp_path, monkeypatch):
    src = _small_repo(tmp_path)
    (src / "ops" / "oss" / "ci.yml").write_text("name: uncommitted-edit\n")
    (src / "ops" / "oss" / "image-build.yml").write_text("name: uncommitted-image-build\n")
    (src / "ops" / "oss" / "dependabot.yml").write_text("version: uncommitted\n")
    (src / "ops" / "oss" / "SECURITY.md").write_text("# uncommitted\n")
    out = tmp_path / "out"
    _stub_scanners(monkeypatch)
    ep.main(["export", "--repo", str(src), "--out", str(out)])
    assert (out / "repo/.github/workflows/ci.yml").read_text() == "name: from-base\n"
    assert (out / "repo/.github/workflows/image-build.yml").read_text() == "name: image-builds\n"
    assert (out / "repo/.github/dependabot.yml").read_text() == "version: 2\n"
    assert (out / "repo/SECURITY.md").read_text() == "# Security Policy\n"


def test_export_skips_missing_optional_templates(tmp_path, monkeypatch):
    src = _small_repo(tmp_path)
    _git(src, "rm", "-q", "ops/oss/dependabot.yml", "ops/oss/SECURITY.md", "ops/oss/image-build.yml")
    _git(src, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "drop optional templates")
    out = tmp_path / "out"
    _stub_scanners(monkeypatch)
    rc = ep.main(["export", "--repo", str(src), "--out", str(out)])
    assert rc == 0
    assert (out / "repo/.github/workflows/ci.yml").is_file()
    assert not (out / "repo/.github/workflows/image-build.yml").exists()
    assert not (out / "repo/.github/dependabot.yml").exists()
    assert not (out / "repo/SECURITY.md").exists()


def test_missing_scanner_fails_export(tmp_path, monkeypatch):
    src = _small_repo(tmp_path)
    out = tmp_path / "out"
    _stub_scanners(monkeypatch, ran=False)
    rc = ep.main(["export", "--repo", str(src), "--out", str(out)])
    assert rc == 1
    assert (out / "leak-report.md").exists()


def test_failing_scanner_fails_export(tmp_path, monkeypatch):
    src = _small_repo(tmp_path)
    _stub_scanners(monkeypatch, rc=1)
    rc = ep.main(["export", "--repo", str(src), "--out", str(tmp_path / "out")])
    assert rc == 1


def test_real_scanner_reports_missing_as_failure(monkeypatch, tmp_path):
    monkeypatch.setattr(ep.shutil, "which", lambda name: None)
    for fn in (ep._gitleaks, ep._trufflehog):
        res = fn(tmp_path)
        assert ep._scanner_fail(res)
        assert "NOT installed - export fails" in res["detail"]


def test_leak_check_detects_personal_path(tmp_path):
    (tmp_path / "f.txt").write_text("see /Users" "/alice/file.txt\n")
    hits = ep._scan_tree(tmp_path)
    assert any(h["kind"] == "personal home path" for h in hits)


def test_transform_personal_path():
    assert ep._apply_transforms("/Users" "/alice/x") == "$HOME/x"


def test_transform_word_boundaries():
    assert "routing" in ep._apply_transforms("def _log_routing_decision(")
    assert "routing" in ep._apply_transforms("record_routing_decision")
    assert "sample-app" in ep._apply_transforms("sample-app")
    ids = ep.IDENTIFIERS
    if not ids:
        pytest.skip("private identifiers file not present")
    assert "the maintainer" in ep._apply_transforms(ids["name"])
    assert ep._apply_transforms(ids["username"]) == "example"
    assert ids["username"] not in ep._apply_transforms(ids["launchd_prefix"] + ".factory-page")
    assert "the maintainer" == ep._apply_transforms(ids["full_name"])
    assert ids["surname"] not in ep._apply_transforms("author: " + ids["full_name"])


def test_squash_commit_uses_noreply_author(tmp_path):
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "f.txt").write_text("hello\n")
    commit = ep._make_squash_commit(tree, tmp_path / "out")
    assert commit["author_email"] == "256215159+jaingxyz@users.noreply.github.com"
    log = _git(commit["repo_dir"], "log", "--format=%an <%ae>%n%cn <%ce>")
    assert "jaingxyz <256215159+jaingxyz@users.noreply.github.com>" in log


def test_repos_yaml_transform_drops_personal_repos():
    text = "class_p:\n  repos:\n    - garvis\n  paths:\n    - ~/.hermes/memories/\nvisibility: private\n"
    out = ep._transform_repos_yaml(text)
    assert "garvis" not in out
    assert "visibility: private" in out


def test_transform_escaped_launchd_prefix():
    ids = ep.IDENTIFIERS
    if not ids.get("launchd_prefix"):
        pytest.skip("private identifiers file not present")
    src = (Path(__file__).resolve().parent.parent / "bench" / "s0-slots.py").read_text()
    out = ep._apply_transforms(src, "bench/s0-slots.py")
    assert ids["username"] not in out
    assert ids["launchd_prefix"] not in out
    assert "com.example" in out.replace("\\\\", "").replace("\\", "")


def test_transform_hostname_and_personal_repos():
    ids = ep.IDENTIFIERS
    repos = ids.get("personal_repos") or {}
    if not ids.get("hostname") or not repos:
        pytest.skip("private identifiers file not present")
    src = "host=" + ids["hostname"] + "\nrepos: " + " ".join(repos) + "\n"
    out = ep._apply_transforms(src, "docs/README.md")
    assert ids["hostname"] not in out
    assert "localhost" in out
    for name, repl in repos.items():
        assert name not in out
        assert repl in out


def test_private_identifiers_file_is_excluded_from_export(tmp_path, monkeypatch):
    src = _small_repo(tmp_path)
    ident = src / ep.IDENTIFIERS_FILE
    ident.parent.mkdir(parents=True, exist_ok=True)
    ident.write_text('{"username": "secretuser"}\n')
    _git(src, "add", "-A")
    _git(src, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "idents")
    out = tmp_path / "out"
    _stub_scanners(monkeypatch)
    rc = ep.main(["export", "--repo", str(src), "--out", str(out)])
    assert rc == 0
    assert not (out / "repo" / ep.IDENTIFIERS_FILE).exists()
    assert not (out / "tree" / ep.IDENTIFIERS_FILE).exists()


def test_export_excludes_commit_msg_and_renames_launchd_files(tmp_path, monkeypatch):
    src = _small_repo(tmp_path)
    scratch = (".commit-msg.tmp", "COMMIT_MSG.tmp", ".merge-msg.txt")
    for name in scratch:
        (src / name).write_text("scratch commit message\n")
    launch = src / "ops" / "setup" / "launchagents"
    launch.mkdir(parents=True)
    prefix = (ep.IDENTIFIERS.get("launchd_prefix") or "com.example")
    (launch / f"{prefix}.factory-page.plist.template").write_text(
        f"Label={prefix}.factory-page\n"
    )
    _git(src, "add", "-A")
    _git(src, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "add files")
    out = tmp_path / "out"
    _stub_scanners(monkeypatch)
    rc = ep.main(["export", "--repo", str(src), "--out", str(out)])
    assert rc == 0
    repo = out / "repo"
    for name in scratch:
        assert not (repo / name).exists()
        assert not (out / "tree" / name).exists()
    renamed = repo / "ops/setup/launchagents/com.example.factory-page.plist.template"
    assert renamed.exists()
    if prefix != "com.example":  # the public tree has no private prefix, so nothing is renamed
        assert not (repo / f"ops/setup/launchagents/{prefix}.factory-page.plist.template").exists()
    body = renamed.read_text()
    assert prefix == "com.example" or prefix not in body
    assert "com.example" in body
    assert "factory-page" in body


def test_gitleaks_fails_closed_on_bad_json(tmp_path, monkeypatch):
    class R:
        returncode = 0
        stdout = ""
        stderr = ""
    monkeypatch.setattr(ep, "_run", lambda *a, **k: R())
    monkeypatch.setattr(ep.shutil, "which", lambda name: "/usr/bin/gitleaks")
    # mkstemp will create an empty file; _gitleaks treats empty as []
    # Force invalid JSON by pre-writing is hard; patch Path.read_text instead after.
    real_run = ep._gitleaks
    written = {}
    def fake_run(cmd, cwd=None, capture=True):
        # write bad json to the report path (cmd contains --report-path)
        path = cmd[cmd.index("--report-path") + 1]
        Path(path).write_text("{not-json", encoding="utf-8")
        return R()
    monkeypatch.setattr(ep, "_run", fake_run)
    res = ep._gitleaks(tmp_path)
    assert ep._scanner_fail(res)
    assert "not valid JSON" in res["detail"]


def test_gitleaks_fails_closed_on_nonzero_exit(tmp_path, monkeypatch):
    class R:
        returncode = 2
        stdout = ""
        stderr = "boom"
    monkeypatch.setattr(ep.shutil, "which", lambda name: "/usr/bin/gitleaks")
    monkeypatch.setattr(ep, "_run", lambda *a, **k: R())
    res = ep._gitleaks(tmp_path)
    assert ep._scanner_fail(res)
    assert "exited 2" in res["detail"]


def test_gitleaks_allowlist_and_leftover(tmp_path, monkeypatch):
    class R:
        returncode = 0
        stdout = ""
        stderr = ""
    def fake_run(cmd, cwd=None, capture=True):
        path = cmd[cmd.index("--report-path") + 1]
        Path(path).write_text(
            '[{"RuleID": "aws-access-token", "File": "tests/test_memory_dreaming.py", "StartLine": 1},'
            ' {"RuleID": "generic-api-key", "File": "ops/setup/langfuse.sh", "StartLine": 10}]',
            encoding="utf-8",
        )
        return R()
    monkeypatch.setattr(ep.shutil, "which", lambda name: "/usr/bin/gitleaks")
    monkeypatch.setattr(ep, "_run", fake_run)
    res = ep._gitleaks(tmp_path)
    assert ep._scanner_fail(res)
    assert "generic-api-key:langfuse.sh:10" in res["detail"]
    assert res["rc"] == 1


def test_trufflehog_fails_closed_on_error_without_json(tmp_path, monkeypatch):
    class R:
        returncode = 99
        stdout = ""
        stderr = "crash"
    monkeypatch.setattr(ep.shutil, "which", lambda name: "/usr/bin/trufflehog")
    monkeypatch.setattr(ep, "_run", lambda *a, **k: R())
    res = ep._trufflehog(tmp_path)
    assert ep._scanner_fail(res)


def test_path_leak_scan_flags_personal_filename(tmp_path):
    ids = ep.IDENTIFIERS
    if not ids.get("username"):
        pytest.skip("private identifiers file not present")
    (tmp_path / ("note-" + ids["username"] + ".txt")).write_text("ok\n")
    hits = ep._scan_tree(tmp_path)
    assert any("path" in h["kind"] for h in hits)


def test_export_fails_without_license(tmp_path, monkeypatch, capsys):
    src = _small_repo(tmp_path)
    _stub_scanners(monkeypatch)
    _forbid_push(monkeypatch)
    out = tmp_path / "out"
    assert ep.main(["export", "--repo", str(src), "--out", str(out)]) == 0
    assert (out / "repo" / "LICENSE").is_file()
    assert (out / "leak-report.md").is_file()
    _git(src, "rm", "-q", "LICENSE")
    _git(src, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "drop license")
    rc = ep.main(["export", "--repo", str(src), "--out", str(out)])
    assert rc == 1
    err = capsys.readouterr().err
    assert "required file" in err and "LICENSE" in err
    assert not (out / "repo").exists()
    assert not (out / "leak-report.md").exists()


def test_license_is_copied_verbatim(tmp_path):
    src = _small_repo(tmp_path)
    original = "MIT License\nCopyright (c) 2026 the maintainer\n"
    (src / "LICENSE").write_text(original)
    _git(src, "add", "LICENSE")
    _git(src, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "license with name")
    dest = tmp_path / "tree"
    report = ep._copy_tree(src, "main", dest)
    assert (dest / "LICENSE").read_text() == original
    assert "LICENSE" not in report["transforms"]


def test_required_export_files_lists_license():
    assert "LICENSE" in ep.REQUIRED_EXPORT_FILES
