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
| `just ci` | everything CI runs: all tests, actionlint, gitleaks. Starts Postgres and leaves it running |
| `just db-up`, `just db-down` | start and stop Postgres on `127.0.0.1:55440`; the volume stays |
| `just db-migrate` | create the roles and the development database, apply the migrations |
| `just intake` | start the webhook intake on `127.0.0.1:8080`; needs the variables in the README |
| `just worker` | start the event worker; needs the variables in the README. Without the Shopify ones it serves only WooCommerce |
| `just reconcile [--once] [--shop <id> --kind changes\|full] [--report]` | compare shops with the copy, repair it, show the reports |
| `just connect own-store\|authorize\|woocommerce` | connect a shop or authorise it again; asks for secrets, never takes them as arguments |
| `just rotate-keys` | encrypt all stored secrets with the newest key, then count what still needs an old one |
| `just dead-events list\|replay --shop <id>` | show or retry the events that ran out of tries |
| `just test` | all tests (`unittest`, files `tests/test_*.py`); fails without Postgres |

## Database rules

- A new tenant table gets its policy and grants in the same migration, right after `create table`
  (`src/commerce_connector/migrations/0001_tenant_tables.sql` shows the pattern). A test fails otherwise.
- Never change a migration that is on `main`. Write a new file.
- Work on tenant data only inside `db.tenant_transaction`.
- Every write of a comparison goes through the connection that holds its lock (`reconcile.Run.conn`). Never open another.
- Write the common model only through `model.store`, and the status of an event only through `Worker._let_go`.

## Secret rules

- Get a credential only through `tokens.TokenProvider` (`get`, `replace`). Write a token or key only under `credentials.lock`.
- Ask a platform only through `platform_http.PlatformHttp`. Keep plain secrets out of functions that raise.
- A test with secrets extends `token_support.TokenTest`: it searches all logs and tracebacks for them.

## Shopify rules

- Send a query only through `shopify_client.ShopifyClient`: it keeps the cost budget and checks every answer for errors.
- Write queries in `shopify_queries.py`. A test refuses a field that is not on its list, and a cost above 1,000 points.
- The API version is written in one place, `shopify_client.API_VERSION`.

## Mapper rules

- A mapper is a pure function. Read a platform field only through `mapping.Fields`: missing or wrong is an error that
  names the field, never its value, and never a default.
- Status values live only in `statuses.py`. A new platform needs a client, a mapper, one line in `readers.py` and a
  class in `lists.py`.
- Which total and which quantity we use: `docs/data-model.md`, "Which total".

## WooCommerce rules

- Send a request only through `woocommerce_client.WooCommerceClient`: it keeps the pace and checks every answer.
- Status 200 proves nothing, and 404 alone never means "does not exist" ([ADR 0004](docs/adr/0004-woocommerce-client.md)).
- A new field goes into the lists at the top of the client and into `FieldTest`. Never put a key into an address.

## Ship

Commit `type: description` with a body line `Refs <repo>#<n>`; never `Fixes` or `Closes`.
PR checks: `ci-result` and `pr-title`. Merge only through `tools/ship/merge` in `ecosys` (skill `ship`).
