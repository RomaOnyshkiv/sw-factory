# 0006: Stacks are profiles loaded from entry points

**Status:** accepted (Phase 3; proven external in Phase 7)

**Context.** fab builds Python, Java, Node, Rust and four kinds of ESP32 project, and more will
follow. The engine must not know languages, and adding one should not mean changing it.

**Decision.** A stack is a `StackProfile` with `id`, `toolchain`, `detect()`, `checks()` (argv
`CheckSpec`s by kind) and `prompt_context()`, plus optional `supersedes`, `noise`,
`artifacts()` and `hil()`. Profiles come from the `fab.stacks` entry point group. Each has a
pinned, checksum-verified toolchain installer `deploy/toolchains/<id>.sh` for the goose image.
Detection may be overridden by `--stack` or a committed `.fab/stack`.

**Consequences.**
- A new language is a package plus an installer.
  `tests/integration/test_stack_plugin.py` installs an external `zig` stack and sees it listed
  with no engine change. See `docs/adding-a-stack.md`.
- The engine runs checks in a fixed order and stops at a failed build. It treats every stack
  the same.
- Each stack is tested twice: unit tests of the planned commands, and stack tests with the real
  toolchain inside the goose image (passing and failing samples).
