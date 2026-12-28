from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
GENERATED = frozenset(
    {
        ROOT / "captain_hook" / "langs.py",
        ROOT / "captain_hook" / "guard_literal.py",
        ROOT / "captain_hook" / "resource_defaults.py",
        ROOT / "capt_hook_client" / "guard_literal.py",
    }
)


def package_sources() -> list[Path]:
    return [
        path
        for pkg in ("captain_hook", "capt_hook_client")
        for path in (ROOT / pkg).rglob("*.py")
        if path not in GENERATED
    ] + list((ROOT / "extensions").rglob("*.ts"))


def test_the_package_stays_within_its_line_budget() -> None:
    total = sum(len(path.read_text(encoding="utf-8").splitlines()) for path in package_sources())
    assert total <= 61880


def test_pi_extension_stays_within_its_line_budget() -> None:
    extension = ROOT / "extensions" / "capt-hook.ts"
    assert len(extension.read_text(encoding="utf-8").splitlines()) <= 387
