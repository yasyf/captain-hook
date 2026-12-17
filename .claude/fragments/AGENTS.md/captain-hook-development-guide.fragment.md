# captain-hook Development Guide

Declarative hook framework for Claude Code, spanning a Python package, a Go daemon,
and a Swift helper app. Published to PyPI as `capt-hook`; the CLI is `capt-hook`, run
as `uvx capt-hook`.

## Repository Structure

```
captain-hook/
├── captain_hook/       # The Python package — events, conditions, primitives, transcript, CLI
│   └── skills/         # Bundled Claude Code skills — single source for wheel + plugin
├── capt_hook_client/   # Stdlib-only client the signed helper execs into; must not import captain_hook
├── cmd/capt-hookd/     # Go entrypoint for the capt-hookd daemon binary
├── internal/hookd/     # Go daemon implementation — scheduling, worker pool, host sessions
├── internal/wireproto/ # Worker wire protocol, Go half; stdlib-only so it builds on Linux
├── helper/             # Swift app (XcodeGen project) — the signed macOS helper and its widget
├── stress/             # Adversarial stress-test scenarios and drivers; excluded from release artifacts
├── bench/              # Dispatch-latency and execve-count benchmark harness
├── tests/              # Pytest suite (unit, integration, e2e install)
├── docs/               # Great Docs content (Quarto .qmd) — published to GitHub Pages
│   ├── examples/       # Self-contained example hooks (*.py) + their doc pages (*.qmd)
│   └── tutorial/_src/  # TypeScript build inputs for the tutorial's in-browser emulator + compiler
├── .github/            # CI (pytest, go test, wheel smoke test), docs deploy, and release workflows
├── .claude/            # This repo's own hook wiring, settings, and the fragments this guide renders from
├── .claude-plugin/     # Marketplace manifest publishing this repo's skills as a Claude Code plugin
├── .cursor-plugin/     # Native Cursor plugin manifest pointing at bundled skills and Cursor hooks
├── hooks/              # Native Cursor hooks configuration (`cursor-hooks.json`)
├── pi-plugin/          # pi frontend extension bridging pi events to the Protocol v1 worker
├── .superset/          # Superset devbox config for this repo
├── go.mod / go.sum     # Go module for capt-hookd and its daemon internals
├── hatch_build.py      # Hatchling build hook — regenerates the ast-grep language tables
├── great-docs.yml      # Great Docs config: curated API reference, sections, CLI docs
├── AGENTS.md           # This file — shared conventions
└── README.md           # Project overview
```

`make` is the one local entrypoint across all four: the Python wheel, the Go binaries,
the Swift helper app, and the tutorial's TypeScript bundles (exercised through
`tests/test_tutorial_parity.py`'s `node --test` suites). It runs `build test` and
fails the moment any one of them does; `make python-test`, `go-test`, or
`helper-test` isolate a single one.

Great Docs generates the API reference with Griffe from the root `captain_hook/__init__.py` re-exports (curated in `great-docs.yml`, not from `__all__`, which just mirrors the re-exports for `import *`) and the CLI reference from the Click app. Example hooks in `docs/examples/*.py` embed into their `.qmd` pages via `<!-- gd-embed: name.py -->` markers that `docs/scripts/embed_examples.py` expands at pre-render, and carry inline `tests = {...}` runnable with `capt-hook --hooks docs/examples test`.

This repo's own hooks run `"$CLAUDE_PROJECT_DIR"/.venv/bin/hook` directly, wired by the committed `.claude/settings.json` hooks block. That stdlib shim execs the fixed signed host at `~/Applications/Captain Hook.app/Contents/Helpers/capt-hookd`. There is no project daemon. The only fallback is a one-shot local evaluation of a mandatory event the host never answered, using this build's installed Python runtime. After a dependency change, run `uv sync --extra dev` and rebuild/install the same-version app so its workers load the updated dependencies. The review machinery needs no wiring of its own: async `run <Event>` dispatch natively fires the enrollment-gated reviewer on `SessionStart`/`SessionEnd` and the throttled sweep on `Stop`. (Consumer repos get the same shim through the plugin's shipped `hooks.json`.)
