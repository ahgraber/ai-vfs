# `just docs …` recipes for the great-docs site.

set working-directory := '..'

[private]
default:
    @just --list docs

# Build the static docs site into great-docs/_site/.
build:
    uv run --group docs great-docs build

# Serve the docs locally with live reload.
preview:
    uv run --group docs great-docs preview
