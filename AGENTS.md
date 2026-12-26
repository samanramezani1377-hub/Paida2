# Repository instructions for AI agents and automation

## Who may work on the `claude` branch

**Only Claude may work on this branch.** Every other agent, bot or automation
must not commit to it, merge into it, rebase it, delete it or change its
settings. The owner is the only exception.

## Rules

- Without a direct command from the owner, do not create a workflow, branch or
  Pull Request. There is exactly one workflow: `.github/workflows/ci.yml`.
- The owner asked for this `claude` branch directly. Work of this line stays on
  it; do not change `main` from here.
- Never force-push or rewrite history.
- CI never commits, publishes or uploads data.
- Do not run tests or builds locally; commit, push and let CI check.

## Data

- The real Paida data must never be lost. Never write to, delete or replace the
  `paida-data` or `paida-images-v*` artifacts of `samanramezani1377-hub/Paida`.
- That repository is read-only from here.
- Migration opens its source read-only and verifies every table.
- One data directory and one backup. A failed backup never removes the good one.
- Ask the owner before any destructive step or server switch.
- Never commit tokens, passwords or data files.
