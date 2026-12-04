"""factory-115: fixture-only doc tests for SETUP.md §1.1 headless snippets.

The CLT label pipeline is read out of docs/SETUP.md itself (the stages after
``softwareupdate --list 2>/dev/null``) and run against fixture text in both known
``softwareupdate --list`` forms, so reverting the sed in SETUP.md fails this test:

* ``* Label: Command Line Tools for Xcode-16.4``        (dash form, older macOS)
* ``* Label: Command Line Tools for Xcode 27.2-27.2``   (space form, macOS 27)

The SUDO_ASKPASS helper line is also read from SETUP.md and run in tmp_path, to check
the generated helper prints the password from the environment and holds no secret.
"""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

SETUP = Path(__file__).resolve().parents[1] / "docs" / "SETUP.md"

SAMPLE_DASH = (
    "Software Update Tool\n\n"
    "Finding available software\n"
    "Software Update found the following new or updated software:\n"
    "* Label: Command Line Tools for Xcode-16.3\n"
    "\tTitle: Command Line Tools for Xcode, Version: 16.3, Size: 900000KiB, Recommended: YES, \n"
    "* Label: Command Line Tools for Xcode-16.4\n"
    "\tTitle: Command Line Tools for Xcode, Version: 16.4, Size: 912345KiB, Recommended: YES, \n"
    "* Label: macOS Sequoia 15.6-24G84\n"
    "\tTitle: macOS Sequoia 15.6, Version: 15.6, Size: 5000000KiB, Recommended: YES, Action: restart, \n"
)

SAMPLE_SPACE = (
    "Software Update Tool\n\n"
    "Finding available software\n"
    "Software Update found the following new or updated software:\n"
    "* Label: Command Line Tools for Xcode 27.1-27.1\n"
    "\tTitle: Command Line Tools for Xcode 27.1, Version: 27.1, Size: 950000KiB, Recommended: YES, \n"
    "* Label: Command Line Tools for Xcode 27.2-27.2\n"
    "\tTitle: Command Line Tools for Xcode 27.2, Version: 27.2, Size: 960000KiB, Recommended: YES, \n"
)


def _clt_pipeline() -> str:
    """The shell pipeline SETUP.md feeds ``softwareupdate --list`` output through."""
    text = SETUP.read_text(encoding="utf-8")
    matches = re.findall(
        r"CLT_LABEL=\$\(softwareupdate --list 2>/dev/null \\\n\s*\|\s*(.+?)\)\n", text)
    assert len(matches) == 1, f"expected one CLT_LABEL snippet in SETUP.md, found {len(matches)}"
    return matches[0]


def _label(sample: str) -> str:
    res = subprocess.run(["/bin/bash", "-c", _clt_pipeline()], input=sample,
                         capture_output=True, text=True, check=True)
    return res.stdout.strip()


def test_clt_pipeline_is_extracted_from_setup():
    pipe = _clt_pipeline()
    assert pipe.startswith("sed -n ") and "tail -n 1" in pipe


def test_clt_label_dash_form():
    assert _label(SAMPLE_DASH) == "Command Line Tools for Xcode-16.4"


def test_clt_label_space_form():
    assert _label(SAMPLE_SPACE) == "Command Line Tools for Xcode 27.2-27.2"


def test_askpass_helper_prints_env_password_and_holds_no_secret(tmp_path):
    text = SETUP.read_text(encoding="utf-8")
    lines = [ln.strip() for ln in text.splitlines()
             if ln.strip().startswith("printf '#!/bin/sh") and '> "$HB_ASKPASS"' in ln]
    assert len(lines) == 1, "expected one askpass helper line in SETUP.md"
    assert "HB_SUDO_PASSWORD=" not in text and "HOMEbrew" not in text
    helper = tmp_path / "askpass"
    env = {"PATH": "/usr/bin:/bin", "HB_ASKPASS": str(helper)}
    subprocess.run(["/bin/sh", "-c", lines[0]], env=env, check=True)
    assert "s3cret" not in helper.read_text()
    os.chmod(helper, 0o700)
    out = subprocess.run([str(helper)], env={"HB_SUDO_PASSWORD": "s3cret pw"},
                         capture_output=True, text=True, check=True).stdout
    assert out == "s3cret pw\n"
