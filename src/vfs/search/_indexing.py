"""Native text index maintenance behind ``VFS``: artifact derivation, reindex, and index profiles.

``IndexMaintenance`` reads ``meta.native_text_search()`` on every call and never holds the
capability, so it always sees the capability the store exposes at that moment.
"""

from __future__ import annotations

from datetime import datetime, timezone
import logging

from vfs.models import FileMeta, SearchArtifact, VersionMeta
from vfs.paging import DEFAULT_PAGE_SIZE
from vfs.protocols.blob import BlobStore
from vfs.protocols.metadata import MetadataStore
from vfs.protocols.search import NativeTextSearch

_log = logging.getLogger(__name__)


def decode_for_index(
    content: bytes,
    *,
    nts: NativeTextSearch,
    params_hash: str,
    namespace_id: str,
    path: str,
    content_hash: str,
) -> tuple[str | None, SearchArtifact | None]:
    """Decode ``content`` as UTF-8 for the native text index.

    Returns ``(text, None)`` for valid UTF-8.  Content that is not valid UTF-8 is not an error:
    the call logs a warning and returns ``(None, artifact)``, where ``artifact`` is the
    ``unsupported`` artifact to record under ``params_hash``.  The caller indexes the text and
    stores the artifact, inside the caller's transaction.
    """
    try:
        return content.decode("utf-8"), None
    except UnicodeDecodeError:
        _log.warning(
            "Content is not valid UTF-8; indexed as unsupported: namespace=%s path=%s content_hash=%s",
            namespace_id,
            path,
            content_hash,
        )
        return None, SearchArtifact(
            status="unsupported",
            schema_version=1,
            provider_key=nts.provider_key,
            provider_version="2",
            params_hash=params_hash,
            content_hash=content_hash,
            created_at=datetime.now(timezone.utc),
            storage="inline",
            error_code="decode_error",
            error_message="content is not valid UTF-8",
        )


def _stored_artifact(version: VersionMeta, *, provider_key: str) -> SearchArtifact | None:
    """Return the version's stored artifact for ``provider_key``; ``None`` when absent or malformed."""
    artifact_dict = version.search_meta.get(provider_key)
    if artifact_dict is None:
        return None
    try:
        return SearchArtifact.from_dict(artifact_dict)
    except (TypeError, ValueError):
        return None


class IndexMaintenance:
    """Derives and rebuilds native text artifacts and manages the native index profile."""

    def __init__(self, meta: MetadataStore, *, blob: BlobStore) -> None:
        self._meta = meta
        self._blob = blob

    async def serving_params_hash(self, nts: NativeTextSearch) -> str:
        """Return the params hash new artifacts use: the stored profile's, else the store default."""
        profile = await self._meta.get_index_profile(provider_key=nts.provider_key)
        return nts.params_hash if profile is None else profile[0]

    async def propagate_search_meta(self, source: VersionMeta, *, new_version_id: str, path: str) -> dict:
        """Return the ``search_meta`` for a new version that has ``source``'s content.

        When ``source`` holds a native artifact for its current content under an accepted params
        hash, the call returns ``source.search_meta`` unchanged.  Otherwise it indexes the content
        under the serving profile and adds the resulting artifact.  Without the capability the
        result is empty: an artifact that ``source`` kept from when the store had the capability
        is not copied, since nothing can serve it.  ``path`` is where the new version publishes;
        it names the file in the warning for content that is not valid UTF-8.
        """
        nts = self._meta.native_text_search()
        if nts is None:
            return {}
        accepted = await nts.accepted_params_hashes()
        artifact = _stored_artifact(source, provider_key=nts.provider_key)
        if artifact is not None and artifact.content_hash == source.content_hash and artifact.params_hash in accepted:
            return source.search_meta
        serving = await self.serving_params_hash(nts)
        content = await self._blob.get(content_hash=source.content_hash)
        text, derived = decode_for_index(
            content,
            nts=nts,
            params_hash=serving,
            namespace_id=source.namespace_id,
            path=path,
            content_hash=source.content_hash,
        )
        if text is not None:
            derived = await nts.index_text(
                version_id=new_version_id, content_hash=source.content_hash, params_hash=serving, text=text
            )
        return {**source.search_meta, nts.provider_key: derived.to_dict()}

    async def reindex(self, scope: str, *, namespace_id: str) -> int:
        """Backfill search metadata for the files in ``scope``; return the count of versions updated.

        Progress is saved after each page, so an interrupted run resumes after the last page
        it finished.
        """
        nts = self._meta.native_text_search()
        if nts is None:
            return 0
        serving = await self.serving_params_hash(nts)
        # A saved position is only valid for the profile it was indexing toward: after the
        # serving profile changes, files before it may be stale again.
        cursor_key = f"{namespace_id}:{scope}:{serving}"
        cursor = await self._meta.get_reindex_cursor(key=cursor_key)
        count = 0
        while True:
            files = await self._meta.list_files_for_reindex(
                namespace_id=namespace_id,
                scope=scope,
                after=cursor,
                limit=DEFAULT_PAGE_SIZE,
            )
            if not files:
                await self._meta.clear_reindex_cursor(key=cursor_key)
                return count
            for file in files:
                if await self._reindex_file(file, nts=nts, serving=serving):
                    count += 1
            cursor = files[-1].id
            await self._meta.set_reindex_cursor(key=cursor_key, cursor=cursor)
            if len(files) < DEFAULT_PAGE_SIZE:
                await self._meta.clear_reindex_cursor(key=cursor_key)
                return count

    async def _reindex_file(self, file: FileMeta, *, nts: NativeTextSearch, serving: str) -> bool:
        """Reindex the file's current version; return whether its search metadata was updated."""
        version = await self._meta.get_version(file_id=file.id)
        if version is None or version.is_tombstone:
            return False
        # Reindex converges on the serving profile: an artifact under an accepted previous
        # profile still serves searches, but reindex rewrites it so the old profile can retire.
        artifact = _stored_artifact(version, provider_key=nts.provider_key)
        if artifact is not None and artifact.is_usable(
            current_content_hash=version.content_hash,
            accepted_params_hashes={serving},
        ):
            return False
        # Content that could not be decoded as text stays undecodable while it is unchanged; a
        # ``failed`` artifact may come from a passing error, so it is derived again.
        if (
            artifact is not None
            and artifact.status == "unsupported"
            and artifact.content_hash == version.content_hash
            and artifact.params_hash == serving
        ):
            return False
        content = await self._blob.get(content_hash=version.content_hash)
        text, unsupported = decode_for_index(
            content,
            nts=nts,
            params_hash=serving,
            namespace_id=file.namespace_id,
            path=file.path,
            content_hash=version.content_hash,
        )
        if text is None:
            await self._meta.update_search_artifact(
                version_id=version.id, provider_key=nts.provider_key, artifact=unsupported
            )
        else:
            async with self._meta.transaction():
                artifact = await nts.index_text(
                    version_id=version.id, content_hash=version.content_hash, params_hash=serving, text=text
                )
                await self._meta.update_search_artifact(
                    version_id=version.id, provider_key=nts.provider_key, artifact=artifact
                )
        return True

    async def migrate_profile(self, provider_key: str, *, new_params_hash: str) -> None:
        """Begin a dual-profile migration with ``new_params_hash`` serving new writes."""
        _, serving, accepted = await self._require_profile(provider_key)
        # The accepted set holds only previously serving profiles still honored; readers add
        # the serving profile themselves, so an empty set means no migration is in progress.
        await self._meta.set_index_profile(
            provider_key=provider_key, serving=new_params_hash, accepted=(accepted | {serving}) - {new_params_hash}
        )

    async def retire_profile(self, provider_key: str, *, params_hash: str) -> None:
        """Retire a non-serving profile and delete its derived text artifacts.

        Raises:
            ValueError: ``params_hash`` is the serving profile, or the store has no native capability
                for ``provider_key``.
        """
        nts, serving, accepted = await self._require_profile(provider_key)
        if params_hash == serving:
            raise ValueError("cannot retire the serving index profile")
        await self._meta.set_index_profile(
            provider_key=provider_key, serving=serving, accepted=accepted - {params_hash}
        )
        await nts.delete_text_artifacts(content_hashes=[], retired_params_hashes=[params_hash])

    async def _require_profile(self, provider_key: str) -> tuple[NativeTextSearch, str, set[str]]:
        """Return the native capability with its serving and accepted params hashes.

        Raises:
            ValueError: The store has no native capability for ``provider_key``.
        """
        nts = self._meta.native_text_search()
        if nts is None or nts.provider_key != provider_key:
            raise ValueError(f"the NativeTextSearch capability for {provider_key} is not available")
        profile = await self._meta.get_index_profile(provider_key=provider_key)
        serving, accepted = (nts.params_hash, set()) if profile is None else profile
        return nts, serving, accepted
