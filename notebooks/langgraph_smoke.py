# %% [markdown]
# # ai-vfs — LangGraph mount + write gut-check (SMOKE TEST)
#
# **This file is a smoke test of the public surface from a LangGraph node, not a
# shipped integration.**
# It checks one thing: *does the same public `vfs` surface the pydantic-ai sample
# uses also plug into a LangGraph node without reaching for library internals?*
# If this ever needs `vfs.*` submodule imports to work, the library's public
# surface is missing something.
#
# It imports only the public `vfs` package surface. It is **not** part of the
# test suite and `langgraph` is not a project dependency; run it ad hoc only if
# you have `langgraph` installed (`uv run --with langgraph python
# notebooks/langgraph_smoke.py`).

# %%
from __future__ import annotations

import asyncio
import tempfile
from typing import TypedDict

from langgraph.graph import END, StateGraph

from vfs import VFS, ResourceLimits, VFSConfig


class MountState(TypedDict):
    """Graph state threaded between nodes."""

    namespace_id: str
    principal_id: str
    execute_output: str
    written: str


async def _make_vfs(tmp_dir: str) -> tuple[VFS, str, str]:
    config = VFSConfig(
        metadata_store_uri=f"sqlite:///{tmp_dir}/lg.db",
        blob_store_uri=f"file:///{tmp_dir}/blobs/",
        otel_enabled=False,
        audit_log_enabled=False,
        blob_cache_enabled=False,
    )
    vfs = VFS(config)
    await vfs.initialize()
    namespace = await vfs.create_namespace("langgraph", principal_id="system")
    admin = await vfs.create_principal("admin")
    await vfs.bootstrap_admin(principal_id=admin.id, namespace_id=namespace.id)
    agent = await vfs.create_principal("agent")
    await vfs.grant(
        grantor_id=admin.id,
        grantee_id=agent.id,
        namespace_id=namespace.id,
        path_prefix="/",
        operations={"read", "write", "execute"},
    )
    return vfs, namespace.id, agent.id


async def main() -> None:
    """Run a two-node graph: mount-and-execute, then native write through the mount."""
    with tempfile.TemporaryDirectory() as tmp_dir:
        vfs, namespace_id, principal_id = await _make_vfs(tmp_dir)
        try:

            async def mount_and_execute(state: MountState) -> MountState:
                result = await vfs.execute(
                    "21 * 2",
                    namespace_id=state["namespace_id"],
                    principal_id=state["principal_id"],
                    provider_name="monty",
                    resource_limits=ResourceLimits(timeout_seconds=10.0),
                    cwd="/",
                )
                return {**state, "execute_output": repr(result.output)}

            async def native_write(state: MountState) -> MountState:
                # The sandbox writes a file with plain native I/O through the governed mount.
                await vfs.execute(
                    "open('/note.txt', 'w').write('final\\n')",
                    namespace_id=state["namespace_id"],
                    principal_id=state["principal_id"],
                    provider_name="monty",
                    resource_limits=ResourceLimits(timeout_seconds=10.0),
                    cwd="/",
                )
                content = await vfs.read(
                    "/note.txt", namespace_id=state["namespace_id"], principal_id=state["principal_id"]
                )
                return {**state, "written": content.decode()}

            graph = StateGraph(MountState)
            graph.add_node("mount_and_execute", mount_and_execute)
            graph.add_node("native_write", native_write)
            graph.set_entry_point("mount_and_execute")
            graph.add_edge("mount_and_execute", "native_write")
            graph.add_edge("native_write", END)
            app = graph.compile()

            final = await app.ainvoke({"namespace_id": namespace_id, "principal_id": principal_id})
            print("execute output:", final["execute_output"])
            print("file written:", repr(final["written"]))
        finally:
            await vfs.close()


if __name__ == "__main__":
    asyncio.run(main())
