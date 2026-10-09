# Design: One guarded file path for sandboxed code

## Context

`FsOperations.read`, `stat`, and `delete` were added with the first execution layer (2026-06-11) "for use within the execution layer".
The sandbox-fs-mount change (2026-06-28) added the FS-port, which gives both providers guarded whole-file operations, and carried the `FsOperations` clause forward unchanged.
No code has called the three fields since.

## Decisions

### FsPortIsTheOnlyFilePath

Remove the three fields instead of adding the budget and size checks to them.

- **Rationale:** the FS-port is the single place where sandboxed file access meets the budget and the size limit.
  A second guarded copy of the same three operations doubles the code that must enforce one policy, and still has no caller.
- **Alternative rejected:** make the fields compliant by counting them and checking size.
  It keeps a second implementation of three FS-port methods with no consumer.
- **Alternative rejected:** point the fields at the FS-port. `fs_operations_for` would need the port as an argument, which changes a public factory signature for fields nobody calls.
- **Revisit if:** a provider needs shell-style `rm` or `stat` verbs.
  Add them as counted shell wrappers that call the FS-port, in their own change.
