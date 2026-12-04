"""cloud_cell off|approved|on: flag helper + cloud entrypoint gate (factory-46d-s8).

Covers the refuse/allow matrix for ``factory.flags.get_cloud_cell_flag`` /
``cloud_cell_allows`` and ``factory.cell.cloud.RefuseUnlessCloudApproved``,
including the kill switch winning over ``approved``/``on``, and that local
runtimes are not gated on cloud_cell.
"""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from factory import flags
from factory.cell import (
    InMemoryRuntime,
    RefuseUnlessCloudApproved,
    RefuseWhenKilled,
    check_cloud_cell,
)

REPO = Path(__file__).resolve().parent.parent
CAPS_OFF = "kill_switch: off\n"


def _flags(tmp_path: Path, text: str) -> str:
    p = tmp_path / "factory-flags.yaml"
    p.write_text(text)
    return str(p)


def _caps(tmp_path: Path, text: str = CAPS_OFF) -> str:
    p = tmp_path / "cost-caps.yaml"
    p.write_text(text)
    return str(p)


# ---------------------------------------------------------------------------
# Flag helper
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("text,expected", [
    ("cloud_cell: off\n", "off"),            # YAML 1.1 bool False
    ("cloud_cell: 'off'\n", "off"),
    ("cloud_cell: approved\n", "approved"),
    ("cloud_cell: APPROVED\n", "approved"),
    ("cloud_cell: ' approved '\n", "approved"),
    ("cloud_cell: on\n", "on"),              # YAML 1.1 bool True
    ("cloud_cell: 'on'\n", "on"),
    ("cloud_cell: true\n", "on"),
    ("cloud_cell: false\n", "off"),
    ("cloud_cell: yes-please\n", "off"),     # garbage
    ("cloud_cell: 1\n", "off"),
    ("cloud_cell:\n", "off"),                # null
    ("kill_switch: off\n", "off"),           # missing key
    ("{{{ not yaml", "off"),                 # unparsable
    ("- a list\n", "off"),                   # not a mapping
    ("", "off"),                             # empty file
])
def test_get_cloud_cell_flag_matrix(tmp_path, text, expected):
    path = _flags(tmp_path, text)
    assert flags.get_cloud_cell_flag(path) == expected
    assert flags.cloud_cell_allows(path) is (expected in ("approved", "on"))


def test_get_cloud_cell_flag_missing_file(tmp_path):
    missing = str(tmp_path / "nope.yaml")
    assert flags.get_cloud_cell_flag(missing) == "off"
    assert flags.cloud_cell_allows(missing) is False


def test_on_is_not_collapsed_and_prints_nothing(tmp_path, capsys):
    assert flags.get_cloud_cell_flag(_flags(tmp_path, "cloud_cell: on\n")) == "on"
    assert capsys.readouterr().err == ""


def test_committed_flag_stays_off():
    data = yaml.safe_load((REPO / "config" / "factory-flags.yaml").read_text())
    assert flags.get_cloud_cell_flag(str(REPO / "config" / "factory-flags.yaml")) == "off"
    assert data["cloud_cell"] is False  # bare `off`, not approved/on


@pytest.mark.parametrize("text,allowed,reason", [
    ("cloud_cell: off\n", False, "cloud_cell=off (not approved)"),
    ("cloud_cell: bogus\n", False, "cloud_cell=off (not approved)"),
    ("cloud_cell: approved\n", True, ""),
    ("cloud_cell: on\n", True, ""),
])
def test_check_cloud_cell(tmp_path, text, allowed, reason):
    assert check_cloud_cell(_flags(tmp_path, text)) == (allowed, reason)


# ---------------------------------------------------------------------------
# Cloud entrypoint gate
# ---------------------------------------------------------------------------

def _cloud(tmp_path: Path, flags_text: str, caps_text: str = CAPS_OFF,
           killed_file: bool = False):
    kill_file = tmp_path / "KILL"
    if killed_file:
        kill_file.touch()
    flags_path = _flags(tmp_path, flags_text)
    caps_path = _caps(tmp_path, caps_text)
    # The inner runtime gets a never-existing kill file and the same yaml so
    # any refusal observed comes from the cloud wrapper.
    inner = InMemoryRuntime(
        kill_file=str(tmp_path / "inner-KILL"),
        flags_path=flags_path, caps_path=caps_path,
    )
    return RefuseUnlessCloudApproved(
        inner, kill_file=str(kill_file), flags_path=flags_path, caps_path=caps_path,
    ), inner


@pytest.mark.parametrize("value", ["off", "bogus", ""])
def test_cloud_start_refused_unless_approved(tmp_path, value):
    rt, inner = _cloud(tmp_path, f"cloud_cell: {value}\nkill_switch: off\n")
    for result in (rt.start(), rt.scale_to(2)):
        assert result.success is False
        assert result.status == "refused"
        assert result.reason == "cloud_cell=off (not approved)"
    assert inner._started is False


def test_cloud_start_refused_when_flags_file_missing(tmp_path):
    caps = _caps(tmp_path)
    rt = RefuseUnlessCloudApproved(
        InMemoryRuntime(kill_file=str(tmp_path / "inner-KILL")),
        kill_file=str(tmp_path / "KILL"),
        flags_path=str(tmp_path / "missing.yaml"), caps_path=caps,
    )
    result = rt.start()
    assert result.status == "refused"  # missing flags file also counts as killed


@pytest.mark.parametrize("value", ["approved", "on"])
def test_cloud_start_allowed_when_approved_or_on(tmp_path, value):
    rt, inner = _cloud(tmp_path, f"cloud_cell: {value}\nkill_switch: off\n")
    result = rt.start()
    assert result.success is True and result.status == "started"
    assert inner._started is True
    assert rt.scale_to(2).success is True


@pytest.mark.parametrize("value", ["approved", "on"])
@pytest.mark.parametrize("trigger", ["file", "flags", "caps"])
def test_kill_switch_wins_over_cloud_cell(tmp_path, value, trigger):
    flags_text = f"cloud_cell: {value}\nkill_switch: {'on' if trigger == 'flags' else 'off'}\n"
    caps_text = "kill_switch: on\n" if trigger == "caps" else CAPS_OFF
    rt, inner = _cloud(tmp_path, flags_text, caps_text, killed_file=trigger == "file")
    for result in (rt.start(), rt.stop(), rt.scale_to(2), rt.scale_to_zero()):
        assert result.status == "refused"
        assert result.reason == "kill_switch=on (refused by runtime)"
    assert inner._started is False


def test_teardown_not_gated_on_cloud_cell(tmp_path):
    rt, inner = _cloud(tmp_path, "cloud_cell: off\nkill_switch: off\n")
    assert rt.stop().status == "stopped"
    assert rt.scale_to_zero().status == "stopped"


def test_slot_account_passes_through(tmp_path):
    rt, inner = _cloud(tmp_path, "cloud_cell: off\nkill_switch: off\n")
    assert repr(rt.get_slot_account()) == repr(inner.get_slot_account())


# ---------------------------------------------------------------------------
# Local runtimes are not gated on cloud_cell
# ---------------------------------------------------------------------------

def test_local_runtimes_start_with_cloud_cell_off(tmp_path):
    flags_path = _flags(tmp_path, "cloud_cell: off\nkill_switch: off\n")
    caps_path = _caps(tmp_path)
    kill_file = str(tmp_path / "KILL")
    mem = InMemoryRuntime(kill_file=kill_file, flags_path=flags_path, caps_path=caps_path)
    assert mem.start().status == "started"
    wrapped = RefuseWhenKilled(
        InMemoryRuntime(kill_file=kill_file, flags_path=flags_path, caps_path=caps_path),
        kill_file=kill_file, flags_path=flags_path, caps_path=caps_path,
    )
    assert wrapped.start().status == "started"


def test_local_launchd_runtime_has_no_cloud_cell_gate():
    import inspect

    from factory.cell import runtime

    assert "cloud_cell" not in inspect.getsource(runtime.LocalLaunchdRuntime)
    assert "cloud_cell" not in inspect.getsource(runtime.RefuseWhenKilled)
    assert "cloud_cell" not in inspect.getsource(runtime.InMemoryRuntime)
