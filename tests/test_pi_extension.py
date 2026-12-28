from __future__ import annotations

import json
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
    version = subprocess.run([NODE, "--version"], capture_output=True, text=True).stdout.strip().lstrip("v")
    major, minor, *_ = (int(part) for part in version.split("."))
    return (major, minor) >= (22, 6)


def test_pi_package_manifest_declares_extension_and_skills() -> None:
    manifest = json.loads((ROOT / "package.json").read_text(encoding="utf-8"))
    assert "pi-package" in manifest["keywords"]
    pi_cfg = manifest["pi"]
    assert pi_cfg["extensions"] == ["./extensions/capt-hook.ts"]
    assert pi_cfg["skills"] == ["./captain_hook/skills"]
    for rel in (*pi_cfg["extensions"], *pi_cfg["skills"]):
        assert (ROOT / rel).exists(), f"missing pi manifest path: {rel}"


@pytest.mark.skipif(NODE is None and not os.environ.get("CI"), reason="node absent and CI unset")
@pytest.mark.skipif(
    NODE is not None and not node_supports_strip_types(),
    reason="node < 22.6 lacks --experimental-strip-types",
)
def test_pi_extension_node_unit_suite() -> None:
    assert NODE is not None
    proc = subprocess.run(
        [NODE, "--test", "--experimental-strip-types", str(ROOT / "tests" / "pi_extension.test.mjs")],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
