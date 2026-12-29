# 0008: Redact secrets where text leaves, including the store

**Status:** accepted (Phase 4; extended to every sink in Phase 8)

**Context.** fab holds API keys, a GitHub token, a Jira token, a webhook URL, a runner token and
a MongoDB password. Text from goose, checks and errors flows into logs, MongoDB (and from there
the API, CLI and TUI), commits, pull requests, Jira comments and notifications. A project's own
output may contain tokens too.

**Decision.** One `Redactor` masks the configured secret values (longest first) and well-known
token shapes. It is applied:
- by a logging filter on the run log and the console;
- in the repository layer, before check output, run errors, interaction text and event payloads
  are stored;
- in DELIVER, on the commit message, PR title and body;
- in the Jira write-back, on comments;
- in the notifier, on webhook and desktop payloads.

Separately, secrets never reach goose or the checks: they are not in prompts, and the child
environment is filtered.

**Consequences.**
- Readers (API, CLI, TUI) never need to remember to redact: the store only has masked text.
  The logs endpoint redacts again for old files.
- A secret that is part of a project's own data is masked in fab's records too. That is the
  intended trade-off.
- `tests/integration/test_redaction.py` pushes every configured secret through every sink, using
  values that are not token-shaped, so by-value masking is what it proves.
