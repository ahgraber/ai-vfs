# `just notebook …` (alias `just nb …`) recipes for the notebook stack (notebook 02).
# They run `podman compose` when podman is on PATH, else `docker compose`, the same rule as the
# integration harness in tests/integration/conftest.py.

set working-directory := '..'

compose := `command -v podman >/dev/null && echo podman || echo docker` + ' compose -f notebooks/docker-compose.yaml'
bucket_name := 'aivfs-demo'

[private]
default:
    @just --list notebook

# Start the Postgres and MinIO containers.
up:
    {{ compose }} up -d --wait postgres minio

# Create the MinIO bucket notebook 02 uses. Run once after the first `up`.
bucket:
    {{ compose }} exec minio mc alias set demo http://localhost:9000 minioadmin minioadmin
    {{ compose }} exec minio mc mb -p demo/{{ bucket_name }}

# Start the optional MongoDB container.
mongo:
    {{ compose }} --profile mongo up -d --wait mongo

# Stop the stack and remove its volumes.
down:
    {{ compose }} --profile mongo down -v
