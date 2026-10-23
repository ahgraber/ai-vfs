"""Stores: the metadata and blob stores behind the VFS, and how to add one.

The VFS keeps file records, versions, permissions, and the audit log in a metadata store, and
file content in a blob store.  The URI in :class:`VFSConfig` selects each store by its scheme:
``metadata_store_uri`` (``AIFS_METADATA_STORE_URI``) for the metadata store and
``blob_store_uri`` (``AIFS_BLOB_STORE_URI``) for the blob store.  A URI with any other scheme
raises ``ValueError`` when you create the VFS.

| URI                                                        | Store                     | Kind     | Extra                |
| ---------------------------------------------------------- | ------------------------- | -------- | -------------------- |
| ``sqlite:///``                                             | ``SQLiteMetadataStore``   | metadata | none                 |
| ``postgresql://``, ``postgres://``, ``postgresql+asyncpg://`` | ``PostgresMetadataStore`` | metadata | ``ai-vfs[postgres]`` |
| ``mongodb://``, ``mongodb+srv://``                         | ``MongoMetadataStore``    | metadata | ``ai-vfs[mongo]``    |
| a directory path, or a ``file:///`` URI                    | ``LocalFSBlobStore``      | blob     | none                 |
| ``s3://``                                                  | ``S3BlobStore``           | blob     | ``ai-vfs[s3]``       |

A ``file:`` URI names an absolute directory, as RFC 8089 defines: ``file:///data/blobs/`` is
``/data/blobs/``.  A plain path such as ``./aifs_blobs/`` names a directory under the working
directory.  The VFS refuses a ``file:`` URI with a ``.`` or ``..`` segment, a path that begins
with ``//``, or a host other than ``localhost``, and its error gives the spelling to use.

The SQLite and local-file stores need no extra and are the defaults.  A store that needs an
extra loads when you create the VFS.  If the extra is missing, creating the VFS raises ``ImportError``
with the ``pip install 'ai-vfs[<extra>]'`` command to run.  A PostgreSQL database must be
migrated with ``ai-vfs-migrate`` before the store starts.

REGEX and FULLTEXT search use the metadata store's text index.  The PostgreSQL store always has
one.  The SQLite store has one when SQLite's FTS5 extension sets it up at start; otherwise REGEX
reads files directly and FULLTEXT is unavailable.  The MongoDB store has none.

A blob store other than the local directory store is wrapped in a local cache by default.  Set
``blob_cache_enabled`` in :class:`VFSConfig` to turn the cache on or off.

To write a store, implement the protocols on the ``protocols`` page: ``MetadataStore`` for a
metadata store and ``BlobStore`` for a blob store.  A metadata store may also offer the optional
``NativeTextSearch`` capability through ``native_text_search()``.  The VFS takes only a
:class:`VFSConfig`, not a store instance, so the VFS can use a new store only when its scheme is
added to the adapter tables in ``vfs.stores._adapters``.

See Also:
    protocols: the contracts a store implements.
    migrate: the ``ai-vfs-migrate`` command.
    VFSConfig: the store URIs and cache settings.
"""
