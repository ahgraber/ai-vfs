# Prior art: rollback, deletion, and undo in versioned stores

Surveyed 2026-10-17 by a research agent with no access to this repository.
Each factual claim cites its source; the synthesis at the end is inference.
Not verified: Time Machine/APFS, Btrfs, Perforce, XTDB, Notion, Confluence, Bolt, E2B, how Google Docs treats later versions after a restore, and the text of Sun's 2002 paper.

## Restore semantics

Most systems with several writers or an audit need restore by appending a new version:

- Git: `git revert` records new commits that reverse earlier ones; `reset --hard` and `restore --source` discard uncommitted changes. <https://git-scm.com/docs/git-revert>
- Mercurial: `hg backout` prepares a new changeset with the effect of a revision undone. <https://www.mercurial-scm.org/help/commands/backout>
- Subversion: a reverse merge applies a changeset backward, then you commit it. <https://svnbook.red-bean.com/en/1.7/svn.branchmerge.basicmerging.html>
- S3: copying an old version in place makes it current and preserves every version; the other documented method permanently deletes the newer versions. <https://docs.aws.amazon.com/AmazonS3/latest/userguide/RestoringPreviousVersions.html>
- Azure Blob: every write creates a version, previous versions are immutable, and `Undelete Blob` never promotes a version to current; you copy an old version to make it current. <https://learn.microsoft.com/en-us/azure/storage/blobs/versioning-overview>
- MediaWiki: a revert creates a new version of the page. <https://www.mediawiki.org/wiki/Manual:Reverts>
- Fossil: adds supplemental records rather than removing or changing existing ones. <https://fossil-scm.org/home/doc/trunk/www/rebaseharm.md>
- Datomic: `as-of` and `history` are read-time views; nothing is overwritten. <https://docs.datomic.com/reference/filters.html>

Systems that move a pointer back serve one user or destroy history on purpose:

- ZFS: `zfs rollback -r` destroys every snapshot newer than the target. <https://openzfs.github.io/openzfs-docs/man/master/8/zfs-rollback.8.html>
- Claude Code `/rewind`: does not track Bash changes or edits from other sessions. <https://code.claude.com/docs/en/checkpointing>
- Cursor checkpoints: local, separate from Git, revert files only. <https://cursor.com/docs/agent/chat/checkpoints>

Some branch: Replit makes new work after a rollback an alternate branch of history (<https://docs.replit.com/replitai/checkpoints-and-rollbacks>); CouchDB keeps conflicting revisions as a tree with a deterministic winner (<https://docs.couchdb.org/en/stable/replication/conflicts.html>).

## Deletion in a version history

- S3: a delete marker is a version with no data and becomes current; a plain GET returns 404; deleting again without a version ID puts another marker; you undelete by deleting the marker. <https://docs.aws.amazon.com/AmazonS3/latest/userguide/DeleteMarker.html>, <https://docs.aws.amazon.com/AmazonS3/latest/userguide/ManagingDelMarkers.html>
- Azure: deleting the current version needs the delete permission; deleting a previous version needs a separate, stronger permission. <https://learn.microsoft.com/en-us/azure/storage/blobs/versioning-overview>
- CouchDB: a delete is a new revision with `_deleted: true`; tombstones stay in the tree.
- Subversion: a deleted path still exists in earlier revisions, and `svn copy path@REV` restores it with its history.
- MediaWiki: delete, undelete, and rollback are separate rights. <https://www.mediawiki.org/wiki/Manual:User_rights>
- No surveyed system has a first-class "roll back to a deleted state": returning a file to deleted is a fresh delete, which needs delete permission.

## Linear and graph undo

- Linear stack: a new edit after undo clears the redo stack. <https://arxiv.org/html/2404.11308v1>
- Undo as an edit (Emacs): undo commands are themselves recorded, so nothing is lost. <https://www.gnu.org/software/emacs/manual/html_node/emacs/Undo.html>
- Undo tree (Vim): undone changes become a branch, navigated by count or time. <https://vimhelp.org/undo.txt.html>
- Selective and collaborative undo: Prakash and Knister (TOCHI 1994) let users undo their own operations and handle conflicts with others' later operations (<https://dl.acm.org/doi/10.1145/198425.198427>); Sun (TOCHI 2002) treats undo as a concurrent inverse (<https://dl.acm.org/doi/10.1145/586081.586085>).
- CRDT undo (Stewen and Kleppmann, PaPoC 2024): local undo, appended as a restore operation; redo is an undo of an undo; an undo concurrent with another write keeps both values; Miro blocks undo when a remote change hits the same value. <https://arxiv.org/html/2404.11308v1>
- Yjs UndoManager tracks only local or origin-tagged transactions. <https://docs.yjs.dev/api/undo-manager>
- Event sourcing: reversal needs the event to store everything needed to reverse it (<https://martinfowler.com/eaaDev/EventSourcing.html>); compensating transactions that restore an original state can overwrite concurrent changes, and steps should be idempotent, resumable, and auditable (<https://learn.microsoft.com/en-us/azure/architecture/patterns/compensating-transaction>).

## Synthesis for ai-vfs (inference)

1. Restore by appending a version that records what it restored; never move a head pointer.
2. Returning a file to a deleted state is a new tombstone authorized as a delete; erasing history, if ever offered, needs a separate, stronger right.
3. Model undo linearly as compensating journal entries that point at what they reverse; redo is an undo of an undo.
4. Design against:
   - lost updates: check that each file's current version is still the one the entry produced, and refuse on a mismatch;
   - partial multi-file undo: make it atomic, or resumable and idempotent;
   - untracked side effects: an undo is only as complete as what the journal records;
   - retention pruning: an entry can outlive the content it needs, so fail with an explicit error;
   - undo that deletes newer versions;
   - undo across principals: default to the caller's own operations, and require explicit authority for another principal's.
