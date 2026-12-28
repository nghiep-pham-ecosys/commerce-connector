# Commands for commerce-connector. Run `just` to list them.
# Tool versions are pinned in .mise.toml; outside an activated shell use `mise exec -- just ci`.
set shell := ["bash", "-cu"]

# List the recipes
default:
    @just --list --unsorted

# Unit tests (stdlib unittest, files tests/test_*.py)
test:
    python3 -m unittest discover -v -s tests -p 'test_*.py'

# Lint GitHub workflows
actionlint:
    actionlint
    @echo "actionlint: ok"

# Secret scan: the working tree (skips gitignored tool folders), then the full git history.
# The history scan has no allowlist: a force-committed secret under a skipped path still fails.
gitleaks:
    gitleaks dir --config .gitleaks-worktree.toml --redact --no-banner -v .
    gitleaks git --redact --no-banner -v .

# Everything CI runs
ci: test actionlint gitleaks
