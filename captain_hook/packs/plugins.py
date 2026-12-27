"""Discovery of the pack shipped on each enabled plugin or package of a project.

A pack-shipping plugin or pi package carries its pack at the fixed path ``capt-hook/{pack.toml, hooks/}``
under its root; the dispatcher loads every enabled plugin or package whose root ships one. Claude Code's
roster is read from ``installed_plugins.json`` (or ``PI_CC_CLAUDE_PLUGINS_FILE``) and its settings stack;
pi's packages and local extension directories are read from the user and project ``settings.json`` files.

Pack load is all-or-nothing: a plugin advertising ``capt-hook/`` with a missing descriptor or hooks
dir raises rather than silently dropping guards. One plugin id may be installed at several scopes; the
highest-precedence scope governing the root wins (``local`` > ``project`` > ``user``), and two install
paths at the same scope of one project is a corrupt roster that raises :class:`PluginListError`.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from functools import cache
from pathlib import Path

from loguru import logger

from captain_hook.packs import manager
from captain_hook.util import reqenv
from captain_hook.util.fs import read_json
from captain_hook.util.paths import resolve_claude_config_dir, resolve_pi_config_dir

PLUGIN_ID = "captain-hook@captain-hook"
PACKS_ENV = "CAPT_HOOK_PACKS"
HOOK_COMMAND = re.compile(r'\b(?:capt-hookd?|hook)"? run\b')
SCOPE_PRECEDENCE = ("local", "project", "user")
GIT_SCHEMES = ("https://", "http://", "ssh://", "git://")
MANAGED_SETTINGS_DIRS = (
    Path("/Library/Application Support/ClaudeCode"),
    Path("/etc/claude-code"),
)


class PluginListError(Exception):
    """A plugin roster is unreadable or contradicts itself."""


@dataclass(frozen=True, slots=True)
class EnabledPlugin:
    id: str
    root: str
    scope: str | None = None
    project_path: str | None = None


def installed_plugins_path() -> Path:
    if explicit := reqenv.getenv("PI_CC_CLAUDE_PLUGINS_FILE"):
        return Path(os.path.expanduser(explicit))
    return resolve_claude_config_dir() / "plugins" / "installed_plugins.json"


def pi_settings_stack(root: Path) -> tuple[Path, ...]:
    """Pi settings files that declare packages and extensions for ``root``, user then project."""
    return (resolve_pi_config_dir() / "settings.json", root / ".pi" / "settings.json")


def local_settings_root(root: Path) -> Path:
    """The directory whose ``.claude/settings.local.json`` Claude Code uses for ``root``.

    Inside a git repository that is the repository root, and for a linked worktree the main
    checkout's root, found through the worktree's ``gitdir`` and its ``commondir`` without running
    git. Outside a repository, or when the repository root is the home directory, it is ``root``.
    """
    for base in (root, *root.parents):
        if (dotgit := base / ".git").is_dir():
            repo = base
            break
        if dotgit.is_file():
            gitdir = base / dotgit.read_text().removeprefix("gitdir:").strip()
            commondir = gitdir / "commondir"
            repo = (gitdir / commondir.read_text().strip()).resolve().parent if commondir.is_file() else base
            break
    else:
        return root
    return root if repo == Path.home() else repo


def settings_stack(root: Path) -> tuple[Path, ...]:
    """The settings files that decide enablement for ``root``, lowest precedence first.

    A ``settings.local.json`` an older Claude Code left in ``root`` is still read, beneath the one
    at :func:`local_settings_root`.
    """
    config = resolve_claude_config_dir()
    managed = (config, *MANAGED_SETTINGS_DIRS)
    return (
        config / "settings.json",
        root / ".claude" / "settings.json",
        *dict.fromkeys(
            (root / ".claude" / "settings.local.json", local_settings_root(root) / ".claude" / "settings.local.json")
        ),
        *(d / "managed-settings.json" for d in managed),
        *(p for d in managed for p in sorted((d / "managed-settings.d").glob("*.json"))),
    )


def enablement(root: Path) -> dict[str, bool]:
    """Each plugin id's ``enabledPlugins`` value for ``root``, the highest-precedence settings file winning."""
    merged: dict[str, bool] = {}
    for path in settings_stack(root):
        if isinstance(data := read_json(path), dict) and isinstance(enabled := data.get("enabledPlugins"), dict):
            merged.update((pid, value) for pid, value in enabled.items() if isinstance(value, bool))
    return merged


def wired(root: Path) -> bool:
    """Whether Claude Code calls capt-hook for ``root``: the plugin is enabled, or a settings file runs it as a hook."""
    if enablement(root).get(PLUGIN_ID, False):
        return True
    return any(
        isinstance(command := hook.get("command"), str) and HOOK_COMMAND.search(command) is not None
        for path in settings_stack(root)
        if isinstance(data := read_json(path), dict) and isinstance(events := data.get("hooks"), dict)
        for groups in events.values()
        if isinstance(groups, list)
        for group in groups
        if isinstance(group, dict) and isinstance(hooks := group.get("hooks"), list)
        for hook in hooks
        if isinstance(hook, dict)
    )


def parse_install(
    pid: str, entry: object, *, is_directory: Callable[[Path], bool] = Path.is_dir
) -> EnabledPlugin | None:
    if not isinstance(entry, dict) or not isinstance(path := entry.get("installPath"), str) or not path:
        logger.bind(id=pid).debug(f"skipping plugin install record without an installPath: {entry!r}")
        return None
    if not is_directory(Path(path)):
        return None
    scope = entry.get("scope")
    project = entry.get("projectPath")
    return EnabledPlugin(
        id=pid,
        root=path,
        scope=scope if isinstance(scope, str) else None,
        project_path=project if isinstance(project, str) and project else None,
    )


def scope_rank(scope: str | None) -> int:
    return SCOPE_PRECEDENCE.index(scope) if scope in SCOPE_PRECEDENCE else len(SCOPE_PRECEDENCE)


def governs(plugin: EnabledPlugin, root: Path, *, canonicalize: Callable[[Path], Path] = Path.resolve) -> bool:
    return plugin.project_path is None or canonicalize(Path(plugin.project_path)) == root


def pick_scoped(pid: str, entries: list[EnabledPlugin]) -> EnabledPlugin:
    """The install a plugin id resolves to: the highest-precedence scope, raising on a same-scope conflict."""
    roots_by_scope: dict[str | None, set[str]] = {}
    for plugin in entries:
        roots_by_scope.setdefault(plugin.scope, set()).add(plugin.root)
    for scope, roots in roots_by_scope.items():
        if len(roots) > 1:
            raise PluginListError(f"plugin {pid!r} has {len(roots)} install paths at scope {scope!r}: {sorted(roots)}")
    return min(entries, key=lambda p: scope_rank(p.scope))


def claude_enabled_plugins(root: Path) -> tuple[EnabledPlugin, ...]:
    if not (path := installed_plugins_path()).is_file():
        return ()
    data = read_json(path)
    if not isinstance(data, dict) or not isinstance(installs := data.get("plugins"), dict):
        raise PluginListError(f"{path} is not a Claude Code plugin roster")
    resolved = root.resolve()
    enabled = enablement(root)
    is_directory = cache(Path.is_dir)
    canonicalize = cache(Path.resolve)
    plugins: list[EnabledPlugin] = []
    for pid, entries in sorted(installs.items()):
        if not enabled.get(pid) or not isinstance(entries, list):
            continue
        governing = [
            plugin
            for entry in entries
            if (plugin := parse_install(pid, entry, is_directory=is_directory)) is not None
            and governs(plugin, resolved, canonicalize=canonicalize)
        ]
        if governing:
            plugins.append(pick_scoped(pid, governing))
    return tuple(plugins)


def parse_npm_package_name(spec: str) -> str | None:
    if not spec.startswith("npm:"):
        return None
    body = spec.removeprefix("npm:").strip()
    if not body:
        return None
    if body.startswith("@"):
        scope_name, sep, rest = body.partition("/")
        pkg_name = rest.partition("@")[0]
        return f"{scope_name}/{pkg_name}" if sep and pkg_name else None
    return body.partition("@")[0] or None


def parse_git_package_path(spec: str) -> tuple[str, str] | None:
    explicit_git = spec.startswith("git:")
    raw = spec.removeprefix("git:").strip()
    if not raw:
        return None
    if raw.startswith(GIT_SCHEMES):
        _, _, rest = raw.partition("://")
        authority, sep, path_part = rest.partition("/")
        if not sep:
            return None
        host = authority.rpartition("@")[2].partition(":")[0]
        repo_path = path_part.partition("@")[0]
    elif "@" in raw and ":" in raw and raw.index("@") < raw.index(":") and "/" not in raw.partition(":")[0]:
        _, _, after_at = raw.partition("@")
        host, sep, path_part = after_at.partition(":")
        if not sep:
            return None
        repo_path = path_part.partition("@")[0]
    elif explicit_git:
        host, sep, path_part = raw.partition("/")
        if not sep:
            return None
        repo_path = path_part.partition("@")[0]
    else:
        return None
    cleaned = repo_path.strip("/").removesuffix(".git")
    return (host, cleaned) if host and cleaned else None


def resolve_pi_package_source(source: str, settings_path: Path, base_dir: Path) -> Path | None:
    stripped = source.strip()
    if not stripped:
        return None
    if (npm_name := parse_npm_package_name(stripped)) is not None:
        return base_dir / "npm" / "node_modules" / npm_name
    if (git_parts := parse_git_package_path(stripped)) is not None:
        host, repo_path = git_parts
        return base_dir / "git" / host / repo_path
    candidate = Path(os.path.expanduser(stripped))
    return candidate if candidate.is_absolute() else settings_path.parent / candidate


def resolve_pi_extension_source(entry: str, settings_path: Path) -> Path | None:
    stripped = entry.strip()
    if not stripped or stripped[0] in "!-+" or any(ch in stripped for ch in "*?["):
        return None
    if parse_npm_package_name(stripped) is not None or parse_git_package_path(stripped) is not None:
        return None
    candidate = Path(os.path.expanduser(stripped))
    return candidate if candidate.is_absolute() else settings_path.parent / candidate


def pi_enabled_plugins(root: Path) -> tuple[EnabledPlugin, ...]:
    user_dir = resolve_pi_config_dir()
    project_dir = root / ".pi"
    layers = (
        (user_dir / "settings.json", user_dir, "user", None),
        (project_dir / "settings.json", project_dir, "project", str(root)),
    )
    by_id: dict[str, EnabledPlugin] = {}
    for settings_path, base_dir, scope, project_path in layers:
        data = read_json(settings_path)
        if not isinstance(data, dict):
            continue
        candidates: list[Path] = []
        if isinstance(packages := data.get("packages"), list):
            for entry in packages:
                source = entry if isinstance(entry, str) else entry.get("source") if isinstance(entry, dict) else None
                if isinstance(source, str) and (resolved := resolve_pi_package_source(source, settings_path, base_dir)):
                    candidates.append(resolved)
        if isinstance(extensions := data.get("extensions"), list):
            for entry in extensions:
                if isinstance(entry, str) and (resolved := resolve_pi_extension_source(entry, settings_path)):
                    candidates.append(resolved)
        for candidate in candidates:
            if not candidate.is_dir():
                continue
            directory = candidate.resolve()
            pid = f"{plugin_name(directory)}@pi"
            by_id[pid] = EnabledPlugin(id=pid, root=str(directory), scope=scope, project_path=project_path)
    return tuple(by_id[pid] for pid in sorted(by_id))


def merge_plugins(
    primary: tuple[EnabledPlugin, ...],
    secondary: tuple[EnabledPlugin, ...],
) -> tuple[EnabledPlugin, ...]:
    if not secondary:
        return primary
    if not primary:
        return secondary
    seen_roots = {Path(plugin.root).resolve() for plugin in primary}
    seen_pack_names = {plugin_id_name(plugin.id) for plugin in primary if has_plugin_pack(plugin)}
    extra = tuple(
        plugin
        for plugin in secondary
        if Path(plugin.root).resolve() not in seen_roots
        and not (has_plugin_pack(plugin) and plugin_id_name(plugin.id) in seen_pack_names)
    )
    return (*primary, *extra)


def enabled_plugins(root: Path) -> tuple[EnabledPlugin, ...]:
    from captain_hook.harness.registry import current_provider

    claude = claude_enabled_plugins(root)
    pi = pi_enabled_plugins(root)
    return merge_plugins(pi, claude) if current_provider() == "pi" else merge_plugins(claude, pi)


def plugin_pack_root(plugin: EnabledPlugin) -> Path:
    """The fixed ``capt-hook/`` dir under a plugin's install root — present iff the plugin ships a pack."""
    return Path(plugin.root) / manager.PLUGIN_PACK_DIRNAME


def has_plugin_pack(plugin: EnabledPlugin) -> bool:
    return plugin_pack_root(plugin).is_dir()


def plugin_repository(plugin: EnabledPlugin) -> str | None:
    """The ``repository`` url from ``.claude-plugin/plugin.json`` or ``package.json``, or ``None``.

    Routing-only (a hook-misfire fix PR's destination), never a load gate, so an absent or unreadable
    manifest is fail-soft — a missing repository just leaves a misfire repo-local.
    """
    root = Path(plugin.root)
    if (data := read_json(root / ".claude-plugin" / "plugin.json")) is not None:
        if isinstance(repo := data.get("repository"), str) and repo:
            return repo
    if (pkg := read_json(root / "package.json")) is not None:
        match pkg.get("repository"):
            case str(repo) if repo:
                return repo.removeprefix("git+")
            case {"url": str(url)} if url:
                return url.removeprefix("git+")
    return None


def resolve_plugin_pack(plugin: EnabledPlugin) -> manager.ResolvedPack:
    """Load the pack at ``<plugin.root>/capt-hook/{pack.toml, hooks/}``.

    All-or-nothing: a ``capt-hook/`` dir missing its ``pack.toml`` or ``hooks/`` raises
    :class:`~captain_hook.packs.manager.PackError`, never silently dropping the plugin's guards.
    """
    pack_root = plugin_pack_root(plugin)
    descriptor = pack_root / manager.PACK_DESCRIPTOR
    hooks = pack_root / manager.HOOKS_DIRNAME
    if not descriptor.is_file():
        raise manager.PackError(
            f"plugin {plugin.id!r} ships {manager.PLUGIN_PACK_DIRNAME}/ without a {manager.PACK_DESCRIPTOR}"
        )
    if not hooks.is_dir():
        raise manager.PackError(
            f"plugin {plugin.id!r} ships {manager.PLUGIN_PACK_DIRNAME}/ without a {manager.HOOKS_DIRNAME}/ dir"
        )
    return manager.ResolvedPack(
        manager.PluginPack(plugin_id=plugin.id, root=plugin.root, repository=plugin_repository(plugin)),
        hooks,
        manager.PackDescriptor.load(descriptor),
    )


def resolve_plugin_packs(root: Path) -> list[manager.ResolvedPack]:
    """Resolve the pack each of ``root``'s enabled plugins ships, in plugin-id order.

    A plugin with no ``capt-hook/`` dir merely consumes packs and is skipped. A plugin advertising a
    malformed one raises (all-or-nothing).
    """
    return [resolve_plugin_pack(plugin) for plugin in enabled_plugins(root) if has_plugin_pack(plugin)]


def plugin_id_name(plugin_id: str) -> str:
    name, sep, _ = plugin_id.rpartition("@")
    return name if sep and name else plugin_id


def plugin_name(root: Path) -> str:
    for manifest in (root / ".claude-plugin" / "plugin.json", root / "package.json"):
        if (data := read_json(manifest)) is not None and isinstance(name := data.get("name"), str) and name:
            return name
    return root.name


def inline_plugins(dirs: Sequence[Path]) -> tuple[EnabledPlugin, ...]:
    by_name: dict[str, EnabledPlugin] = {}
    for directory in dirs:
        if not (directory / manager.PLUGIN_PACK_DIRNAME).is_dir():
            continue
        name = plugin_name(directory)
        by_name[name] = EnabledPlugin(id=f"{name}@inline", root=str(directory), scope="session")
    return tuple(by_name.values())


def resolve_inline_plugin_packs(dirs: Sequence[Path]) -> list[manager.ResolvedPack]:
    return [resolve_plugin_pack(plugin) for plugin in inline_plugins(dirs)]


def session_packs() -> tuple[str, ...] | None:
    """The packs a session limits itself to with ``CAPT_HOOK_PACKS``, ``os.pathsep``-separated, or ``None``.

    Each entry is an enabled plugin's id or the absolute path of a plugin directory, such as one a
    session loads with ``--plugin-dir`` or ``-e``. A session that names its packs loads only those, plus
    the mandatory hooks of :data:`~captain_hook.packs.manager.GUARD_PACKS`: no other builtin, no other
    plugin's pack and no repo ``.claude/hooks``.
    """
    value = reqenv.getenv(PACKS_ENV)
    return tuple(entry for entry in value.split(os.pathsep) if entry) if value else None


def resolve_session_packs(root: Path, selection: tuple[str, ...]) -> list[manager.ResolvedPack]:
    """Resolve each entry of a :func:`session_packs` selection, raising on one that names no plugin."""
    enabled = {plugin.id: plugin for plugin in enabled_plugins(root)}
    resolved: list[manager.ResolvedPack] = []
    for entry in selection:
        if (plugin := enabled.get(entry)) is None:
            directory = Path(entry)
            has_manifest = (directory / ".claude-plugin" / "plugin.json").is_file()
            has_pack = (directory / manager.PLUGIN_PACK_DIRNAME).is_dir()
            if not directory.is_absolute() or not (has_manifest or has_pack):
                raise manager.PackError(
                    f"{PACKS_ENV} entry {entry!r} is neither an enabled plugin id nor a plugin directory"
                )
            plugin = EnabledPlugin(id=f"{plugin_name(directory)}@{directory.name}", root=entry)
        resolved.append(resolve_plugin_pack(plugin))
    return resolved
