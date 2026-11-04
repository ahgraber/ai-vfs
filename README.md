# ai-vfs

ai-vfs gives AI agents a file system inside your web application, without a container per session.

An agent reads, writes, searches, and runs code on its files as it would on a disk.
The files live in a database and an object store that the application already runs, so one application process serves many agents and users.
Code that the agent writes runs in an interpreter inside that process: Monty for Python, just-bash for Bash.
That code can reach only the files the agent may use.
Every write creates a version, so a change can be undone.

## Install

ai-vfs is not on PyPI (yet).
Install it from GitHub:

```bash
uv add "ai-vfs @ git+https://github.com/ahgraber/ai-vfs"
```

The default install keeps file metadata in SQLite and file content on the local disk.
Extras add other stores and code execution:

| Extra       | Adds                                      |
| ----------- | ----------------------------------------- |
| `postgres`  | PostgreSQL metadata store                 |
| `mongo`     | MongoDB metadata store                    |
| `s3`        | S3-compatible blob store                  |
| `monty`     | Python sandbox                            |
| `just-bash` | Bash sandbox                              |
| `codemode`  | both sandboxes, and pydantic-ai code mode |

```bash
uv add "ai-vfs[postgres,s3,codemode] @ git+https://github.com/ahgraber/ai-vfs"
```

A PostgreSQL database needs `ai-vfs-migrate` before first use and after every upgrade.
The API reference starts at `VFS` on the documentation site (see [Documentation](#documentation)).
ai-vfs emits OpenTelemetry traces and metrics; the [telemetry guide](user_guide/telemetry.qmd) describes them and how to receive them.

## Try the demos

Clone the repository and install the code-mode extras:

```bash
git clone https://github.com/ahgraber/ai-vfs
cd ai-vfs
uv sync --extra codemode
```

### Chat demo

A web chat with an agent that works in a VFS, next to a live view of its files and their versions.
It needs [just](https://just.systems), [bun](https://bun.sh), and a local OpenAI-compatible model server, such as LM Studio, Ollama, or mlx, at `OPENAI_BASE_URL`.

```bash
just demo build
just demo backend
# open http://127.0.0.1:7171
```

[`demo/README.md`](demo/README.md) lists the settings, such as the model name and the agent's tools.

### Notebooks

[`notebooks/01_vfs_tour.py`](notebooks/01_vfs_tour.py) walks through the API on SQLite and local files, with no other services.
Open it in VS Code and run the cells in order.
[`notebooks/README.md`](notebooks/README.md) describes the other notebooks, how to run them in Jupyter, and the PostgreSQL and RustFS (S3) stack that the remote-store notebook uses.

## References

- [Inspiration](docs/inspiration.md): writing and projects that shaped the design.
- [Prior art](docs/prior-art.md): related projects, possible dependencies and integrations, and collaborative editing.

## Documentation

For user-facing docs and API reference, this project uses [great-docs](https://posit-dev.github.io/great-docs/), configured in `great-docs.yml`.
The `docs` dependency group installs great-docs and the [Quarto](https://quarto.org) CLI (`quarto-cli`, with its own pandoc), so no system install is needed; `uv run --group docs` installs the group on first use.

Run a local docs server:

```bash
just docs preview
```

Build static docs:

```bash
just docs build
```

Build output is written to `great-docs/_site/`.

For self-hosted Docat packaging and upload handoff, see `docs/docat-handoff.md`.

## AI Disclosure

This project uses spec-driven development to allow AI coding assistance to work on well-specified features.
See the `sdd-*` family of [ahgraber/skills: Agent skills](https://github.com/ahgraber/skills).

## Contributing

Contributions and fixes are welcome.
Please open issues or pull requests with clear descriptions and tests where appropriate.

Development tasks run through [just](https://just.systems).
Run `just` to list the recipes and modules, and `just --list <module>` to list a module's recipes:

```bash
just sync                # install the project with every optional extra
just test                # run the test suite; `just test run -n auto` passes pytest arguments
just test integration    # run the integration suite against a compose stack
just check               # run the pre-commit hooks on changed files
```

### Releasing

This project uses [uv-ship](https://github.com/floRaths/uv-ship) to manage releases; it is in the `dev` dependency group.
To cut a release:

```bash
# do a dry run first!
just release dry <major | minor | patch>

# if everything looks good, ship it
just release next <major | minor | patch>
```

This bumps the version in `pyproject.toml`, updates `CHANGELOG`, commits, tags, and pushes.
See `[tool.uv-ship]` in `pyproject.toml` for configuration.
