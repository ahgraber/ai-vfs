# ai-vfs task runner. Run `just` to list recipes and modules, and `just --list <module>` to list
# a module's recipes. Module recipes live in just/ and run from the repository root.
#
# Requires: uv, prek (check), bun (demo frontend), curl (notebook bucket), and a compose CLI with
# a running container runtime (integration tests, notebook stack).

# List available recipes and modules.
default:
    @just --list

# Install the project with every optional extra; the integration tests need the storage drivers.
sync:
    uv sync --all-extras

# Lint and format only changed files (uncommitted vs HEAD, plus untracked).
check:
    #!/usr/bin/env bash
    set -eo pipefail
    files=()
    while IFS= read -r -d '' f; do files+=("$f"); done < <(git diff -z --name-only --diff-filter=d HEAD; git ls-files -z --others --exclude-standard)
    if [ "${#files[@]}" -eq 0 ]; then echo "no changed files to check"; exit 0; fi
    prek run --files "${files[@]}"

# Tests: `just test`, `just test run -n auto`, `just test isolate`, `just test integration`.
mod test 'just/test.just'

# Docs site: `just docs build`, `just docs preview`.
mod docs 'just/docs.just'

# Demo app: `just demo build`, `just demo backend`, `just demo frontend`.
mod demo 'just/demo.just'

# Notebook stack (alias `nb`): `just notebook up`, `just nb bucket`, `just nb down`.
mod notebook 'just/notebook.just'

[private]
mod nb 'just/notebook.just'

# Releases with uv-ship: `just release dry minor`, `just release next minor`.
mod release 'just/release.just'
