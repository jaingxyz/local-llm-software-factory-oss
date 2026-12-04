"""Card 29: decision-file parsing and validation (offline)."""
import os

import pytest

from factory.inbox.schema import InboxError, expand_card_refs, load_decision, parse_text, validate


@pytest.fixture
def tasks(tmp_path):
    d = tmp_path / "tasks"
    d.mkdir()
    for name in ["factory-20-widgets", "factory-31", "factory-25-x"] + [f"factory-18{c}" for c in "abcdefgh"]:
        (d / f"{name}.md").write_text(f"# {name}\n")
    (d / "factory-20-widgets.claude-review.md").write_text("review\n")
    return str(d)


def test_parse_yaml_and_markdown_front_matter_and_fence():
    assert parse_text("release: [factory-20]\n", ".yaml") == {"release": ["factory-20"]}
    assert parse_text("---\nhold: factory-31\n---\n# note\n", ".md") == {"hold": "factory-31"}
    md = "# Decision\nSome prose.\n\n```yaml\norder: sequential\nrelease: [factory-20]\n```\n"
    assert parse_text(md, ".md") == {"order": "sequential", "release": ["factory-20"]}


@pytest.mark.parametrize("text,ext,why", [
    ("release: [factory-20", ".yaml", "invalid YAML"),
    ("- release\n", ".yaml", "mapping"),
    ("just prose\n", ".md", "no front matter"),
    ("---\nrelease: x\n", ".md", "closing"),
    ("release: x\n", ".sh", "unsupported file type"),
    ("!!python/object/apply:os.system ['true']\n", ".yaml", "invalid YAML"),
])
def test_parse_errors(text, ext, why):
    with pytest.raises(InboxError, match=why):
        parse_text(text, ext)


def test_range_expansion():
    assert expand_card_refs(["factory-20", "factory-18a..18c"], "release") == [
        "factory-20", "factory-18a", "factory-18b", "factory-18c"]
    assert expand_card_refs("factory-08..10", "release") == ["factory-08", "factory-09", "factory-10"]
    assert expand_card_refs("factory-1, factory-2", "hold") == ["factory-1", "factory-2"]
    for bad in ["factory-18h..18a", "factory-18a..19b", "factory-1..100", "factory-1..x", "../etc/passwd", "factory-1;rm -rf"]:
        with pytest.raises(InboxError):
            expand_card_refs([bad], "release")


def test_validate_resolves_short_names_and_ranges(tasks):
    d = validate({"release": ["factory-20", "factory-18a..18h"], "order": "sequential", "rebase_to": "main",
                  "note": "from grok"}, tasks)
    assert d.release[0] == "factory-20-widgets"
    assert d.release[1:] == [f"factory-18{c}" for c in "abcdefgh"]
    assert d.order == "sequential" and d.rebase_to == "main"
    assert d.info == {"note": "from grok"}


@pytest.mark.parametrize("data,why", [
    ({"release": ["factory-20"], "run": "rm -rf ~"}, "unknown key"),
    ({"note": "hi"}, "no action"),
    ({"release": ["factory-99"]}, "unknown card factory-99"),
    ({"release": ["factory-20"], "order": "random"}, "order: must be one of"),
    ({"release": ["factory-20"], "rebase_to": "evil; rm"}, "rebase_to: must be one of"),
    ({"order": "sequential"}, "applies to release"),
    ({"release": ["factory-20"], "hold": ["factory-20-widgets"]}, "both released"),
    ({"release": []}, "empty list"),
    ({"release": {"a": 1}}, "expected a card"),
    ({"hold": [1]}, "card name"),
    ({"release": ["factory-20"], "note": ["x"]}, "plain text"),
])
def test_validate_rejects(tasks, data, why):
    with pytest.raises(InboxError, match=why):
        validate(data, tasks)


def test_ambiguous_short_name(tasks):
    open(os.path.join(tasks, "factory-20-other.md"), "w").close()
    with pytest.raises(InboxError, match="ambiguous"):
        validate({"release": "factory-20"}, tasks)


def test_load_decision_file_limits(tasks, tmp_path):
    big = tmp_path / "big.yaml"
    big.write_text("note: " + "x" * 70000 + "\nrelease: factory-31\n")
    with pytest.raises(InboxError, match="too large"):
        load_decision(str(big), tasks)
    binf = tmp_path / "bin.yaml"
    binf.write_bytes(b"\xff\xfe\x00release")
    with pytest.raises(InboxError, match="UTF-8"):
        load_decision(str(binf), tasks)
    ok = tmp_path / "ok.yml"
    ok.write_text("hold: [factory-31]\n")
    assert load_decision(str(ok), tasks).hold == ["factory-31"]
