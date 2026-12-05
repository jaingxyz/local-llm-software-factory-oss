"""Tests: Engine choice logic."""
import os
from pathlib import Path

from factory.kanban.engine_choice import choose_engine, is_class_p, is_strands_broken


def _create_repos_yaml(tmp_path: Path) -> str:
    path = str(tmp_path / "repos.yaml")
    with open(path, "w") as f:
        f.write("""version: 1
class_p:
  repos:
    - path: ~/code/garvis-memory
""")
    return path


def _flags(tmp_path: Path, engine: str) -> str:
    path = tmp_path / f"flags-{engine}.yaml"
    path.write_text(f"engine: {engine}\n")
    return str(path)


def test_class_p_never_agy(tmp_path: Path):
    repos_yaml = _create_repos_yaml(tmp_path)
    strands = _flags(tmp_path, "strands")

    # Class P via metadata; engine: strands + factory-22 => strands, never agy
    eng = choose_engine(
        card="factory-01",
        data_class="P",
        allowlist=["agy", "strands", "hermes"],
        merged_cards={"factory-22-strands-engine-fix"},
        repos_yaml_path=repos_yaml,
        flags_path=strands,
    )
    assert eng == "strands"

    # Class P via repos.yaml repo match in card name
    eng = choose_engine(
        card="factory-16-garvis-memory",
        data_class="O",
        allowlist=["agy", "hermes"],
        merged_cards=set(),
        repos_yaml_path=repos_yaml,
        flags_path=strands,
    )
    assert eng == "hermes"

    # Class P + hermes flag + allowlist that names only agy still never returns agy
    eng = choose_engine(
        card="factory-01",
        data_class="P",
        allowlist=["agy"],
        merged_cards={"factory-22"},
        repos_yaml_path=repos_yaml,
        flags_path=_flags(tmp_path, "hermes"),
    )
    assert eng == "hermes"


def test_strands_default_when_factory_22_merged(tmp_path: Path):
    repos_yaml = _create_repos_yaml(tmp_path)
    strands = _flags(tmp_path, "strands")

    # flag strands + factory-22 merged => strands default
    eng = choose_engine(
        card="factory-19",
        data_class="O",
        merged_cards={"factory-22-strands-engine-fix"},
        repos_yaml_path=repos_yaml,
        flags_path=strands,
    )
    assert eng == "strands"

    # flag strands + factory-22 NOT merged => fallback hermes
    eng = choose_engine(
        card="factory-19",
        data_class="O",
        merged_cards=set(),
        repos_yaml_path=repos_yaml,
        flags_path=strands,
    )
    assert eng == "hermes"


def test_fallback_when_strands_broken(tmp_path: Path):
    repos_yaml = _create_repos_yaml(tmp_path)

    # strands marked broken => fallback hermes (flag strands)
    eng = choose_engine(
        card="factory-19",
        data_class="O",
        merged_cards={"factory-22"},
        strands_broken=True,
        repos_yaml_path=repos_yaml,
        flags_path=_flags(tmp_path, "strands"),
    )
    assert eng == "hermes"


def test_agy_allowed_for_class_o(tmp_path: Path):
    repos_yaml = _create_repos_yaml(tmp_path)

    eng = choose_engine(
        card="factory-20-docs",
        data_class="O",
        allowlist=["agy"],
        merged_cards={"factory-22"},
        repos_yaml_path=repos_yaml,
        flags_path=_flags(tmp_path, "strands"),
    )
    assert eng == "agy"


def test_hermes_flag_is_preferred_even_if_allowlist_omits_it(tmp_path: Path):
    repos_yaml = _create_repos_yaml(tmp_path)
    hermes = _flags(tmp_path, "hermes")

    # allowlist is "claude, strands" — hermes still wins
    eng = choose_engine(
        card="factory-19",
        data_class="O",
        allowlist=["claude", "strands"],
        merged_cards={"factory-22"},
        repos_yaml_path=repos_yaml,
        flags_path=hermes,
    )
    assert eng == "hermes"

    # no allowlist, factory-22 merged, strands healthy — still hermes
    eng = choose_engine(
        card="factory-19",
        data_class="O",
        merged_cards={"factory-22-strands-engine-fix"},
        repos_yaml_path=repos_yaml,
        flags_path=hermes,
    )
    assert eng == "hermes"

    # class O allowlist of only agy — honor it so the $0 budget gate can refuse
    eng = choose_engine(
        card="factory-20-docs",
        data_class="O",
        allowlist=["agy"],
        merged_cards={"factory-22"},
        repos_yaml_path=repos_yaml,
        flags_path=hermes,
    )
    assert eng == "agy"

    # paid-only claude likewise; a mixed local+paid list still gets hermes
    eng = choose_engine(
        card="factory-20-docs",
        data_class="O",
        allowlist=["claude"],
        merged_cards={"factory-22"},
        repos_yaml_path=repos_yaml,
        flags_path=hermes,
    )
    assert eng == "claude"
    eng = choose_engine(
        card="factory-20-docs",
        data_class="O",
        allowlist=["agy", "strands"],
        merged_cards={"factory-22"},
        repos_yaml_path=repos_yaml,
        flags_path=hermes,
    )
    assert eng == "hermes"


def test_hermes_flag_strands_only_when_allowlist_is_only_strands(tmp_path: Path):
    repos_yaml = _create_repos_yaml(tmp_path)
    eng = choose_engine(
        card="factory-19",
        data_class="O",
        allowlist=["strands"],
        merged_cards={"factory-22"},
        repos_yaml_path=repos_yaml,
        flags_path=_flags(tmp_path, "hermes"),
    )
    assert eng == "strands"


def test_is_strands_broken_helper(tmp_path: Path):
    jobs_dir = str(tmp_path / "jobs")
    os.makedirs(jobs_dir, exist_ok=True)
    assert not is_strands_broken(jobs_dir=jobs_dir)

    broken_file = os.path.join(jobs_dir, "strands.broken")
    with open(broken_file, "w") as f:
        f.write("broken\n")
    assert is_strands_broken(jobs_dir=jobs_dir)


def test_public_garvis_name_in_card_id_is_not_class_p(tmp_path: Path):
    """A factory card whose id contains 'garvis' is not class P unless it also
    names a remaining private repo such as garvis-memory, or the header says P."""
    repos_yaml = _create_repos_yaml(tmp_path)  # only ~/code/garvis-memory
    hermes = _flags(tmp_path, "hermes")
    assert is_class_p("factory-147-factory-garvis-recall-d", repos_yaml_path=repos_yaml) is False
    assert is_class_p("factory-147-factory-garvis-recall-e", repos_yaml_path=repos_yaml) is False
    assert is_class_p("factory-16-garvis-memory", repos_yaml_path=repos_yaml) is True
    # class O + paid-only allowlist can still return agy; a garvis-named factory card must too
    eng = choose_engine(
        card="factory-147-factory-garvis-recall-d",
        data_class="O",
        allowlist=["agy"],
        merged_cards=set(),
        repos_yaml_path=repos_yaml,
        flags_path=hermes,
    )
    assert eng == "agy"
