# ADR 0001: Stack and tenancy

- **Status:** Accepted as a design. No code exists yet; every part is planned.
- **Date:** 2026-12-28
- **Issue:** [#1](https://github.com/nghiep-pham-ecosys/commerce-connector/issues/1)
- **Links checked:** 2026-12-28, for every platform and tool page linked here

## Context

- Many shops of many tenants share one connector. One forgotten filter must not show the orders of another tenant.
- The project must run on one machine, for free, with no hosted service.
- Two platforms need two kinds of credentials. Some of them expire within hours.
- The code should show the hard parts (locks, retries, limits), not hide them in a framework.

## Decision

### 1. One Python code base, three processes

Python 3.12, synchronous code. The three processes share one package and one database:

| Process | Job |
|---|---|
| `intake` | receives webhooks |
| `worker` | applies events |
| `reconcile` | runs the scheduled comparison, in a simple loop |

### 2. Tools

| Need | Choice | Why |
|---|---|---|
| Database | Postgres 18, in Docker Compose and as a CI service | [Supported until November 2030](https://www.postgresql.org/support/versioning/); version 19 is only weeks old |
| Queue | a table in the same Postgres | [`SKIP LOCKED`](https://www.postgresql.org/docs/18/sql-select.html) lets several workers claim rows without waiting for each other |
| Web framework | Flask, served by Waitress | Two webhook routes need the raw body and little else; Waitress [needs only the standard library](https://docs.pylonsproject.org/projects/waitress/en/stable/) |
| Driver | psycopg 3, plain SQL | Transactions and tenant settings stay visible in the code |
| Migrations | numbered SQL files and a small runner | Policies, roles and functions are SQL anyway |
| HTTP client | httpx, synchronous | It has a [timeout by default](https://www.python-httpx.org/advanced/timeouts/) |
| Encryption | `cryptography`, `MultiFernet` | Authenticated encryption with [key rotation](https://cryptography.io/en/latest/fernet/) |
| Dependencies | uv with a lock file | Already used in the workspace |
| Tests | `unittest`, a real Postgres, a local fake platform server | Row level security cannot be tested with a mock |

The migration runner applies each file once, in order, in a transaction, under one advisory lock. It records the file
name and hash. Migrations only go forward.

### 3. Tenancy: one schema, `tenant_id`, row level security

- Every tenant table has `tenant_id`. Row level security is enabled **and forced** on each one.
- Each transaction starts with `set_config('app.tenant_id', <id>, true)`. The value
  [ends with the transaction](https://www.postgresql.org/docs/18/functions-admin.html), so a pooled connection does
  not carry it to the next tenant.
- The policy is the same everywhere, for reading and for writing:

  ```sql
  tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid
  ```

  Without a tenant the value is null, so no row matches. The failure is "no data", not "all data".
- Foreign keys and unique keys include `tenant_id`. Postgres
  [does not apply row security to these checks](https://www.postgresql.org/docs/18/ddl-rowsecurity.html), so a key
  without it could link to, or reveal, a row of another tenant.
- One exception: a shop can be connected only once in the whole system. A second tenant that tries learns that the
  shop is taken. This is accepted.

Three database roles:

| Role | Rights |
|---|---|
| `connector_owner` | owns the tables and runs migrations; the forced policy applies to it too |
| `connector_app` | used by all three processes; owns nothing and has no `BYPASSRLS` |
| `connector_router` | cannot log in; has `BYPASSRLS`; owns the three functions below and nothing else |

Some steps come before the tenant is known. They use three narrow `SECURITY DEFINER` functions:

| Function | Returns |
|---|---|
| find a shop by its public key | tenant id and shop id |
| claim due events | event id, tenant id, shop id and claim token |
| list shops that are due for reconciliation | tenant id and shop id |

They return ids only. They follow the Postgres advice on
[writing such functions safely](https://www.postgresql.org/docs/18/sql-createfunction.html): a fixed `search_path`, and
execute rights for `connector_app` only.

**Limit of this design:** the application sets its own tenant id. Row level security therefore stops a forgotten
filter. It does not stop an attacker who can run any SQL as the application. Queries use parameters for that reason.

### 4. Tokens: one provider per shop

The platform clients ask one interface for a credential. They do not know how it was made.

| Kind | Use | Facts |
|---|---|---|
| Shopify client credentials | first; own development stores | app and store must be in the same organization; the token lives 24 h and has no refresh token ([source](https://shopify.dev/docs/apps/build/authentication-authorization/client-credentials-grant)) |
| Shopify authorization code | second; other shops | the offline token lives 1 h, the refresh token 90 days ([source](https://shopify.dev/docs/apps/build/authentication-authorization/access-tokens)) |
| WooCommerce key and secret | all WooCommerce shops | HTTP Basic over HTTPS; a key can be read-only ([source](https://developer.woocommerce.com/docs/apis/rest-api/authentication/)) |

Rules for the authorization code grant:

- Ask for an expiring token with `expiring=1`. The
  [documented default](https://shopify.dev/docs/apps/build/authentication-authorization/migrate-to-expiring-offline-access-tokens)
  is still a non-expiring one, but new apps must use expiring tokens.
- One caller at a time per shop. Shopify says that
  [a refresh and a new request must not overlap](https://shopify.dev/docs/apps/build/authentication-authorization/access-tokens),
  because each one retires the other's result. The provider locks the credential row, checks again if a refresh is
  still needed, refreshes and saves the new pair in the same transaction.
- This lock is held during one HTTP call. That is accepted: the call has a short timeout, only callers for the same
  shop wait, and a crash releases the lock.
- After a lost answer, retry with the refresh token that is stored. It stays valid until the new one is used, a new
  token is acquired, 30 days after its first use, or its own expiry, whichever comes first (same source).
- A 401 with `invalid_grant` means "authorize again". The shop is paused and reported. It is not retried.

### 5. Secrets at rest

- Tokens, consumer keys and webhook secrets are encrypted in the application, before they reach Postgres.
- The encrypted text also holds the tenant id and shop id. They are checked after decryption, so a value copied to
  another row is refused.
- The key list comes from the environment. The first key encrypts, all keys decrypt. Rotation adds a key, encrypts the
  rows again and removes the old key.
- The Shopify client secret belongs to the app, not to a shop. It stays in the environment and never enters the database.
- A database dump alone does not reveal a token. A stolen machine with both the key and the database does.
- A lost key means that every shop must connect again. No orders are lost.
- Secret values have a type whose text form is masked, so a log line or an error cannot print them.

## Rejected options

| Option | Why not |
|---|---|
| One database per tenant | Strongest separation, but every migration, connection pool and backup is repeated per tenant |
| One schema per tenant | Same repetition; a wrong `search_path` fails silently |
| Filters in the application only | One forgotten `WHERE` shows another tenant's orders |
| A broker (Redis, RabbitMQ, Kafka) | A second service, and event and result can no longer share one transaction |
| SQLite | No row level security and one writer at a time |
| FastAPI | Its main gain is typed bodies, but the signature needs the raw bytes first |
| Starlette or another async framework | The rest of the code is synchronous; two styles cost more than they give at this size |
| `http.server` from the standard library | Python's own docs [do not recommend it for production](https://docs.python.org/3.12/library/http.server.html) |
| Shopify's Python package [`shopifyapp`](https://github.com/Shopify/shopify-app-python) | It covers one of two platforms, and the token lock and cost budget are parts this project wants to show. It is a good reference to compare with, and a better start for an app that serves only Shopify |
| asyncpg | It is [built for `asyncio`](https://magicstack.github.io/asyncpg/current/) |
| psycopg2 | The older generation; a new project has no reason to start there |
| SQLAlchemy ORM | Hides when a transaction starts, which is where the tenant is set |
| Alembic | [Made for SQLAlchemy](https://alembic.sqlalchemy.org/en/latest/), which is not used here |
| Flyway or dbmate | One more binary for a job of a few dozen lines |
| `requests` | No timeout unless each call sets one |
| `pgcrypto` for tokens | Keys and plain text [reach the database server](https://www.postgresql.org/docs/18/pgcrypto.html) |
| Disk encryption only | Does not protect a dump or a backup |
| A secret manager or cloud key service | A paid or extra service; right for a hosted product, not here |

## Consequences

- One `docker compose up` for Postgres is the only service to start.
- A test must fail when a new tenant table has no policy ([#2](https://github.com/nghiep-pham-ecosys/commerce-connector/issues/2)).
- `connector_router` is the most sensitive role. Its functions stay few and small, and each one gets its own test.
- Creating a role with `BYPASSRLS` needs a superuser once, at setup. A managed Postgres may not allow it.
- psycopg 3 is under the LGPL. It is used as an unchanged dependency, not copied into this repo.

## Revisit when

- the connector must run as a hosted service;
- one tenant needs its own region or its own backup;
- the event table becomes the bottleneck in a load test against the fake server.
