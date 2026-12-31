# fab-stack-zig-dummy

An example of a fab stack that lives outside the fab repository (see `docs/adding-a-stack.md`).
It is a test fixture: `tests/integration/test_stack_plugin.py` builds and installs it.

- `src/fab_stack_zig_dummy/__init__.py`: the `zig` profile (detects `build.zig`; `zig build`,
  `zig build test`, `zig fmt --check`).
- `src/fab_stack_zig_dummy/toolchain/zig.sh`: its toolchain installer for the goose image.
