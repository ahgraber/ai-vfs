# %% [markdown]
# # ai-vfs — Remote Backends Demo
#
# The same VFS API but constructed against **PostgreSQL + RustFS (S3)** from the demo
# Docker Compose stack in `notebooks/docker-compose.yaml`.
#
# **Run model:** open in VS Code Interactive or Jupyter and execute cells
# top-to-bottom with **Shift+Enter**.  Top-level `await` is handled by the kernel
# — do **not** call `asyncio.run()`.
#
# **Environment variables** — the imports cell below applies these demo defaults
# with `setdefault`, so real shell exports (or a different stack) take precedence:
# ```
# AIFS_METADATA_STORE_URI=postgresql://aivfs:aivfs@localhost:55432/aivfs
# AIFS_BLOB_STORE_URI=s3://aivfs-demo
# AWS_ACCESS_KEY_ID=rustfsadmin
# AWS_SECRET_ACCESS_KEY=rustfsadmin
# AWS_ENDPOINT_URL_S3=http://localhost:59000
# AWS_REGION=us-east-1
# ```

# %%
from __future__ import annotations

import asyncio
import importlib.util
import logging
import os
from urllib.parse import urlsplit

from vfs.models import FullTextMatchMode, SearchType

logging.basicConfig(level=logging.WARNING)

HAS_ASYNCPG: bool = importlib.util.find_spec("asyncpg") is not None
HAS_AIOBOTOCORE: bool = importlib.util.find_spec("aiobotocore") is not None

# Demo-stack credentials and connection environment. Applied with setdefault so a
# real shell export (or a different stack) wins. botocore reads AWS_* from the
# process environment when the S3 client is first created, so these must be set
# before the VFS is constructed below — otherwise the first write raises
# NoCredentialsError against the cached, credential-less client.
os.environ.setdefault("AIFS_METADATA_STORE_URI", "postgresql://aivfs:aivfs@localhost:55432/aivfs")
os.environ.setdefault("AIFS_BLOB_STORE_URI", "s3://aivfs-demo")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "rustfsadmin")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "rustfsadmin")
os.environ.setdefault("AWS_ENDPOINT_URL_S3", "http://localhost:59000")
os.environ.setdefault("AWS_REGION", "us-east-1")

# Connection parameters the cells below use; the defaults above match docker-compose.yaml.
_PG_URI = os.environ["AIFS_METADATA_STORE_URI"]
_S3_BUCKET = os.environ["AIFS_BLOB_STORE_URI"]
_S3_ENDPOINT = os.environ["AWS_ENDPOINT_URL_S3"]

# %% [markdown]
# ## Connectivity probe
#
# This cell checks that the notebook stack is reachable and that the optional async
# drivers are installed.  If anything is missing it prints clear actionable
# guidance and sets `services_ok = False`.
#
# **Start the stack before continuing** (see `notebooks/README.md`):
# ```
# just nb up
# ```
# One-time bucket bootstrap (run once after the first `up`):
# ```
# just nb bucket
# ```
#
# | Service    | Host port | Notes                    |
# |------------|-----------|--------------------------|
# | PostgreSQL | 55432     | `pg_trgm` FTS extension  |
# | RustFS API | 59000     | S3-compatible object store|
# | RustFS UI  | 59001     | browser console          |
#
# If this cell reports services are down, **stop here** — subsequent cells will
# fail with connection errors.


# %%
async def _tcp_ok(host: str, port: int) -> bool:
    """Return True when the TCP port accepts a connection within 2 s."""
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=2.0)
        writer.close()
        await writer.wait_closed()
    except (OSError, asyncio.TimeoutError):
        return False
    else:
        return True


def _host_port(url: str, *, default_port: int) -> tuple[str, int]:
    """Return the host and port a connection URL points at, for the TCP probe."""
    parts = urlsplit(url)
    return parts.hostname or "localhost", parts.port or default_port


async def _bucket_exists(bucket: str) -> bool:
    """Return True when S3 reports the bucket exists and the AWS_* credentials can reach it."""
    from aiobotocore.session import get_session
    from botocore.exceptions import ClientError

    # Endpoint, credentials, and region come from the AWS_* variables set above, as for the VFS.
    async with get_session().create_client("s3") as client:
        try:
            await client.head_bucket(Bucket=bucket)
        except ClientError:
            return False
    return True


# Probe the endpoints the VFS will use, so an exported override is checked too.
pg_host, pg_port = _host_port(_PG_URI, default_port=5432)
s3_host, s3_port = _host_port(_S3_ENDPOINT, default_port=443 if _S3_ENDPOINT.startswith("https") else 80)
pg_up = await _tcp_ok(pg_host, pg_port)
s3_up = await _tcp_ok(s3_host, s3_port)
bucket_name = urlsplit(_S3_BUCKET).netloc
bucket_ok = s3_up and HAS_AIOBOTOCORE and await _bucket_exists(bucket_name)

missing_services = []
if not pg_up:
    missing_services.append(f"postgres at {pg_host}:{pg_port}")
if not s3_up:
    missing_services.append(f"S3 at {s3_host}:{s3_port}")

missing_drivers = []
if not HAS_ASYNCPG:
    missing_drivers.append("asyncpg  →  uv sync --extra postgres")
if not HAS_AIOBOTOCORE:
    missing_drivers.append("aiobotocore  →  uv sync --extra s3")

if missing_services or missing_drivers or not bucket_ok:
    print("Notebook stack not fully available — stop here and fix before continuing.\n")
    if missing_services:
        print("Services not reachable:")
        for s in missing_services:
            print(f"  {s}")
        print("\nStart with:")
        print("  just nb up")
    if missing_drivers:
        print("\nMissing Python drivers:")
        for d in missing_drivers:
            print(f"  {d}")
    if s3_up and HAS_AIOBOTOCORE and not bucket_ok:
        print(f"\nBucket {bucket_name!r} not found. Create it with:")
        print("  just nb bucket")
    services_ok = False
else:
    print(f"Postgres  : reachable ({_PG_URI.rsplit('@', 1)[-1]})")
    print(f"RustFS    : reachable ({_S3_ENDPOINT}  bucket={_S3_BUCKET})")
    services_ok = True

# %% [markdown]
# ## Setup — remote VFS
#
# `VFSConfig` resolves adapters by URI scheme: `postgresql://` →
# `PostgresMetadataStore`, `s3://` → `S3BlobStore`.  Both are lazy-loaded so
# the driver import happens only when the URI prefix is recognized.
#
# **PostgreSQL schema:** the adapter never creates or changes its schema, and
# `initialize()` refuses a database that is not at the required revision.  The
# `ai-vfs-migrate` command (run in the next cell) applies the Alembic migrations,
# including `CREATE EXTENSION pg_trgm` (trigram REGEX) and the `tsvector` index
# (FULLTEXT); the role that runs it needs privileges to create the extension.

# %%
import subprocess
import sys

# `ai-vfs-migrate` reads AIFS_METADATA_STORE_URI, set above.  Running it through
# the kernel's interpreter finds it even when the venv's bin/ is not on PATH.
subprocess.run([sys.executable, "-c", "from vfs.migrate import main; main()"], check=True)

# %%
from vfs import VFS, VFSConfig

config = VFSConfig(
    metadata_store_uri=_PG_URI,
    blob_store_uri=_S3_BUCKET,
    otel_enabled=False,
    audit_log_enabled=False,
)
vfs = VFS(config)
await vfs.initialize()

ns = await vfs.create_namespace("remote-demo", principal_id="system")
admin = await vfs.create_principal("admin", principal_type="user")
await vfs.bootstrap_admin(principal_id=admin.id, namespace_id=ns.id)
await vfs.grant(
    grantor_id=admin.id,
    grantee_id=admin.id,
    namespace_id=ns.id,
    path_prefix="/",
    operations={"read", "write", "delete", "execute"},
)

ns_id = ns.id
admin_id = admin.id
print(f"namespace : {ns_id}")
print(f"admin     : {admin_id}")

# %% [markdown]
# ## Files & Versions — S3 blob round-trip
#
# The write path computes a BLAKE3 hash client-side, PUT the blob to RustFS via
# the S3 API, and records the version in Postgres.  Read resolves the hash from
# Postgres then GETs the blob from RustFS — a full round-trip through both backends.
# Try changing the content bytes and re-running both cells to watch versions
# accumulate in Postgres.

# %%
v1 = await vfs.write(
    "/remote/hello.txt",
    namespace_id=ns_id,
    data=b"Hello from S3!\n",
    principal_id=admin_id,
)
print(f"write v{v1.version_number}  hash={v1.content_hash[:12]}…  (blob stored in RustFS)")

# %%
content = await vfs.read(
    "/remote/hello.txt",
    namespace_id=ns_id,
    principal_id=admin_id,
)
print(f"read      : {content!r}")
# Prove the full Postgres → RustFS round-trip returned the original bytes.
round_trip_ok = content == b"Hello from S3!\n"
print(f"round-trip: content == original → {round_trip_ok}")

v2 = await vfs.write(
    "/remote/hello.txt",
    namespace_id=ns_id,
    data=b"Updated in S3!\n",
    principal_id=admin_id,
)
print(f"write v{v2.version_number}  hash={v2.content_hash[:12]}…  (new blob in RustFS)")

history = await vfs.versions(
    "/remote/hello.txt",
    namespace_id=ns_id,
    principal_id=admin_id,
)
print(f"versions  : {[(v.version_number, v.content_hash[:12] + '…') for v in history.items]}  (newest first)")

# %% [markdown]
# ## Search — Postgres FTS
#
# PostgreSQL uses `pg_trgm` for REGEX (trigram similarity index) and `tsvector`
# for FULLTEXT (ranking via `ts_rank`, which is not BM25).  Both are zero-blob-reads when the
# index is current.  Content is indexed inside each `write()` call atomically —
# no manual reindex needed on a fresh namespace.

# %%
await vfs.write(
    "/src/main.py",
    namespace_id=ns_id,
    data=b"def main():\n    print('hello postgres')\n",
    principal_id=admin_id,
)
await vfs.write(
    "/src/utils.py",
    namespace_id=ns_id,
    data=b"def helper():\n    return 42\n",
    principal_id=admin_id,
)
print("seeded /src/main.py and /src/utils.py  (REGEX demo)")

# A second, clearly-named corpus under /corpus/ for the FULLTEXT match-mode demo.
# It is laid out so the query "hello postgres" separates ALL from ANY: one doc has
# both terms, two have exactly one, and one has neither. Kept under /corpus/ so the
# REGEX cell above (scoped to /src/) is untouched.
await vfs.write(
    "/corpus/both.md",
    namespace_id=ns_id,
    data=b"hello there - this service stores its data in postgres\n",
    principal_id=admin_id,
)
await vfs.write(
    "/corpus/hello_only.md",
    namespace_id=ns_id,
    data=b"hello world, just a friendly greeting\n",
    principal_id=admin_id,
)
await vfs.write(
    "/corpus/postgres_only.md",
    namespace_id=ns_id,
    data=b"postgres handles the relational data layer\n",
    principal_id=admin_id,
)
await vfs.write(
    "/corpus/neither.md",
    namespace_id=ns_id,
    data=b"the quick brown fox jumps over the lazy dog\n",
    principal_id=admin_id,
)
print("seeded /corpus/{both,hello_only,postgres_only,neither}.md  (FULLTEXT demo)")

# %%
# REGEX via pg_trgm — zero blob reads when index is fresh.
regex_results = await vfs.search(
    r"def \w+\(\)",
    namespace_id=ns_id,
    scope="/src/",
    search_type=SearchType.REGEX,
    principal_id=admin_id,
)
print(f"REGEX 'def \\w+()':  {len(regex_results.items)} hit(s)")
for r in sorted(regex_results.items, key=lambda x: (x.path, x.line_number or 0)):
    print(f"  {r.path}:{r.line_number}  {r.match_context!r}")

# %% [markdown]
# ### FULLTEXT match modes — ALL vs ANY
#
# A multi-term FULLTEXT query can combine its terms two ways:
#
# - **`ALL`** (strict-AND, the **default**): a document must
#   contain **every** query term.  The result is the strict intersection.
# - **`ANY`** (ranked-OR union): a document matches if it contains **at least one**
#   query term.  The result is the union, `ts_rank`-ranked so documents matching more (or
#   rarer) terms rank above those matching only one.
#
# The cell below runs the **same** query — `"hello postgres"` — over the `/corpus/`
# set in both modes so the contrast is explicit: `ALL` returns only `both.md`
# (the one doc with both terms); `ANY` also surfaces `hello_only.md` and
# `postgres_only.md`, with `both.md` ranked first.

# %%
# FULLTEXT ts_rank — same multi-term query, both match modes, side-by-side.
ft_query = "hello postgres"
ft_all = await vfs.search(
    ft_query,
    namespace_id=ns_id,
    scope="/corpus/",
    search_type=SearchType.FULLTEXT,
    match_mode=FullTextMatchMode.ALL,
    principal_id=admin_id,
)
ft_any = await vfs.search(
    ft_query,
    namespace_id=ns_id,
    scope="/corpus/",
    search_type=SearchType.FULLTEXT,
    match_mode=FullTextMatchMode.ANY,
    principal_id=admin_id,
)


def _show_ft(label: str, results) -> None:
    """Print a labeled, relevance-ranked block for one match mode."""
    print(f"{label}:  {len(results.items)} hit(s)")
    for r in results.items:
        print(f"    {r.path}  score={r.score:.4f}")


print(f"FULLTEXT '{ft_query}'  (scope=/corpus/)\n")
_show_ft("ALL  (strict-AND intersection, default)", ft_all)
print()
_show_ft("ANY  (ranked-OR union)", ft_any)

# %% [markdown]
# ## Cleanup
#
# Close the VFS to release the asyncpg connection pool and the aiobotocore
# session cleanly.

# %%
await vfs.close()
print("remote VFS connections closed")
