# 0003: CLI and TUI are thin clients of the REST API

**Status:** accepted (Phase 4)

**Context.** Tasks are submitted and answered from a CLI, a TUI and the REST API, and an answer
from one channel must resume a run started from another. The fabric may run locally, in Docker
or in k3d.

**Decision.** The fabric (`fab --serve`) owns MongoDB, the worker and the engine. The CLI and
TUI only call `/api/v1` through `FabClient`, sending an API key and the OS user (`X-Fab-User`,
for attribution only). In local mode, a CLI command that needs the server starts it in the
background.

**Consequences.**
- One code path for every channel; the CLI behaves the same against a local or remote fabric.
- Even local use needs MongoDB and a server process. Auto-start hides most of that.
- File sources are uploaded, so the server never reads a path a client names.
- The REST contract is a boundary: changing it is an "ask first" decision (SPEC §8).
