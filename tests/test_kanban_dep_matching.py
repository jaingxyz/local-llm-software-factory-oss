"""Tests: Dependency matching and header-limited allowlist rules."""
from factory.kanban.cards import is_dep_merged, parse_card_metadata


def test_never_agy_limited_to_header_lines():
    # Header comment with 'never agy' excludes agy
    header_spec = (
        "# factory-30 — component test\n"
        "allowlist: strands, hermes, agy\n"
        "Data class: O\n"
        "# Note: never agy allowed for this task\n"
        "\n"
        "Build:\n"
        "1. Write tests.\n"
    )
    meta1 = parse_card_metadata("factory-30", header_spec)
    assert "agy" not in meta1.engine_allowlist
    assert "hermes" in meta1.engine_allowlist
    assert "strands" in meta1.engine_allowlist

    # Non-header body text mentioning 'never agy' does NOT exclude agy
    body_spec = (
        "# factory-31 — component test\n"
        "allowlist: strands, hermes, agy\n"
        "Data class: O\n"
        "\n"
        "Build:\n"
        "1. In integration tests, never agy-profile this code.\n"
    )
    meta2 = parse_card_metadata("factory-31", body_spec)
    assert "agy" in meta2.engine_allowlist


def test_is_dep_merged_matches_full_card_names():
    # Exact full card name match
    assert is_dep_merged(
        "factory-21-auto-stall-recovery",
        {"factory-21-auto-stall-recovery"},
    )
    # Prefix matches full card name
    assert is_dep_merged(
        "factory-21",
        {"factory-21-auto-stall-recovery"},
    )
    # Full card name matches prefix in merged set
    assert is_dep_merged(
        "factory-21-auto-stall-recovery",
        {"factory-21"},
    )
    # Different full card names sharing same prefix do NOT match
    assert not is_dep_merged(
        "factory-21-feature-a",
        {"factory-21-feature-b"},
    )
    # Non-numeric card names
    assert is_dep_merged(
        "custom-service",
        {"custom-service-setup"},
    )
    assert not is_dep_merged(
        "custom-service-a",
        {"custom-service-b"},
    )
    # Card/ prefix stripping
    assert is_dep_merged(
        "card/factory-22-strands",
        {"factory-22-strands"},
    )
