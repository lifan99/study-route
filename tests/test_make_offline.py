"""Check Make's actual recipe environments without running a model or a build."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

MAKE = shutil.which("make")


@pytest.mark.skipif(not MAKE or os.name != "posix", reason="requires Make and a POSIX shell")
@pytest.mark.parametrize("target", ["check-python", "check", "check-evals", "acceptance"])
@pytest.mark.parametrize("inherited", [False, True])
def test_only_acceptance_enables_live_checks(tmp_path, target, inherited):
    # Replace the recipe shell, including the shell used by prerequisites. No recipe runs.
    probe = tmp_path / "record"
    probe.write_text(
        'case "$*" in\n'
        '  *"STUDYROUTE_LIVE_MODEL_TEST=1"*"-m pytest"*) echo pytest=1 ;;\n'
        '  *"-m pytest"*) echo "pytest=$STUDYROUTE_LIVE_MODEL_TEST" ;;\n'
        "esac\n"
    )
    env = {"PATH": os.defpath}
    if inherited:
        env["STUDYROUTE_LIVE_MODEL_TEST"] = "1"
    makefile = Path(__file__).resolve().parents[1] / "Makefile"
    result = subprocess.run(
        [MAKE, "-s", "-f", str(makefile), "SHELL=/bin/sh ./record", target],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.splitlines() == ["pytest=1" if target == "acceptance" else "pytest="]
