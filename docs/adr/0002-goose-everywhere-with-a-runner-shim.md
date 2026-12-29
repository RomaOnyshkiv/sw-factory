# 0002: goose does all AI work; a runner shim in containers

**Status:** accepted (Phase 2; shim in Phase 6)

**Context.** Every stage needs an agent that can edit files and run commands, with any model
provider. In docker and k8s, the agent and the toolchains (JDK, Rust, ESP-IDF, ...) must live in
a separate image from the fabric, which holds the secrets.

**Decision.** goose is the only agent. fab talks to it through `goose run` (instructions file,
named session, resume). Behind a `GooseExecutor` interface:
- `LocalGooseExecutor` runs it as a subprocess in its own process group.
- `RemoteGooseExecutor` calls `goose_runner`, a small FastAPI shim in the goose image. It can
  only start goose (`/run`) or a check argument list (`/exec`), streams NDJSON, kills process
  groups on cancel or disconnect, and requires `FAB_RUNNER_TOKEN`.

Checks use the same split (`LocalCheckRunner` / `RemoteCheckRunner`). The workspace volume is
mounted at the same path in both containers.

**Consequences.**
- Same behaviour in every mode; one contract suite covers both implementations.
- goose and the checks never receive fab's secrets: the child environment drops `FAB_*`,
  `GITHUB_*`, `GH_*` and `JIRA_*`.
- The protocol with goose is files (`.fab/questions.json`, `.fab/stage_done.json`,
  `.fab/fix_proposal.json`). A turn that breaks it gets one corrective turn, then fails.
- The goose image is large (about 4.8 GB with every stack); `FAB_STACKS` trims it.
