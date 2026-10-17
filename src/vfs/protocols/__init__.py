"""Protocols: the contracts a third party implements to plug a store or a sandbox into the VFS.

Each protocol is structural: a class needs no base class, only the methods.  Every protocol
method takes every parameter by keyword, with the names the protocol uses.

- :class:`MetadataStore` holds every record except file content: files, versions, grants, and
  audit events.  A metadata store can also offer the optional :class:`NativeTextSearch`
  capability, which lets the store answer REGEX and FULLTEXT searches from an index.
- :class:`BlobStore` holds file content, addressed by content hash.
- :class:`ExecutionProvider` runs code in a sandbox over the VFS.  It receives a :class:`FsPort`,
  the file system the sandbox mounts, and a set of shell verbs.  :class:`VFS` finds a provider by
  name in a fixed registry, so a new provider needs a row in that registry.
- :class:`FsPort` is the async, whole-file, path-based file system that every provider mounts.
  Every operation goes through a session, so permissions and the audit log apply.

To write a store, start with :class:`MetadataStore` or :class:`BlobStore`, then see ``stores``
for the URI schemes that select a store.  To write an execution provider, start with
:class:`ExecutionProvider`.

See Also:
    protocols.metadata: the metadata store contract.
    protocols.blob: the blob store contract.
    protocols.search: the native text search capability.
    protocols.fs_port: the file system a sandbox mounts.
    ExecutionProvider: the sandbox contract.
    stores: the shipped stores and their URI schemes.
"""
