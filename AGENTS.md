# Repository instructions for AI agents and automation

Read `docs/PLAN_FA.md` and `docs/SOURCE_MAP_FA.md` before any work.

## Branches and pull requests

- Do not create a branch or Pull Request unless the owner explicitly asks for it in the current conversation. Work on `main`.
- Never force-push or rewrite history.
- Do not merge or close a Pull Request unless the owner explicitly asks.

## Testing

- Do not run tests locally. Commit and push; GitHub Actions tests. Do not wait for results; the owner says when to check them.
- Do not publish a Release while CI is not green.

## Source repository

- `samanramezani1377-hub/Paida` is read-only from here: no commits, tags, releases, workflow changes or deletions.

## Data

- The real crawl data must never be lost. Never write to, delete or replace the `paida-data` or `paida-images-v*` artifacts.
- Migration opens its source read-only.
- Never mix synthetic test data with real data.
- Ask the owner before any destructive step or server switch.
- Never commit tokens, passwords or data files.
