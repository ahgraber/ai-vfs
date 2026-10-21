"""The two guarantees of a transactional metadata store (storage ``MetadataTransactions``).

A store that claims to be transactional runs both checks.  ``check_transaction_atomicity``
takes one initialized store.  ``check_no_lost_update_on_locked_record`` takes two initialized
store instances over one database, as two processes would hold them.
"""

from __future__ import annotations

import asyncio
from typing import Any

from pyleak import no_task_leaks
import pytest
from tests.store_builders import create_file, make_version, utc_now

from vfs.errors import RetryableTransactionError

#: How long the check holds a block open while the other writer runs, in seconds.
_OTHER_WRITER_WINDOW = 0.2

#: Upper bound on each wait, so a store that fails before a checkpoint fails the check instead of hanging it.
_STEP_TIMEOUT = 10


async def check_transaction_atomicity(store: Any) -> None:
    """Atomicity: a block's writes all commit when it exits normally, and none is visible when it raises."""
    async with store.transaction():
        kept = await create_file(store, ns="ns", path="/kept.md")
        await store.put_version(version=make_version("ns", file_id=kept.id, num=1), expected_version=0)

    assert (await store.get_file(namespace_id="ns", path="/kept.md")).current_version_number == 1
    assert [version.version_number for version in (await store.list_versions(file_id=kept.id, limit=10))[0]] == [1]

    with pytest.raises(RuntimeError, match="abort"):
        async with store.transaction():
            created = await create_file(store, ns="ns", path="/atomic.md")
            await store.put_version(version=make_version("ns", file_id=created.id, num=1), expected_version=0)
            raise RuntimeError("abort")

    assert await store.get_file(namespace_id="ns", path="/atomic.md") is None
    assert await store.get_file_by_id(file_id=created.id) is None
    assert (await store.list_versions(file_id=created.id, limit=10))[0] == []


async def check_no_lost_update_on_locked_record(store: Any, *, other_store: Any) -> None:
    """No lost update: a block's write based on a locked record never hides another writer's change.

    The block locks file F at version 1 and then writes back the record it read, which sets the
    current-version pointer without a condition.  Meanwhile the other store publishes version 2
    of F.  The store may make the other writer wait until the block ends, or fail the block with
    ``RetryableTransactionError``.  It must not let the block's write commit over version 2, which
    would leave version 2 stored but not current.
    """
    created = await create_file(store, ns="ns", path="/locked.md")
    await store.put_version(
        version=make_version("ns", file_id=created.id, num=1, content_hash="v1"), expected_version=0
    )
    block_has_locked = asyncio.Event()
    release_block = asyncio.Event()

    async def block() -> None:
        try:
            async with store.transaction():
                [locked] = await store.lock_files_for_update(file_ids=[created.id])
                block_has_locked.set()
                await asyncio.wait_for(release_block.wait(), timeout=_STEP_TIMEOUT)
                await store.put_file(file=locked.model_copy(update={"updated_at": utc_now()}))
        finally:
            # A store that fails before the lock still releases the other writer; its error fails the check below.
            block_has_locked.set()

    async def other_writer() -> None:
        await asyncio.wait_for(block_has_locked.wait(), timeout=_STEP_TIMEOUT)
        await other_store.put_version(
            version=make_version("ns", file_id=created.id, num=2, content_hash="v2"), expected_version=1
        )

    async with no_task_leaks(action="raise"):
        block_task = asyncio.create_task(block())
        other_task = asyncio.create_task(other_writer())
        await asyncio.wait_for(block_has_locked.wait(), timeout=_STEP_TIMEOUT)
        await asyncio.sleep(_OTHER_WRITER_WINDOW)
        other_finished_first = other_task.done()
        release_block.set()
        block_error, other_error = await asyncio.wait_for(
            asyncio.gather(block_task, other_task, return_exceptions=True), timeout=_STEP_TIMEOUT
        )

    assert other_error is None, other_error
    assert block_error is None or isinstance(block_error, RetryableTransactionError), block_error
    assert not (block_error is None and other_finished_first), "the block committed over a change made after it read"
    current = await store.get_file_by_id(file_id=created.id)
    stored, _ = await store.list_versions(file_id=created.id, limit=10)
    assert current.current_version_number == max(version.version_number for version in stored)
