# `just notebook …` (alias `just nb …`) recipes for the notebook stack (notebook 02).
# They run `podman compose` when podman is on PATH, else `docker compose`, the same rule as the
# integration harness in tests/integration/conftest.py.

set working-directory := '..'

compose := `command -v podman >/dev/null && echo podman || echo docker` + ' compose -f notebooks/docker-compose.yaml'
bucket_name := 'aivfs-demo'

[private]
default:
    @just --list notebook

# Start the Postgres and RustFS containers.
up:
    {{ compose }} up -d --wait postgres rustfs

# Create the S3 bucket notebook 02 uses, with a SigV4-signed PUT from the host (the RustFS image
# has no S3 client). Safe to re-run: an existing bucket (409) counts as success.
bucket:
    #!/usr/bin/env bash
    set -euo pipefail
    creds='rustfsadmin:rustfsadmin' # gitleaks:allow (local RustFS defaults, set in docker-compose.yaml)
    status="$(curl -sS -o /dev/null -w '%{http_code}' --aws-sigv4 'aws:amz:us-east-1:s3' \
        --user "${creds}" -X PUT http://localhost:59000/{{ bucket_name }})"
    case "${status}" in
        200 | 409) echo "bucket {{ bucket_name }} is ready" ;;
        *) echo "creating bucket {{ bucket_name }} failed: HTTP ${status}" >&2; exit 1 ;;
    esac

# Start the optional MongoDB container.
mongo:
    {{ compose }} --profile mongo up -d --wait mongo

# Stop the stack and remove its volumes.
down:
    {{ compose }} --profile mongo down -v
