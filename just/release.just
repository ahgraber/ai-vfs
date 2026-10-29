# `just release …` recipes. uv-ship reads its settings from [tool.uv-ship] in pyproject.toml.
# BUMP is major, minor, patch, or stable; add `--pre-release` with alpha, beta, rc, post, or dev
# after it.

set working-directory := '..'

[private]
default:
    @just --list release

# Show the project version, latest release tags, and installed tool versions.
status:
    uv run uv-ship status

# Show the changelog entries the next release would add.
log:
    uv run uv-ship log --latest

# Preview a release without changing anything, e.g. `just release dry minor`.
[positional-arguments]
dry BUMP *ARGS:
    uv run uv-ship --dry-run next "$@"

# Bump the version, update CHANGELOG.md, commit, tag, and push, e.g. `just release next minor`.
[positional-arguments]
next BUMP *ARGS:
    uv run uv-ship next "$@"

# Release an explicit version, e.g. `just release version 1.0.0`.
version VERSION:
    uv run uv-ship version {{ VERSION }}
