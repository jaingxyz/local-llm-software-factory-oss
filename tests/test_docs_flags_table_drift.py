"""factory-55a audit contract: the flags table in docs/design/flags-and-kill-switch.md
lists every flag in config/factory-flags.yaml with its current value, and renders as
one contiguous markdown table (single leading '|', no blank lines inside)."""
from __future__ import annotations

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
DOC = ROOT / "docs" / "design" / "flags-and-kill-switch.md"
FLAGS = ROOT / "config" / "factory-flags.yaml"


def _yaml_flags() -> dict[str, str]:
    data = yaml.safe_load(FLAGS.read_text())
    out = {}
    for k, v in data.items():
        if k == "version":
            continue
        out[k] = {True: "on", False: "off"}.get(v, str(v))
    return out


def _table_lines() -> list[str]:
    lines = DOC.read_text().splitlines()
    start = next(i for i, l in enumerate(lines) if l.startswith("| # | Flag name"))
    block = []
    for l in lines[start:]:
        if not l.strip():
            break
        block.append(l)
    return block


def test_table_is_well_formed_and_contiguous():
    block = _table_lines()
    for l in block:
        assert l.startswith("| ") or l.startswith("|-"), f"bad row prefix: {l[:40]!r}"
        assert not l.startswith("||"), f"double leading pipe: {l[:40]!r}"
    # no orphan rows after a blank line (they would render as raw pipe text)
    lines = DOC.read_text().splitlines()
    end = lines.index(block[-1]) + 1
    for l in lines[end:]:
        if l.startswith("#"):
            break
        assert not l.lstrip().startswith("|"), f"orphan row outside table: {l[:40]!r}"


def test_every_yaml_flag_listed_with_current_default():
    rows = {}
    for l in _table_lines()[2:]:
        cells = [c.strip() for c in re.split(r"(?<!\\)\|", l)[1:-1]]
        name = cells[1].strip("`")
        default = re.match(r"`([^`]+)`", cells[3]).group(1)
        rows[name] = default
    flags = _yaml_flags()
    assert set(rows) == set(flags)
    for name, val in flags.items():
        assert rows[name] == val, f"{name}: doc={rows[name]} yaml={val}"
