# fab-stack-go-dummy

An example of a fab stack that lives outside the fab repository (see `docs/adding-a-stack.md`).
It is a test fixture: `tests/integration/test_stack_plugin.py` builds and installs it.

- `src/fab_stack_go_dummy/__init__.py`: the `go` profile (detects `go.mod`; `go build`,
  `go test`, `go vet`, `gofmt -l`).
- `src/fab_stack_go_dummy/toolchain/go.sh`: its toolchain installer for the goose image.
