# Fork guidance (pebble-tech/hermes-agent)

This file is fork-only; upstream has no CLAUDE.md. Claude Code stops reading `AGENTS.md` on its own once a CLAUDE.md exists, so both are imported here. `AGENTS.md` is upstream's and stays unedited; fork rules live in `FORK.md`.

@AGENTS.md

@FORK.md

Sync failures: follow the `recover-fork-sync` skill (`.cursor/skills/recover-fork-sync/SKILL.md`; also linked from `.claude/skills/` and `.agents/skills/`).

On a personal machine, run only focused tests and a carry's own test files. Never run `carry_test_gate.py` or a full suite there; the sync runs the gate in CI.
