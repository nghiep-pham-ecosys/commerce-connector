# Commands for commerce-connector. Run `just` to list them.
# Tool versions are pinned in .mise.toml; outside an activated shell use `mise exec -- just ci`.
set shell := ["bash", "-cu"]

# List the recipes
default:
    @just --list --unsorted

# Start Postgres on 127.0.0.1:55440 and wait until it is ready
db-up:
    docker compose up --detach --wait

# Stop Postgres; the data stays in its volume
db-down:
    docker compose down

# Create the roles and the development database, then apply the migrations
db-migrate:
    uv run --locked python -m commerce_connector.setup_database
    uv run --locked python -m commerce_connector.migrate

# Start the webhook intake on 127.0.0.1:8080. The README lists the variables it needs.
intake:
    uv run --locked python -m commerce_connector.intake

# Start the event worker. The README lists the variables it needs.
worker:
    uv run --locked python -m commerce_connector.worker

# Events that ran out of tries: `just dead-events list --shop <id>`, then `just dead-events replay --shop <id>`
dead-events *arguments:
    uv run --locked python -m commerce_connector.dead_events {{ arguments }}

# Compare the shops with the copy and repair it: `just reconcile --help`. It needs the variables of the worker.
reconcile *arguments:
    uv run --locked python -m commerce_connector.reconcile {{ arguments }}

# Connect a shop or authorise it again: `just connect --help`. Secrets are asked for, never arguments.
connect *arguments:
    uv run --locked python -m commerce_connector.connect {{ arguments }}

# Encrypt all stored secrets with the first key of the list, then count what still uses another one
rotate-keys *arguments:
    uv run --locked python -m commerce_connector.rotate_keys {{ arguments }}

# All tests (unittest, files tests/test_*.py). They need `just db-up` and use databases of their own.
test:
    uv run --locked python -m unittest discover -v -s tests -p 'test_*.py'

# Lint GitHub workflows
actionlint:
    actionlint
    @echo "actionlint: ok"

# Secret scan: the working tree (skips gitignored tool folders), then the full git history.
# The history scan has no allowlist: a force-committed secret under a skipped path still fails.
gitleaks:
    gitleaks dir --config .gitleaks-worktree.toml --redact --no-banner -v .
    gitleaks git --redact --no-banner -v .

# Everything CI runs. Starts Postgres if needed and leaves it running (`just db-down` stops it).
ci: db-up test actionlint gitleaks
