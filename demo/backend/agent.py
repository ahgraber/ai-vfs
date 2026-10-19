"""The pydantic-ai agent and its tools — thin wrappers over a VFS `Session`.

The tools' entire reach is the VFS boundary carried in `AgentDeps`; there is
deliberately no host-filesystem tool.
"""

from __future__ import annotations

from dataclasses import dataclass
import logging
import warnings

from pydantic_ai import Agent, RunContext
from pydantic_ai.capabilities import AgentCapability, Instrumentation, ProcessHistory
from pydantic_ai.models import Model
from pydantic_ai.models.openai import OpenAIChatModel, OpenAIResponsesModel
from pydantic_ai.providers.openai import OpenAIProvider

from vfs import VFS, ResourceLimits, Session
from vfs.models import SearchType
from vfs.paging import DEFAULT_PAGE_SIZE
from vfs.search._regex import RegexCompileError, compile_line_regex

from .history import build_compactor

_log = logging.getLogger(__name__)

# Sandbox budget for one run_python or run_bash call.
EXEC_LIMITS = ResourceLimits(
    timeout_seconds=15.0,
    max_operations=200,
    max_read_bytes=1_000_000,
)

#: Lines returned by an unbounded `read_file`; longer files are truncated to this window.
READ_DEFAULT_LINES = 200

#: Characters kept from one tool result; `_cap_output` cuts the rest.
OUTPUT_MAX_CHARS = 30_000

#: Characters of one line of file text or one search hit the model sees.
LINE_MAX_CHARS = 2_000


@dataclass(kw_only=True)
class AgentDeps:
    """What every tool receives via `RunContext.deps` — the VFS boundary, nothing more."""

    vfs: VFS
    namespace_id: str
    principal_id: str


def _session(deps: AgentDeps) -> Session:
    return Session(deps.vfs, namespace_id=deps.namespace_id, principal_id=deps.principal_id)


def _cap_output(text: str, *, hint: str = "read a narrower span or narrow the command") -> str:
    """Return ``text`` cut to ``OUTPUT_MAX_CHARS``: two thirds from its head, one third from its tail.

    The tail keeps the end of a long log, where a build or test run reports its failure.
    """
    if len(text) <= OUTPUT_MAX_CHARS:
        return text
    head, tail = text[: OUTPUT_MAX_CHARS * 2 // 3], text[-(OUTPUT_MAX_CHARS // 3) :]
    cut = len(text) - len(head) - len(tail)
    return f"{head}\n-- {cut} characters cut; {hint} --\n{tail}"


def _cap_line(line: str, *, around: int = 0) -> str:
    """Return ``line`` cut to a ``LINE_MAX_CHARS`` window centered on offset ``around``."""
    if len(line) <= LINE_MAX_CHARS:
        return line
    start = max(0, min(around - LINE_MAX_CHARS // 2, len(line) - LINE_MAX_CHARS))
    end = start + LINE_MAX_CHARS
    return (
        f"{'…' if start else ''}{line[start:end]}{'…' if end < len(line) else ''} [line of {len(line)} characters cut]"
    )


def _fmt_exec(result) -> str:
    """Render a sandbox run for the model: its output or error, then its stderr and any truncation.

    A truncated run exits normally, so the model learns of missing results only from these lines.
    """
    output = "" if result.output is None else str(result.output).rstrip()
    stderr = result.stderr.strip()
    if result.success:
        parts = [output or "(ok, no output)"]
    else:
        # The error line goes first: the head of a cut result is always kept.
        parts = [part for part in (f"ERROR [{result.error_type}]: {result.error_message}", output) if part]
        # A failed shell run's error message is its stderr; show only what stderr adds.
        if result.error_message and stderr.startswith(result.error_message):
            stderr = stderr[len(result.error_message) :].strip()
    if stderr:
        parts += ["[stderr]", stderr]
    if result.output_truncated:
        parts.append("-- output truncated: a command hit the result limit; narrow the path or pattern --")
    return _cap_output("\n".join(parts))


def _render_lines(text: str, *, start: int | None, end: int | None) -> str:
    """Render a file for reading: a numbered span, or a capped default window.

    With ``start`` or ``end`` (1-based, inclusive), return those lines clamped to the file's extent,
    each prefixed with its line number so the model can request the next span by number. With
    neither, return the first ``READ_DEFAULT_LINES`` lines. A file of that length or shorter comes
    back unnumbered; a longer file comes back numbered, with a footer giving the total line count.
    Every line and the whole result are cut to the output limits.
    """
    lines = text.splitlines()
    capped = [_cap_line(line) for line in lines]
    if start is None and end is None:
        if len(lines) <= READ_DEFAULT_LINES:
            return _cap_output(text if capped == lines else "\n".join(capped))
        window = "\n".join(f"{n}\t{capped[n - 1]}" for n in range(1, READ_DEFAULT_LINES + 1))
        footer = f"-- showing lines 1-{READ_DEFAULT_LINES} of {len(lines)}; pass start/end to read more --"
        return _cap_output(f"{window}\n\n{footer}")
    lo = max(1, start if start is not None else 1)
    hi = min(len(lines), end if end is not None else len(lines))
    if lo > hi:
        return f"(no lines in requested span; file has {len(lines)} lines)"
    return _cap_output("\n".join(f"{n}\t{capped[n - 1]}" for n in range(lo, hi + 1)))


def _render_hits(results, *, more: bool = False, pattern: str | None = None) -> str:
    """Format search hits as ``path[:line][: matched text]``; ``more`` adds a line saying hits were cut.

    A long matched line keeps a window around the first match of ``pattern``, or its start
    when there is no pattern or the pattern does not compile (with RE2, as search does).
    """
    try:
        compiled = compile_line_regex(pattern) if pattern is not None else None
    except RegexCompileError:
        compiled = None
    lines: list[str] = []
    for r in results:
        loc = r.path + (f":{r.line_number}" if r.line_number else "")
        if r.match_context:
            found = compiled.search(r.match_context) if compiled is not None else None
            lines.append(f"{loc}: {_cap_line(r.match_context, around=found.start() if found else 0)}")
        else:
            lines.append(loc)
    if more:
        lines.append(f"-- showing the first {len(results)} matches; more may follow, so narrow the query --")
    return _cap_output("\n".join(lines), hint="narrow the query") if lines else "(no matches)"


# --- code set ---
async def run_python(ctx: RunContext[AgentDeps], code: str) -> str:  # noqa: PLR0917
    """Run a Python snippet in the Monty sandbox. Deprecated — prefer `run_code`, which runs the same sandbox but also exposes the other tools as callable functions.

    Monty is a *subset* of Python — not a full interpreter. Importable stdlib modules: `sys`, `typing`, `asyncio`, `math`, `json`, `re`, `datetime`, `os`, `pathlib` — and nothing else; no third-party packages, no `class` definitions, no `import *`. File I/O via `open`/`pathlib`/`os` reads and writes the same files the other tools see (no network). The value of the *last expression* is returned; you do not need to `print` it. Each run is time- and resource-limited (~15s, capped operations and read size).
    """
    warnings.warn("run_python is deprecated; use run_code (code mode).", DeprecationWarning, stacklevel=2)
    result = await ctx.deps.vfs.execute(
        code,
        namespace_id=ctx.deps.namespace_id,
        principal_id=ctx.deps.principal_id,
        provider_name="monty",
        resource_limits=EXEC_LIMITS,
    )
    return f"[deprecated: prefer run_code] {_fmt_exec(result)}"


async def run_bash(ctx: RunContext[AgentDeps], code: str) -> str:  # noqa: PLR0917
    """Run a bash snippet. File commands, pipes, and tools like `grep`, `find`, and `glob` operate on the same files the other tools see; there is no network access. Each run is time- and resource-limited (~15s, capped file operations and read size), so avoid long-running or unbounded commands."""
    result = await ctx.deps.vfs.execute(
        code,
        namespace_id=ctx.deps.namespace_id,
        principal_id=ctx.deps.principal_id,
        provider_name="just-bash",
        resource_limits=EXEC_LIMITS,
    )
    return _fmt_exec(result)


# --- files set ---
async def read_file(ctx: RunContext[AgentDeps], path: str, start: int | None = None, end: int | None = None) -> str:  # noqa: PLR0917
    """Read a file by absolute path. Windowed reads are standard practice: omit `start`/`end` to read the first 200 lines (a longer file is truncated to that window with a footer giving the total line count and how to continue); pass `start`/`end` (1-based, inclusive) to read a specific line span. Windowed and spanned output carries line-number prefixes, so request the next window by number. Prefer paging through windows to reading whole files, to preserve context."""
    text = (await _session(ctx.deps).read(path)).decode("utf-8", errors="replace")
    return _render_lines(text, start=start, end=end)


async def write_file(ctx: RunContext[AgentDeps], path: str, content: str) -> str:  # noqa: PLR0917
    """Create or update a file at an absolute path. Each write saves a new version rather than overwriting; returns the new version number."""
    version = await _session(ctx.deps).write(path, data=content.encode("utf-8"))
    return f"wrote {path} -> v{version.version_number} ({version.size} bytes)"


def _collapse_listing(paths: list[str], *, path: str) -> list[str]:
    """Collapse full file paths to the entries directly under `path` (one `ls` level).

    Files at this level are returned as their basename; anything deeper is folded to its
    immediate subdirectory name with a trailing ``/`` (deduplicated). The VFS is a flat
    path namespace with no directory objects, so subdirectories exist only as prefixes of
    deeper files — this is what surfaces them.
    """
    base = path if path.startswith("/") else "/" + path
    prefix = base if base.endswith("/") else base + "/"
    entries: set[str] = set()
    for p in paths:
        if not p.startswith(prefix):
            continue
        head, sep, _ = p[len(prefix) :].partition("/")
        if head:
            entries.add(head + "/" if sep else head)
    return sorted(entries)


async def list_dir(ctx: RunContext[AgentDeps], path: str = "/", recursive: bool = False) -> str:  # noqa: PLR0917
    """List a directory, like `ls`. Returns the entries directly under `path`: files as their name, subdirectories with a trailing `/`. Pass `recursive=True` to instead list every file path beneath `path` as full paths (like `ls -R`)."""
    metas = [meta async for meta in _session(ctx.deps).iter_list(path, recursive=True)]
    entries = sorted(m.path for m in metas) if recursive else _collapse_listing([m.path for m in metas], path=path)
    if not entries:
        return f"(empty under {path})"
    shown = entries[:DEFAULT_PAGE_SIZE]
    if len(entries) > len(shown):
        shown.append(f"-- showing {len(shown)} of {len(entries)} entries; list a subdirectory to see more --")
    return _cap_output("\n".join(shown), hint="list a subdirectory")


async def search_content(ctx: RunContext[AgentDeps], query: str, mode: str = "regex") -> str:  # noqa: PLR0917
    """Search file *contents*, like `grep`. Each hit is returned as `path:line: matched text`, so `read_file` can then fetch that span.

    `mode` selects how `query` matches:

    - regex: match `query` as a regular expression against each line (default; a plain string is a valid regex, so use one for a literal substring).
    - words: treat `query` as a set of words and return files whose contents contain all of them (ranked full-text search, not line-oriented).
    """
    search_type = SearchType.FULLTEXT if mode == "words" else SearchType.REGEX
    page = await _session(ctx.deps).search(query, scope="/", search_type=search_type, limit=DEFAULT_PAGE_SIZE)
    pattern = query if search_type == SearchType.REGEX else None
    return _render_hits(page.items, more=page.next_cursor is not None, pattern=pattern)


async def find_files(ctx: RunContext[AgentDeps], pattern: str, kind: str = "name") -> str:  # noqa: PLR0917
    """Find files by *name/path*, like `find` — returns matching paths, not contents.

    `kind` selects how `pattern` matches:

    - name: match `pattern` against the filename (basename) at any depth; `*.md` finds every `.md` file regardless of directory (default).
    - glob: match `pattern` against the full path (`/` and `**` are meaningful); `**/*.md` matches at any depth, `*.md` only the direct children of root.
    """
    search_type = SearchType.GLOB if kind == "glob" else SearchType.FIND
    page = await _session(ctx.deps).search(pattern, scope="/", search_type=search_type, limit=DEFAULT_PAGE_SIZE)
    return _render_hits(page.items, more=page.next_cursor is not None)


async def undo(ctx: RunContext[AgentDeps], path: str) -> str:  # noqa: PLR0917
    """Undo the last change to a file, restoring the content of its previous version. This appends a new version rather than erasing history, so calling `undo` again returns the file to where it started (undo/redo toggle). Also brings back a file that was just deleted, and deletes it again when the previous version was its deletion (that needs delete permission)."""
    session = _session(ctx.deps)
    history = (await session.versions(path, limit=2)).items
    if len(history) < 2:
        return f"nothing to undo for {path} (only one version)"
    target = history[1].version_number
    version = await session.rollback(path, target_version=target)
    if version.is_tombstone:
        return f"undid {path} -> v{target} was its deletion, so it is deleted again as v{version.version_number}"
    return f"undid {path} -> restored v{target}'s content as v{version.version_number} ({version.size} bytes)"


async def delete_file(ctx: RunContext[AgentDeps], path: str) -> str:  # noqa: PLR0917
    """Delete the file at an absolute path."""
    version = await _session(ctx.deps).delete(path)
    return f"deleted {path} (tombstone v{version.version_number})"


FILE_TOOLS = [read_file, write_file, list_dir, search_content, find_files, undo, delete_file]

#: File tools exposed as callable functions inside code mode's `run_code`. Access is via async
#: tool dispatch, not an `os` mount: the harness runs Monty synchronously on the event loop, so a
#: filesystem mount that bridged back to that same loop would deadlock. Awaited tool-functions are
#: the harness's async-native channel and route through the governed VFS unchanged.
CODEMODE_TOOLS = FILE_TOOLS

INSTRUCTIONS = (
    "You are a helpful assistant operating entirely inside a virtual filesystem. "
    "Be concise. Use your tools to read, search, run code against, and edit the files. "
    "For multi-step file work, prefer writing one `run_code` program over many separate tool calls. "
    "At the end of a turn, briefly narrate which tools you used; if a tool errored, "
    "say which tool and what the error was."
)


def build_model(model_name: str, *, base_url: str, api_key: str, api_style: str) -> Model:
    """Pick the model class from `api_style` and point it at the local endpoint."""
    provider = OpenAIProvider(base_url=base_url, api_key=api_key)
    if api_style == "responses":
        return OpenAIResponsesModel(model_name, provider=provider)
    return OpenAIChatModel(model_name, provider=provider)


def build_agent(
    model: Model,
    *,
    enabled_sets: set[str],
    context_window_tokens: int = 32_768,
    compact_fraction: float = 0.6,
) -> Agent[AgentDeps, str]:
    """Build an agent that registers only the tool sets named in ``enabled_sets``.

    The `Instrumentation` capability emits an OpenTelemetry span per agent run,
    model call, and tool call. It uses the global tracer provider, so if tracing
    is wired (see `tracing.py`) the spans reach MLflow; otherwise it is a no-op.

    The `ProcessHistory` capability bounds the model's context (see `history.py`):
    once a pending request is estimated to exceed `context_window_tokens *
    compact_fraction`, the oldest messages are summarized with `model` and recent
    messages kept verbatim. It fires before every model request, so it covers both
    long conversations and long single turns.

    Tool-surface flags in `enabled_sets` (see `Settings.enabled_sets`):

    - `codemode`: a `CodeMode` capability adds a single `run_code` tool wrapping `CODEMODE_TOOLS`
      as callable functions the model invokes with `await` inside one Python program.
    - `files`: the file tools as ordinary (native) tool calls. With `codemode` also on they are
      exposed only through `run_code` (code mode wins), and a warning is logged.
    - `bash`: `run_bash` (just-bash shell). `python`: the deprecated `run_python` (Monty) tool.
    """
    compactor = build_compactor(model, token_budget=int(context_window_tokens * compact_fraction))
    capabilities: list[AgentCapability] = [Instrumentation(), ProcessHistory(compactor)]
    code_mode = "codemode" in enabled_sets
    if code_mode and "files" in enabled_sets:
        _log.warning(
            "AIVFS_TOOLS enables both 'files' and 'codemode'; the file tools are exposed as "
            "run_code functions (code mode wins), not as native tools."
        )
    if code_mode:
        from pydantic_ai_harness import CodeMode

        # TODO(codemode): code mode runs its own Monty REPL and bypasses vfs.execute, so the
        # EXEC_LIMITS budget (timeout, max operations, read/result caps) that guards
        # run_python/run_bash is NOT enforced for run_code. Re-impose an equivalent per-run limit.
        capabilities.append(CodeMode(tools=[t.__name__ for t in CODEMODE_TOOLS]))
    agent = Agent(
        model,
        deps_type=AgentDeps,
        instructions=INSTRUCTIONS,
        capabilities=capabilities,
    )
    # File tools register when files are on, or when code mode needs them present to wrap.
    if "files" in enabled_sets or code_mode:
        for tool in FILE_TOOLS:
            agent.tool(tool)
    if "bash" in enabled_sets:
        agent.tool(run_bash)
    if "python" in enabled_sets:
        agent.tool(run_python)
    return agent


def registered_tool_names(enabled_sets: set[str]) -> list[str]:
    """Return the top-level tool names `build_agent` exposes for `enabled_sets`.

    Under `codemode` the file tools become `run_code` sandbox functions, so they are not
    listed as top-level tools.
    """
    names: list[str] = []
    if "codemode" in enabled_sets:
        names.append("run_code")
    elif "files" in enabled_sets:
        names += [t.__name__ for t in FILE_TOOLS]
    if "bash" in enabled_sets:
        names.append("run_bash")
    if "python" in enabled_sets:
        names.append("run_python")
    return sorted(set(names))
