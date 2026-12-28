# 0007: A flash is approved per flash plan, not per run

**Status:** accepted (Phase 7)

**Context.** Flashing a physical board is an outward, partly irreversible action. The spec
requires explicit permission for each run. A run may flash more than once (fix, then flash
again), and the firmware a human approved must be the firmware that is written. Some ESP32
operations (eFuses, secure boot, flash encryption) can brick a board permanently.

**Decision.** With `FAB_HIL_ENABLED`, VERIFY ends, after all other checks pass, by building a
**flash plan** from the profile's `hil()` hook: the port, every build file with size and sha256,
and every command. Its id is a hash of all of that. VERIFY asks `hil_flash` with the plan as
context, and runs the HIL checks only when the latest decision names this plan id.
- A rejection finishes without the board.
- Changed firmware changes the id, so VERIFY asks again.
- Before anything runs, every argument is checked against a pattern for eFuse, `espsecure`,
  secure-boot and flash-encryption operations; a match fails the stage.

**Consequences.**
- Consent is tied to exact bytes, and a human sees what will be written.
- After the answer, VERIFY reuses its passed checks if the source tree is unchanged
  (`Run.verified_tree`), instead of running them twice.
- On macOS Docker cannot pass USB through; the documented route is an RFC 2217 bridge, which
  exposes the board on the network while it runs (`docs/hil.md`).
