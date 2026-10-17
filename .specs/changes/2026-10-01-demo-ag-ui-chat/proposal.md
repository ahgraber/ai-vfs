# Proposal: Agentic chat demo on AG-UI

> DRAFT placeholder. Scope, stories, and open questions are pending scoping with the user. Do not write delta specs, design, or tasks from this draft.
>
> Depends on `2026-10-01-monty-v1-migration`, which moves the demo to pydantic-ai 2.52 and `pydantic-ai-harness` 0.52. Apply this change after that change is synced and archived.

## Intent

The demo shows ai-vfs behind a chat agent, but its chat transport is specific to one frontend stack.
The backend hands `/api/chat` to pydantic-ai's `VercelAIAdapter`, and the frontend is assistant-ui on the Vercel AI SDK (`useChatRuntime` with `DefaultChatTransport`).
The file inspector learns about agent writes by polling `/api/vfs/tree` every 4 seconds, and it shows diffs only when the user clicks a file.

AG-UI is an open protocol for agent-to-UI events.
It carries chat, shared state (snapshots and JSON Patch deltas), human-in-the-loop interrupts, and tool-call streaming for generative UI.
Moving the demo to AG-UI aligns it with a protocol that other agent frameworks and frontends speak.
It also lets the demo show three things that VFS versioning makes possible: a live shared view of the workspace, approval of file changes, and an inline diff of each change with undo.

The demo has no way for a person to work in the VFS the way the agent does.
The inspector reads as the `admin` principal, so it shows every file, while the agent acts as the `agent` principal with its own grants.
A terminal that runs Bash commands as the agent principal lets a person try the agent's shell and see the workspace as the agent sees it.

## User Stories

### Story: protocol-aligned-chat

As a builder evaluating ai-vfs, I want the demo chat to run over AG-UI with pydantic-ai and Monty code mode, so that I can see how ai-vfs fits into a standard agentic chat stack that I could deploy.

Ladders to `NORTH-STAR.md` principle 4 (portable, embeddable, no lock-in) and principle 3 (code-mode interaction).

### Story: shared-workspace-view

As a user chatting with the agent, I want the UI and the agent to share one view of the workspace (for example the file tree, the open file, and pending changes), so that I see each change when the agent makes it.

Ladders to `NORTH-STAR.md` principle 2 (trust: attributable changes) and principle 1 (authorship: files are the source of truth).

### Story: approve-agent-writes

As an operator who gives an agent write access, I want to approve or reject the agent's file changes before they take effect, so that I keep control of what the agent changes.

Ladders to `NORTH-STAR.md` principle 2 (trust: contained and reversible).

### Story: inline-change-diff

As a user chatting with the agent, I want each file change to show as a diff in the chat, with a way to undo it, so that I can review the agent's work and reverse it from the conversation.

Ladders to `NORTH-STAR.md` principle 2 (trust: every change is reversible through versions and rollback).

### Story: agent-terminal

As a builder evaluating ai-vfs, I want a terminal in the demo where I run Bash commands as the agent, so that I can try the shell the agent uses and see which files its grants show and hide.

Ladders to `NORTH-STAR.md` principle 3 (a filesystem interface driven by shell verbs) and principle 2 (trust: contained by path permissions with invisible pruning).

## Scope

In scope (provisional):

- **demo backend**: an AG-UI chat route on `AGUIAdapter.dispatch_request`, with `ag-ui-protocol>=0.1.19,<1`.
  Per-request `StateDeps` for shared state.
  State or custom events emitted from VFS mutating tools.
  An approval path for file changes (see Open Questions).
  A diff payload for file changes, built from VFS versions.
  A terminal route that runs one command line through `VFS.execute` with the `just-bash` provider, as the agent principal, with the agent's resource limits.
- **demo frontend**: an AG-UI client, with a shared-state view, an approval UI, and a diff renderer in the chat.
  A terminal, as a pane next to the chat or as a separate page (see Open Questions).
- **demo tests**: route, state events, approval round trip, diff payload, and terminal commands (output, exit status, working directory, and a path the agent may not read).

Out of scope:

- Library changes in `src/`.
  If the demo needs a library change, it is a separate change.
- AG-UI 1.0 on the backend. pydantic-ai-slim 2.52.0 caps the `ag-ui` extra at `<1`, and pydantic/pydantic-ai PR #8627 ("Support ag-ui-protocol 1.0") is open, not merged.
- CopilotKit Intelligence, a CopilotKit Node runtime, or any hosted service.
- Multi-user collaboration on the shared VFS.

## Approach

Backend: mount `AGUIAdapter.dispatch_request` in `demo/backend/app.py`, next to or in place of the `VercelAIAdapter` route. pydantic-ai does not emit state events by itself.
VFS mutating tools return AG-UI state events in `ToolReturn`, or send them with `ctx.emit(...)`.
Pin `ag-ui-protocol>=0.1.19,<1`; 0.1.19 is the first version with interrupts and activity events.
An unpinned `[ag-ui]` extra could resolve `ag-ui-protocol` 1.0.0, which upstream capped after it broke pydantic-ai.

Frontend: a 1.0 JS client (CopilotKit 1.76.0, or `@ag-ui/client` 1.0.1 directly) against a backend on `ag-ui-protocol` 0.1.22.
The 1.0 client shims 0.x shapes, so this pair should work, but nobody has run it end to end.
The fully 0.x pair (CopilotKit 1.75.2 or earlier, or `@assistant-ui/react-ag-ui`, on `@ag-ui/client` 0.0.59) is the fallback.

When PR #8627 is released, lift the `<1` pin in a follow-up.

Research with source citations: `._scratch/ag-ui-copilotkit-research.md` (2026-10-01).

## Open Questions

1. **Approval of writes made in code mode.**
   Under code mode, the file tools are functions inside `run_code` (`CODEMODE_TOOLS = FILE_TOOLS` in `demo/backend/agent.py`).
   A code-mode run is one tool call, and pydantic-ai tool approval (`requires_approval`, deferred tools) cannot pause inside `run_code`.
   So per-write approval of writes made from code is not available.
   Candidate directions (not decided):
   - Approve at the `run_code` call level: the user approves the program before it runs.
   - Approve a staged diff after the run: the run writes, then the user accepts or rejects the result, and a rejection rolls back through VFS versions.
   - Route writes through native tools, excluded from `CodeMode(tools=...)`, when approval is on.
     This weakens the code-mode story for mutations.
2. **Frontend: CopilotKit or a thin `@ag-ui/client` UI.**
   CopilotKit 1.76.0 is MIT, uses `@ag-ui/client` 1.0.1, and needs no Node runtime (it takes an `HttpAgent` pointed at the backend).
   It gives ready hooks for state, interrupts, and tool rendering, but it shipped on 2026-10-01 and replaces the current assistant-ui frontend.
   A thin `@ag-ui/client` UI shows the protocol with no framework, but we must build chat rendering, interrupt handling, and tool renderers.
   `@assistant-ui/react-ag-ui` keeps the current UI, but it is on the 0.x client and needs `@assistant-ui/react` 0.15 (the demo is on 0.14.24).
3. **Shared state on a shared world.**
   The VFS is one world that every conversation acts on (`demo/backend/app.py` docstring), but AG-UI state is per run.
   Which state does the agent own (cwd, open file, pending changes), and does the polling inspector stay for changes made by other threads?
4. **Diff events from inside code mode.**
   A tool renderer keyed on `write_file` does not fire for writes made from `run_code`.
   It is not verified that `ctx.emit(...)` from a tool called inside `run_code` reaches the AG-UI stream.
5. **Keep or remove the Vercel route.**
   Replace `/api/chat`, or keep both transports during the move.
6. **Terminal: pane or page.**
   A pane next to the chat shows the agent's work and the person's commands at the same time, but the layout already has the chat and the inspector.
   A separate page is simpler to lay out, and it does not show the chat while the person types.
7. **Terminal: whose name the commands carry.**
   Running as the agent principal shows exactly the agent's view, but the audit log then attributes the person's writes to the agent.
   A separate principal with a copy of the agent's grants keeps the audit log accurate, but the two grant sets can drift apart.
   A read-only terminal avoids the question for writes, but the person cannot try a write.
8. **Terminal: state between commands.**
   Each `VFS.execute` call is a new run, so shell variables, functions, and `cd` do not carry over to the next command.
   The route can keep the working directory per terminal and pass it as `cwd`.
   Other shell state would need the backend to replay or keep it, which `VFS.execute` does not offer.
   The terminal is not a PTY, so interactive programs (an editor, a pager) do not run.
9. **Terminal: does it belong in this change.**
   The terminal does not need AG-UI.
   It could ship as a separate, smaller demo change before or after this one.
