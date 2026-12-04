"""local-factory skill is injected into the per-card build prompt."""
from pathlib import Path

from factory.runner import card_base, factory_skill_prompt


def test_prompt_block_includes_packaged_skill(tmp_path):
    skill = tmp_path / "ops" / "hermes" / "skills" / "local-factory"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        "# Local factory\n\n## Core rules (protected)\n\n- Default engine is Hermes, with fallback to Claude.\n"
    )
    block = factory_skill_prompt.prompt_block(repo=tmp_path, home=tmp_path / "home")
    assert "Factory skill (local-factory)" in block
    assert "Default engine is Hermes, with fallback to Claude." in block


def test_prompt_block_prefers_installed_skill_over_repo(tmp_path):
    repo_skill = tmp_path / "repo" / "ops" / "hermes" / "skills" / "local-factory"
    repo_skill.mkdir(parents=True)
    (repo_skill / "SKILL.md").write_text("# Local factory\nREPO COPY\n")
    installed = tmp_path / "home" / ".hermes" / "skills" / "local-factory"
    installed.mkdir(parents=True)
    (installed / "SKILL.md").write_text("# Local factory\nINSTALLED COPY\n")
    block = factory_skill_prompt.prompt_block(repo=tmp_path / "repo", home=tmp_path / "home")
    assert "INSTALLED COPY" in block
    assert "REPO COPY" not in block


def test_prompt_block_empty_when_missing(tmp_path):
    assert factory_skill_prompt.prompt_block(repo=tmp_path, home=tmp_path) == ""


def test_factory_job_sh_calls_skill_prompt_helper():
    repo = Path(__file__).resolve().parents[1]
    job = (repo / "ops" / "hermes" / "factory-job.sh").read_text()
    assert "factory.runner.factory_skill_prompt" in job
    assert "factory.runner.card_base" in job


def test_card_base_defaults_to_origin_main():
    assert card_base.start_ref("Repo: x. Base: main. Round cap: 3.\n", factory_base="main") == "origin/main"
    assert card_base.start_ref("", factory_base="main") == "origin/main"


def test_card_base_accepts_timeout_split_wip_branch():
    text = "Base: wip/timeout-split/factory-135-intake-plan-apply-r1.\n"
    assert card_base.parse_base(text) == "wip/timeout-split/factory-135-intake-plan-apply-r1"
    # without a repo to fetch, start_ref falls back unless the branch is passed as existing
    assert card_base.start_ref(
        text, factory_base="main", branch_exists=lambda b: b.startswith("wip/timeout-split/")
    ) == "origin/wip/timeout-split/factory-135-intake-plan-apply-r1"


def test_card_base_rejects_unknown_refs():
    assert card_base.parse_base("Base: origin/evil\n") is None
    assert card_base.parse_base("Base: ../other\n") is None
    assert card_base.start_ref("Base: feature/secret\n", factory_base="main") == "origin/main"


def test_card_base_uses_local_wip_when_origin_is_missing(tmp_path):
    import subprocess
    repo = tmp_path / "repo"
    repo.mkdir()
    def git(*args):
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)
    git("init", "-b", "main")
    git("config", "user.email", "t@example.test")
    git("config", "user.name", "t")
    (repo / "a").write_text("a\n")
    git("add", "a")
    git("commit", "-m", "init")
    branch = "wip/timeout-split/factory-130-r1"
    git("branch", branch)
    assert card_base.start_ref(f"Base: {branch}.\n", repo=str(repo)) == branch
