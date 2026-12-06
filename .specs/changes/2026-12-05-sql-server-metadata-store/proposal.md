# Proposal: SQL Server Metadata Store

## Intent

Some organizations that could adopt ai-vfs run only Microsoft databases, and their IT departments do not approve PostgreSQL.
Today ai-vfs offers no relational metadata backend for such an organization, so it cannot deploy ai-vfs on an approved database without losing search over file content.
This change adds a metadata store for SQL Server 2025, Azure SQL Database, and Azure SQL Managed Instance, with native text search on the database's own Full-Text Search.
It also lowers the FULLTEXT contract so that a store whose full-text index updates after commit can implement native text search, and it makes every store state the longest path it can hold.

## User Stories

### Story: run-on-approved-database

As an operator embedding ai-vfs in a product at an organization that runs only Microsoft databases, I want to keep ai-vfs metadata in SQL Server 2025 or Azure SQL, so that I can deploy ai-vfs on the database my IT department already approves and operates, and the workspace behaves as it does on the other backends.

Ladders to the north star: "Portable, embeddable, no lock-in.
One contract from local dev to enterprise backends."

### Story: grep-on-sql-server

As an agent working in an ai-vfs workspace stored in SQL Server, I want REGEX and FULLTEXT search over file content, so that I can find files by what they contain, as I can on SQLite and PostgreSQL.

Ladders to the north star: "an agent can read, write, search, and run code over files it owns" and "Filesystem interface, code-mode interaction" (search is the agent's `grep`).

## Scope

**In scope:**

- file-operations: a path that holds NUL or a character that cannot be encoded as UTF-8 is malformed and is rejected with `ValueError`, and a path that holds a control character (U+0001 to U+001F) or has a segment ending with a space is refused with `PathRefusedError`; both happen before any permission check or storage access, on every store.
- storage: a SQL Server metadata store that implements the full MetadataStore protocol and is transactional.
- storage: exact string identity on every store: paths, grant path prefixes, principal and namespace identifiers, and display names compare equal only when every character matches, and path order is UTF-8 byte order.
  Identifiers and display names follow the same character rule as paths, and the migration command refuses a database that holds a string the rule rejects.
- storage: no character of a path prefix acts as a pattern character, including in the path prefixes of read rules.
- storage: a path limit that each store reports through the protocol (`None` when it has no limit), a file-name limit derived from it so a displaced file can always move to the trash, and `PathRefusedError` for a path a store cannot hold.
  This applies to every store, so PostgreSQL refuses an overlong path with `PathRefusedError` in place of a driver error.
- storage: a migration command and store startup that refuse a database without a feature or version the store requires, and a store that refuses to start when its full-text index does not update itself.
- storage: selection of the SQL Server store from an `mssql` URI, an optional `mssql` dependency extra, and an actionable error when the ODBC driver is missing.
- storage: native text search storage on SQL Server, and a FULLTEXT contract that allows the word-token representation to reflect a commit after a delay.
  REGEX keeps reflecting a commit at commit on every store.
- search: the FULLTEXT indexing-delay allowance in `ColdIndexFailsLoud`, the scope-sized REGEX cost of a store without a substring index in `SearchResultPaging`, and a SQL Server column in the dispatch matrix.

**Out of scope:**

- SQL Server 2019 and SQL Server 2022, and Azure SQL Managed Instance on an update policy other than SQL Server 2025 or Always-up-to-date.
- A text search on SQL Server built from adapter-owned index tables.
  The change uses the database's own Full-Text Search.
- A signal that tells a caller when the full-text index has processed a write.
  Under continuous writes from many users no caller can act on it.
- A time bound on the indexing delay.
  SQL Server does not guarantee one.
- Changes to the SQLite, PostgreSQL, or MongoDB behavior that a caller can observe, except four: PostgreSQL refuses a path it cannot hold with `PathRefusedError`; every store refuses a path, identifier, or display name with NUL, a control character, an unencodable character, or a trailing space as malformed; the migration command refuses a database that holds such a string; every store reports its path limit.
- A change to the PostgreSQL path indexes.
- Migration of data from an existing PostgreSQL or SQLite metadata database to SQL Server.

## Approach

The SQL Server store is a third dialect adapter on the shared SQLAlchemy Core base, beside the SQLite and PostgreSQL adapters.
It connects through `mssql+aioodbc`, which needs Microsoft ODBC Driver 18 on each application host.

Shared-base changes that the adapter needs, and that the other two SQL adapters also receive:

- The upsert hook builds the dialect's upsert statement, so SQL Server can use `MERGE ... WITH (HOLDLOCK)` in place of `ON CONFLICT`.
- Row locks for a move go through a dialect hook, because SQLAlchemy renders nothing for `with_for_update()` on SQL Server.
  SQL Server uses `UPDLOCK, ROWLOCK` table hints.
- The `LIKE` escape also escapes `[`, which is a pattern character on SQL Server.
- Dialect branches cover `CHARINDEX`, `JSON_VALUE`, `SYSUTCDATETIME`, `OBJECT_ID`, and the replacement for `DISTINCT ON`.

Schema on SQL Server: string key and path columns use bounded `VARCHAR` with the `Latin1_General_100_BIN2_UTF8` collation, so comparison is case-sensitive and by UTF-8 bytes.
SQL Server pads the shorter string with spaces before it compares two strings, so `/a` equals `/a` and `/a` followed by a tab orders before `/a`.
Padding changes a result only when the longer string continues with trailing spaces or with a character below the space character.
The character rule rejects both, so the binary collation alone gives exact equality and UTF-8 byte order, and the adapter needs no padding-safe encoding.
JSON fields use the native `json` type.
The SQL Server column types are dialect variants in the existing migrations, so the PostgreSQL and SQLite DDL does not change.

Path limits: the SQL Server store reports 1,600 bytes and checks the UTF-8 length before it writes, because each path index key (namespace, a hash of the parent path, and the path) must fit in 1,700 bytes.
The PostgreSQL store reports about 1,300 bytes, the length at which every path still fits its widest index entry (namespace, parent path, and path), and translates the database's "index row size exceeds maximum" error into `PathRefusedError` for longer paths that do not fit.
The SQLite and MongoDB stores report no limit.
On a store with a limit, a file name may be at most the limit minus 35 bytes (the trash prefix and a file identity), so a displaced file's trash path always fits.

Text search on SQL Server:

- FULLTEXT uses a Full-Text Search index on the stored text, with the neutral language, the stoplist off, and automatic change tracking.
  `CONTAINSTABLE` ranks the candidates.
  The index updates after commit.
- REGEX prunes candidates by the pattern's mandatory literal with `LIKE` over the stored text, the same rule PostgreSQL uses, and the VFS verifies each line with RE2.
  The filter reads the base table, so REGEX reflects a commit at commit.
  SQL Server has no substring index, so the filter reads the stored text of every content in scope.
- The stored text record and the version's search artifact commit in the version transaction, as on the other stores.

## Resolved Questions

- 2026-12-04 Target databases: SQL Server 2025, Azure SQL Database, and Azure SQL Managed Instance, at database compatibility level 170.
  Decided with the user.
- 2026-12-04 Text search is required on the SQL Server store; a store without `NativeTextSearch` is not an acceptable outcome for this change.
  Decided with the user.
- 2026-12-04 The store uses native database features (Full-Text Search, `REGEXP_LIKE`, `MERGE`) in place of adapter-built replacements.
  Decided with the user.
- 2026-12-04 On SQL Server, new content becomes searchable by FULLTEXT after Full-Text Search's background update, not at commit; the relaxation exists because of how the database builds its index.
  Decided with the user.
- 2026-12-05 Contract form of that relaxation: content SHALL become searchable once the store's index reflects it; a store that can index at commit SHALL do so; a store that indexes after commit SHALL start indexing without an external trigger; a queryable property on the capability reports which case applies; the spec states no time bound.
  Decided with the user.
- 2026-12-05 Path length: each store documents the longest path it can hold; a store that cannot hold a path refuses the write with a named error and changes nothing; there is no limit shared by every backend.
  A SQL Server index key holds at most 1700 bytes, which fixes the SQL Server limit; the PostgreSQL limit is lower; SQLite keeps unlimited paths.
  Decided with the user.
- 2026-12-05 REGEX candidates on SQL Server: the store prunes by the pattern's mandatory literal with a native `LIKE`, the same rule PostgreSQL uses, and the VFS verifies each line with RE2.
  `REGEXP_LIKE` is not the filter, because it matches the whole stored text and drops line matches (for example `foo$` on `foo\r\n`), and it refuses text over 2 MB and patterns over 8,000 bytes.
  SQL Server has no substring index, so a REGEX search does work proportional to the stored text in scope; the spec records this cost as a limitation of stores without a substring index.
  Decided with the user.
- 2026-12-05 Delay contract, revised after the adversarial spec review: FULLTEXT MAY lag on a store that cannot index at commit; REGEX SHALL NOT lag on any store; the `indexes_at_commit` property and the `know-when-writes-are-searchable` story are removed, because under continuous writes from many users no caller can use a signal that the index has caught up.
  This replaces the queryable-property part of the earlier contract-form decision.
  Decided with the user.
- 2026-12-05 A store whose text index does not update itself after commit (on SQL Server, Full-Text change tracking that is not automatic) SHALL refuse to start, so a stopped index fails loudly instead of omitting new content.
  Decided with the user.
- 2026-12-05 FULLTEXT paging needs no index freeze: file-operations `CollectionPaging` already lets an item whose position (its rank) changes during paging be repeated or omitted; SQL Server's background index merges add rank changes without a write, which is the same kind of event.
  Decided with the user.
- 2026-12-05 Each metadata store reports the longest path it can hold through a queryable protocol member (`None` when it has no limit).
  Decided with the user.
- 2026-12-05 The PostgreSQL store documents a path limit of about 1,300 bytes and translates the database's error for longer paths that do not fit; hashing the parent path in the PostgreSQL index was rejected because it needs a migration of existing PostgreSQL databases and changes the shared listing query.
  Decided with the user.
- 2026-12-05 A path that holds NUL or a character that cannot be encoded as UTF-8 (a lone surrogate) is malformed: the VFS rejects it with `ValueError` before any permission check or storage access, as POSIX forbids NUL in paths.
  Decided with the user.
- 2026-12-05 The FULLTEXT delay gets no queryable property.
  This is a deliberate exception to the AGENTS.md rule that a contract-floor change needs the capability-detection form: the rule exists so callers can detect a difference between backends, and under continuous writes from many users no caller can act on this one.
  Decided with the user.
- 2026-12-05 A store with a path limit checks two limits when a caller chooses a name: the full path fits the store's limit, and the file name fits that limit minus the length of the trash prefix and file identity (35 bytes), so a displaced file can always move to the trash.
  A violation raises `PathRefusedError` whose message names the path, its length in bytes, and the limit, and changes nothing; a directory move with any member over a limit is refused as a whole.
  Decided with the user.
- 2026-12-06 Every store rejects a path that holds a control character (U+0001 to U+001F) anywhere or has a segment ending with a space, and rejects a principal identifier, namespace identifier, or display name that holds NUL, a control character, or an unencodable character, or that ends with a space; both before any permission check or storage access.
  A path breaking the rule raises `PathRefusedError`, because POSIX allows the name and ai-vfs refuses it; in a just-bash run the refusal fails only the command that used the path.
  An identifier or display name breaking the rule raises `ValueError`, because no bash command passes one.
  The rule departs from POSIX, which allows these characters, and matches Windows, which forbids control characters in file names and strips trailing spaces; POSIX.1-2024 already lets file creation refuse a newline in a name.
  It removes the two cases in which SQL Server's space padding changes a comparison, so the SQL Server adapter needs no padding-safe encoding.
  The rule applies per segment, not only at the end of the path, so `/d /a` is refused like `/d/a `.
  The migration command refuses a PostgreSQL database that already holds such a string and names each one.
  SQLite builds its schema at startup and MongoDB has no migrations, so neither is checked: a SQLite or MongoDB database that already holds such a string keeps it, and the VFS cannot name it.
  Decided with the user.
