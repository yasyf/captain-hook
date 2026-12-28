"""Load the hook pack each published yasyf plugin ships, at its latest release, against this tree.

Outside the default suite: CI's ``published-packs`` job runs it by path, since it downloads the
packs from GitHub.
"""

from __future__ import annotations

import io
import json
import tarfile
import urllib.request
from pathlib import Path

import pytest

from captain_hook.app import _state
from captain_hook.loader import discover_pack
from captain_hook.packs import plugins

OWNER = "yasyf"
RELEASED = ("cc-context", "cc-guides", "cc-inbox", "cc-notes", "cc-present", "cc-skills", "cc-slack")
UNRELEASED = ("cc-unichat", "getaway")


def published_ref(repo: str) -> str:
    with urllib.request.urlopen(f"https://github.com/{OWNER}/{repo}/releases/latest", timeout=60) as response:
        url = response.geturl()
    tag = url.partition(f"/{OWNER}/{repo}/releases/tag/")[2]
    if repo in UNRELEASED:
        assert not tag, f"{repo} now publishes release {tag}; move it to RELEASED"
        return "HEAD"
    assert tag, f"{repo} has no latest release ({url})"
    return tag


def fetch(repo: str, ref: str, into: Path) -> Path:
    with urllib.request.urlopen(f"https://codeload.github.com/{OWNER}/{repo}/tar.gz/{ref}", timeout=120) as response:
        payload = response.read()
    with tarfile.open(fileobj=io.BytesIO(payload), mode="r:gz") as archive:
        archive.extractall(into, filter="data")
    (top,) = into.iterdir()
    return top


def subdir_roots(checkout: Path, into: Path) -> list[Path]:
    manifest = json.loads((checkout / ".claude-plugin" / "marketplace.json").read_text())
    sources = [entry["source"] for entry in manifest["plugins"] if isinstance(entry["source"], dict)]
    assert all(s["source"] == "git-subdir" for s in sources), sources
    roots = []
    for index, source in enumerate(sources):
        repo = source["url"].removesuffix(".git").removeprefix(f"https://github.com/{OWNER}/")
        assert "/" not in repo, f"git-subdir source outside {OWNER}: {source['url']}"
        (dest := into / f"subdir-{index}").mkdir()
        roots.append(fetch(repo, source["ref"], dest) / source["path"])
    return roots


@pytest.mark.parametrize("repo", [*RELEASED, *UNRELEASED])
def test_published_pack_hooks_load(repo: str, tmp_path: Path, isolate_modules: None) -> None:
    (release := tmp_path / "release").mkdir()
    checkout = fetch(repo, published_ref(repo), release)
    marketplace = json.loads((checkout / ".claude-plugin" / "marketplace.json").read_text())["name"]
    roots = [*plugins.plugin_roots(checkout), *subdir_roots(checkout, tmp_path)]
    packs = [
        plugins.resolve_plugin_pack(plugin)
        for root in roots
        if plugins.has_plugin_pack(
            plugin := plugins.EnabledPlugin(id=f"{plugins.plugin_name(root)}@{marketplace}", root=str(root))
        )
    ]
    assert packs, f"{repo} ships no capt-hook pack at its published ref"
    for pack in packs:
        before = len(_state.hooks)
        discover_pack(pack.name, pack.path)
        assert len(_state.hooks) > before or _state.load_errors, f"{pack.pack_id} registered no hooks"
    assert [f"{e.pack}: {Path(e.source).name}: {type(e.exc).__name__}: {e.exc}" for e in _state.load_errors] == []
