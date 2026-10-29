# `just demo …` recipes for the demo app (see demo/README.md).

set working-directory := '..'

[private]
default:
    @just --list demo

# Build the frontend into demo/backend/static/.
build:
    cd demo/frontend && bun install && bun run build

# Run the server on :7171; it serves the built frontend.
backend:
    uv run python -m demo.backend

# Run the frontend dev server on :5173 with hot reload; it proxies /api to the backend.
frontend:
    cd demo/frontend && bun run dev
