# Working on baton

- `DESIGN.md` is the source of truth. If code and design disagree, fix the code,
  or stop and say the design needs changing. Do not silently diverge.
- One file: `baton` (Python 3.9+, stdlib only, executable, `#!/usr/bin/env python3`).
- English for code, comments, CLI messages and prompts. Keep comments sparse.
- No personal paths, user names, or model names hardcoded in code or tests.
- Never put real secrets anywhere. Test fixtures for the secret guard must be
  obviously fake and assembled at runtime so scanners do not flag the repo.
- Tests: `python3 -m unittest discover -s tests -v`. No network, no real agent
  CLIs; use the fakes in `tests/fakes/`. All tests must pass before you finish.
- Do not touch `~/.baton`, `~/.claude`, `~/.codex` or anything outside this repo.
- Do not commit; the reviewer commits.
