## Python Style

Target Python 3.13+. Run `uv sync --extra dev`, `uv run pytest`, and `uv build`.

**Docstrings on the public API only.** `captain_hook/types.py` and other user-facing surfaces carry Google-style docstrings; they render into the docs site via Great Docs. Internal helpers get none. No comments except TODOs, non-obvious workarounds, or disabled code.

@STYLEGUIDE.md

## General Rules

**Mechanical linting.** `ruff check --fix` and `ruff format` handle formatting and lint churn; the `prek` commit hook re-runs them plus a warnings-only `ty` pass (`uvx prek install`).

**Testing.** Run `uv run pytest`. Use strict assertions and mock external boundaries while leaving the code under test real. NLP-dependent tests need the `en_core_web_sm` spaCy model and the `oewn:2025` wn lexicon provisioned, as in `.github/workflows/ci.yml`.

**Writing docs.** Use the `writing-docs` skill and run `slop-cop check <file> --lang=markdown` (Go binary; use `/slop-cop-check` if missing on PATH — never `uvx slop-cop`).

**Docs.** Any public API change must keep the docs build green: `uv sync --group docs`, then `uv run --with "git+https://github.com/yasyf/cc-skills@main#subdirectory=tools/gd-build" gd-build build` (the exact CI command — never bare `great-docs build`, which misses `docs/scripts/.gd-build/` and can hang pandoc #11687). Pass `GITHUB_TOKEN=$(gh auth token)` locally to avoid GitHub-Releases rate limits. New example hooks need both `docs/examples/<name>.py` and a sibling `.qmd` embedding it via `<!-- gd-embed: name.py -->`.

**Git.** Commits should be atomic and scoped. One logical change per commit.

**Releases.** Tagging `v*` triggers `.github/workflows/release-pypi.yml`, which builds, publishes to PyPI via trusted publishing, and cuts a GitHub release. The version comes from the tag. `release-tag.yml` pushes that tag itself at most hourly. When a push to `main` brings a non-bot commit since the newest `v*` tag, CI's `tested` job enables `release-hourly.yml`; its next run (minute 7) disables itself and dispatches `release-tag.yml`, which tags the next version and dispatches `release-pypi.yml`. So one release carries every merge of that hour, and an hour with nothing to release runs no job. To release a merge now, put `[release]` in its squash commit message (`gh pr merge --squash --subject "<title> [release]"`, or a commit message on the PR branch, which the squash body carries) or run `Release tag` by hand.
