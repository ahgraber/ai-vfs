# `just test …` recipes. A bare `just test` runs `run`; pytest arguments go after a recipe name.

set working-directory := '..'

# Run the test suite, excluding `isolate` tests, e.g. `just test run -n auto -k paging`.
[positional-arguments]
run *ARGS:
    uv run pytest "$@"

# Run the `isolate` tests (subprocess lifecycle); these are incompatible with xdist.
[positional-arguments]
isolate *ARGS:
    uv run pytest -m isolate "$@"

# Run the integration suite; the session brings the compose stack up and tears it down.
[positional-arguments]
integration *ARGS:
    AIVFS_INTEGRATION=1 uv run pytest tests/integration "$@"
