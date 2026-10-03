# North Star: ai-vfs

> This document states the product's purpose.
> There is one for the whole project, and it changes rarely.
> It is the top of the chain north star → user story → requirement: each change's user stories (`proposal.md`) connect to this document, and each delta requirement names its story with `Serves:`.
> A change whose stories do not connect here has drifted from the product's purpose.
> Report that instead of proceeding.

## What ai-vfs is

ai-vfs is a versioned, permissioned virtual filesystem for autonomous agents.
An agent can read, write, search, and run code over files it owns, and the files persist after the session ends.
Versioning, an audit log, and path permissions make it defensible to hand write access to a non-deterministic actor.

It is a library first.
One workspace abstraction runs on a laptop (SQLite and local files) during development and, unchanged, on a production stack: a relational or document database for metadata and S3-compatible object storage for blobs.

## Who it is for

The builder or operator who embeds agents into a product.
They must give one or many agents a persistent, governed workspace over shared data, and afterward answer two questions: what did the agent do, and can I undo it?

## The job it does

An agent does work that survives the session: it drafts and revises documents, builds and reorganizes a knowledge base, and runs multi-step transforms.
It keeps that work safe, attributable, and isolated.
A read-only retrieval layer over an existing corpus has nowhere to put an agent's output; ai-vfs is where the output lives.

## Design principles

Specs and proposals refer to these by number.

1. **Files are the source of truth.**
   An agent's files live in ai-vfs.
   They are not a read-only view of a corpus stored elsewhere.
2. **Trust is built in.**
   The writer is non-deterministic, so every change is reversible (versions and rollback), attributable (the audit log), and contained (namespaces and path permissions with invisible pruning).
   These three properties are what make delegating write access acceptable.
3. **A filesystem interface, driven by code.**
   Agents work through familiar shell verbs and by writing code that composes operations.
   It does not expose a large set of bespoke tools.
4. **Portable and embeddable.**
   One contract holds from local development to enterprise backends.
   It drops into any Python agent framework as a library and imposes no lock-in.

## What ai-vfs is not

- Not a read-only retrieval or RAG layer over an external corpus.
  It owns the files agents create.
- Not dependent on a VM or container.
  The full virtual filesystem works with in-process interpreters alone (the default profile).
  A heavier sandbox can exist only as an optional execution backend.
  How ai-vfs itself is deployed, for example inside a container, is out of scope.
- Not a real-time collaborative editor for humans.
  There is no CRDT or co-editing; the writer is an agent.
- Not a general database or object store.
  It is a filesystem abstraction with versioning and search, not a query engine.
