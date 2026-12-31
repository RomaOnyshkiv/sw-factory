# Adding a stack

A stack teaches fab one kind of project: how to recognise it, which commands build, test and
analyse it, and what goose should know when it writes code for it. A stack is one Python class
plus one toolchain installer. The engine never names a stack, so adding one changes no engine
code (SPEC §3a, SC-16).

A stack can live in two places:

- **In this repository**, as `src/fab/stacks/<module>.py` with an entry in `pyproject.toml` and
  `deploy/toolchains/<id>.sh`. The built-in stacks (python, java, node, rust, go and the four
  ESP32 ones) work this way.
- **In its own package**, installed next to fab. `tests/fixtures/fab_stack_zig_dummy` is a
  complete example (a `zig` stack), and `tests/integration/test_stack_plugin.py` proves it: built
  and installed outside the repository, it shows up in `fab --stacks`, `GET /stacks` and
  detection.

## 1. The profile

```python
from pathlib import Path

from fab.domain.enums import CheckKind
from fab.stacks.base import CheckSpec


class ZigProfile:
    id = "zig"                                 # the stack id: lowercase, unique
    toolchain: tuple[str, ...] = ("zig",)      # binaries `fab --doctor` looks for

    def detect(self, workspace: Path) -> bool:
        return (workspace / "build.zig").is_file()

    def checks(self, workspace: Path) -> list[CheckSpec]:
        return [
            CheckSpec(name="zig build", kind=CheckKind.BUILD, command=("zig", "build")),
            CheckSpec(name="zig test", kind=CheckKind.UNIT, command=("zig", "build", "test")),
            CheckSpec(
                name="zig fmt", kind=CheckKind.STATIC, command=("zig", "fmt", "--check", ".")
            ),
        ]

    def prompt_context(self) -> str:
        return "zig stack rules:\n- Unit tests are `test` blocks run by `zig build test`.\n"
```

The protocol is `fab.stacks.base.StackProfile`:

| Member | Meaning |
|---|---|
| `id` | The stack id: in `.fab/stack`, `--stack`, `FAB_ENABLED_STACKS`, `GET /stacks`. It must equal the entry point's name. |
| `toolchain` | Binaries the checks need. `fab --doctor` and `GET /stacks` report the missing ones, in the place where checks run: the host in local mode, the goose container otherwise. |
| `detect(workspace)` | Cheap file checks only: no subprocesses, no network. |
| `checks(workspace)` | The verification plan. The engine runs it in `CHECK_ORDER` (build, unit, integration, e2e, static, hil). A failed `build` stops the rest. |
| `prompt_context()` | Rules for goose in every stage prompt: layout, where tests go, how they run, what static analysis expects. |

`CheckSpec` fields:
- `name`: shown in reports.
- `kind`: a `CheckKind`.
- `command`: an argv tuple. Commands are never run through a shell; when you need shell
  features, use an explicit `("sh", "-c", ...)` with no user input in it.
- `ok_exit_codes`: for example `(0, 5)` makes "pytest collected nothing" a pass, for an optional
  suite only. The unit suite must never accept "no tests".
- `timeout_s`: per check, for slow builds.

Optional members, read with `getattr`, so leave out what you do not need:

| Member | Meaning |
|---|---|
| `supersedes: tuple[str, ...]` | Stack ids this one hides when both match. MicroPython supersedes `python`; PlatformIO supersedes `esp32-idf`. |
| `artifacts(workspace) -> list[Path]` | Build outputs kept after VERIFY passes (`GET /tasks/{id}/artifacts/{name}`). They are never committed. |
| `hil(workspace, port) -> HilSteps` | Hardware-in-the-loop: checks of kind `hil` plus the files they write to a device. They run only with `FAB_HIL_ENABLED` and after a human approves the flash plan. Arguments that touch eFuses, secure boot or flash encryption are refused. |

Rules every profile follows:
- Never weaken checks to make code pass.
- Unit tests are required wherever the language has them.
- Network access is fine in an installer, never in `detect`.

## 2. Register it

In the package's `pyproject.toml`:

```toml
[project.entry-points."fab.stacks"]
zig = "fab_stack_zig_dummy:ZigProfile"
```

The value is a class (instantiated with no arguments) or an instance. On start-up fab loads
every `fab.stacks` entry point. A profile that fails to import, does not implement the
protocol, or has an `id` different from its entry point name stops start-up with a message
naming it. Two profiles with the same id are an error too.

`FAB_ENABLED_STACKS=zig,python` limits fab to the listed stacks; empty means all.

## 3. The toolchain installer

`<id>.sh` is a POSIX `sh` script, run as root while the goose image is built. It must:
- be idempotent;
- pin versions;
- check every download's sha256 (`sha256sum -c`);
- support `arm64` (the Raspberry Pi) and `amd64`;
- end by printing the tool's version.

Put caches under `/cache` (a volume) and the tools under `/opt` or `/usr/local`. For examples,
see `deploy/toolchains/go.sh` and the plug-in's `src/fab_stack_zig_dummy/toolchain/zig.sh`.

In this repository, `deploy/toolchains/install.sh` runs every `<id>.sh` (or the ones in the
`FAB_STACKS` build arg). An external package ships its script inside the package.

## 4. Install it where it runs

| Mode | The package (profile) | The toolchain |
|---|---|---|
| local | `uv pip install <package>` into the environment fab runs from | on the host's `PATH` (run the installer, or install the tools yourself) |
| docker / k8s | in the **fabric** image (the registry lives there) | in the **goose** image (checks run there) |

Derived images for docker or k8s:

```dockerfile
# fabric: the profile
FROM fab-fabric:local
USER root
COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /usr/local/bin/uv
RUN uv pip install --python /opt/fab/bin/python fab-stack-zig-dummy
USER 10001
```

```dockerfile
# goose: the toolchain
FROM fab-goose:local
USER root
COPY zig.sh /tmp/zig.sh
RUN sh /tmp/zig.sh && rm /tmp/zig.sh
USER 10001
```

Set both `FAB_FABRIC_IMAGE` and `FAB_GOOSE_IMAGE` to the derived images' tags and run
`fab --deploy docker`. With both set, deploy does not build; it pulls only images that are
missing, so local tags are used as they are.

Then check it: `fab --stacks` lists the stack, and `fab --doctor` shows its tools as available.

## 5. Test it

- **Unit tests** for `detect` and `checks`, with no toolchain (see
  `tests/unit/test_rust_profile.py`): which files are detected, and which commands are planned
  for which layouts.
- **Stack tests** with the real toolchain (`tests/stacks/test_<id>.py`, marker
  `stack_<id>`, run by `scripts/stack-tests.sh` in the goose image). Use small sample projects
  in `tests/fixtures/sample_projects/<id>/`: one that passes and one that fails for each kind
  of check, so a broken check can never quietly pass.
- For an external package: a test like `tests/integration/test_stack_plugin.py`. Build the
  wheel, install it into its own directory, and assert that `fab --stacks` and `GET /stacks`
  list the stack.

Update SPEC.md §3 (the stacks table) when the stack is part of this repository.
