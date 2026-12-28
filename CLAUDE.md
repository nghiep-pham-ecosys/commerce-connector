# commerce-connector: agent notes

A multi-tenant connector that keeps orders and stock in step between online shops and one common model.

- Org `nghiep-pham-ecosys`, area `lab`, public repo, default branch `main`.
- The workspace rules apply: read `../../CLAUDE.md` (the `ecosys` root) first. This file imports nothing.
- Sessions start at the workspace root. A session opened here still follows the root rules.
- Public repo: no personal data, no employer, client or recruiter names, no contact details, no claude.ai links
  (spec §10.2). Tests use synthetic data only (Example Co, Acme).
- Design: read `docs/adr/` (decisions), `docs/data-model.md` and `docs/failure-modes.md` before any code.

## Commands

| Command | Does |
|---|---|
| `just ci` | everything CI runs: unit tests, actionlint, gitleaks |
| `just test` | unit tests (`unittest`, files `tests/test_*.py`) |

## Ship

Commit `type: description` with a body line `Refs <repo>#<n>`; never `Fixes` or `Closes`.
PR checks: `ci-result` and `pr-title`. Merge only through `tools/ship/merge` in `ecosys` (skill `ship`).
