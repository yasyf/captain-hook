from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node")


def node_supports_strip_types() -> bool:
    if NODE is None:
        return False
    raw = subprocess.run([NODE, "--version"], capture_output=True, text=True).stdout.strip()
    major, minor, *_ = (int(part) for part in raw.lstrip("v").split("."))
    return (major, minor) >= (22, 6)


@pytest.mark.skipif(
    not os.environ.get("CI") and not node_supports_strip_types(),
    reason="node >= 22.6 absent and CI unset",
)
def test_pi_extension_node_unit_suite() -> None:
    assert NODE is not None and node_supports_strip_types()
    test_file = ROOT / "tests" / "pi_extension.test.mjs"
    proc = subprocess.run(
        [NODE, "--test", "--experimental-strip-types", str(test_file)],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
