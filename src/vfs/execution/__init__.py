"""Sandboxed execution: run Python or Bash over the VFS, with the principal's permissions and resource limits.

``VFS.execute(code, ..., provider_name=...)`` runs ``code`` in a sandbox whose files are the VFS.
The code reads and writes through a session for the calling principal, so every file operation
checks that principal's grants, and a write creates a version.  The code cannot reach the host
filesystem.  A provider is the interpreter that runs the code:

- ``"monty"`` runs Python, with the ``monty`` extra: ``pip install 'ai-vfs[monty]'``.
  See ``monty_provider``.
- ``"just-bash"`` runs Bash, with the ``just-bash`` extra: ``pip install 'ai-vfs[just-bash]'``.
  See ``just_bash_provider``.

Sandboxed code reaches the VFS in two ways.  The shell verbs (``cd``, ``pwd``, ``cat``, ``head``,
``tail``, ``ls``, ``grep``, ``find``, ``glob``, and ``write``) are Python functions
(:class:`FsOperations`).  Bash has its own commands, and the VFS serves ``ls``, ``grep``, ``find``,
and ``glob`` through the same verbs.  The file mount is the sandbox's own file interface:
``open``, ``pathlib``, and ``os`` in Python, and redirection and file commands in Bash.  The verbs
and the mount share one operation budget for the run.

``ResourceLimits`` caps a run: wall-clock time, memory, the number of operations, bytes per read
and per write, and the number of items per listing or search.  A limit that the sandbox does not
enforce, such as memory in just-bash, is reported by ``ExecutionCapabilities.enforces_memory_limit``.

``VFS.execute`` raises before it runs the code for a malformed working directory (``ValueError``), a
working directory in the trash (``PathRefusedError``), an unknown provider, a missing extra, or a principal
without ``execute`` or ``read`` permission on the working directory.  After that,
every failure comes back in ``ExecutionResult``: ``success`` is ``False``, ``error_type`` names the
failure (for example ``"permission_denied"``, ``"timeout"``, ``"budget_exceeded"``, or
``"nonzero_exit"``), and ``error_message`` holds a message with no host path or traceback.
``stderr`` holds the run's standard error.  In a Bash run, ``output_truncated`` is ``True`` when a
listing command was cut short by the result-count limit; a Python verb reports this in its page
dict, as ``truncated_by``.

Start with ``VFS.execute``.

See Also:
    VFS.execute: run code with a provider.
    monty_provider: sandboxed Python.
    just_bash_provider: sandboxed Bash.
    ExecutionResult: what a run returns.
    ResourceLimits: the limits on a run.
"""
