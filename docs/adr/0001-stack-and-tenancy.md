# ADR 0001: Stack and tenancy

- **Status:** Accepted. Issue [#2](https://github.com/nghiep-pham-ecosys/commerce-connector/issues/2) built the first
  tables, the roles, the migration runner and three of the router functions. Issue
  [#3](https://github.com/nghiep-pham-ecosys/commerce-connector/issues/3) built the intake process and
  the encryption of section 5, without the rotation job. Issue
  [#4](https://github.com/nghiep-pham-ecosys/commerce-connector/issues/4) built the worker and
  one more router function. Issue [#5](https://github.com/nghiep-pham-ecosys/commerce-connector/issues/5) built the
  token provider of section 4, the rotation job and the command that connects a shop. Issue
  [#6](https://github.com/nghiep-pham-ecosys/commerce-connector/issues/6) built the Shopify client. Everything else is planned.
- **Date:** 2026-12-28
- **Issue:** [#1](https://github.com/nghiep-pham-ecosys/commerce-connector/issues/1)
- **Links checked:** 2026-12-28, for every platform and tool page linked here

## Context

- Many shops of many tenants share one connector. One forgotten filter must not show the orders of another tenant.
- The project must run on one machine, for free, with no hosted service.
- Two platforms need two kinds of credentials. Some of them expire within hours.
- The hard parts (locks, retries, limits) should stay visible in the code.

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
| HTTP client | httpx, synchronous, on a network layer of our own | It has a [timeout by default](https://www.python-httpx.org/advanced/timeouts/). That one is per step, so our layer adds one deadline for the whole call (section 4) |
| Encryption | `cryptography`, `MultiFernet` | Authenticated encryption with [key rotation](https://cryptography.io/en/latest/fernet/) |
| Dependencies | uv with a lock file | Already used in the workspace |
| Tests | `unittest`, a real Postgres, a local fake platform server | Row level security cannot be tested with a mock |

The migration runner applies each file once, in order, in a transaction, under one advisory lock. It records the file
name and hash. Migrations only go forward. A data migration must set each tenant in turn; without one it changes
nothing (section 3).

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
- Two exceptions in the table `shop`: the normalised shop address is unique in the whole system, and the shop key is
  unique per platform, because the intake looks for it before the tenant is known. A second tenant that tries to
  connect the shop learns that it is taken. This is accepted. For WooCommerce the address is separate from the random
  webhook key.
  Two different addresses that lead to the same site are not detected.
- Primary keys are a third, accepted exception. They hold the id alone, so they show that an id exists, but only to
  somebody who already knows that random UUID.

Three database roles:

| Role | Rights |
|---|---|
| `connector_owner` | owns the tables and runs migrations; the forced policy applies to it too. It may switch to `connector_router`, only to hand over the functions |
| `connector_app` | used by all three processes; owns nothing and has no `BYPASSRLS` |
| `connector_router` | cannot log in; has `BYPASSRLS`; owns the five functions below and nothing else |

Some steps come before the tenant is known. They use five narrow `SECURITY DEFINER` functions:

| Function | Returns |
|---|---|
| find a shop by its public key | tenant id and shop id |
| claim due events | event id, tenant id, shop id and claim token |
| list dead events that no worker has logged, each one once | event id, tenant id and shop id |
| list shops that are due for reconciliation | tenant id and shop id |
| list all shops, for key rotation | tenant id and shop id |

They return ids only. They follow the Postgres advice on
[writing such functions safely](https://www.postgresql.org/docs/18/sql-createfunction.html):

- The `search_path` is fixed, with `pg_temp` last.
- Execute is revoked from `PUBLIC` in the same transaction that creates the function. Only `connector_app` gets it.
- `BYPASSRLS` gives no table rights, so `connector_router` gets narrow ones: read `shop`, `raw_event` and
  `reconciliation_run`; update `raw_event` and the column `shop.last_claimed_at`.
- `connector_app` is not a member of `connector_router` or `connector_owner`.
- `connector_owner` is a member of `connector_router` without `INHERIT`. A migration needs this to make
  `connector_router` the owner of a function. A migration that switches the role on purpose can therefore pass the
  policies, so migrations need a review.

The function that lists shops due for reconciliation, and the right to read `reconciliation_run`, come with that table
([#8](https://github.com/nghiep-pham-ecosys/commerce-connector/issues/8)).

**Tests connect as `connector_app`.** The default user of the Docker image is a superuser and passes every policy, so
an isolation test with that user proves nothing. The test that looks for missing policies has a short list of named
exceptions, such as the table of the migration runner.

**Limit of this design:** the application sets its own tenant id. Row level security therefore stops a forgotten
filter. It does not stop an attacker who can run any SQL as the application. Queries use parameters for that reason.

### 4. Tokens: one provider per shop

The platform clients ask one interface for a credential. They do not know how it was made.

| Kind | Use | Facts |
|---|---|---|
| Shopify client credentials | first; own development stores | app and store must be in the same organization; the token lives 24 h and has no refresh token ([source](https://shopify.dev/docs/apps/build/authentication-authorization/client-credentials-grant)) |
| Shopify authorization code | second; other shops | the offline token lives 1 h, the refresh token 90 days ([source](https://shopify.dev/docs/apps/build/authentication-authorization/access-tokens)); see the limits below |
| WooCommerce key and secret | all WooCommerce shops | HTTP Basic over HTTPS; a key can be read-only ([source](https://developer.woocommerce.com/docs/apis/rest-api/authentication/)) |

**One caller at a time per shop, for every Shopify grant.** Shopify says that
[a refresh and a new request must not overlap](https://shopify.dev/docs/apps/build/authentication-authorization/access-tokens),
because each one retires the other's result. The provider takes a
[transaction-level advisory lock](https://www.postgresql.org/docs/18/explicit-locking.html) on the shop id. Then it
checks again if a new token is needed, asks for it and saves the result in the same transaction.

- The lock covers the first request, a refresh, a new authorization and the key rotation. A lock on the credential row
  would miss the first request, because that row does not exist yet.
- A `FOR UPDATE` lock on the `shop` row is not used. It would block the foreign key check of each new event, so the
  intake would wait for the platform.
- The lock is held during one HTTP call, in an open transaction. That is accepted. The transaction has no row locked
  during the call, so new events and the worker go on, and `VACUUM` is held back for some seconds at most. Only token
  callers of the same shop wait. Whoever loses the lock has lost the connection too, and can save nothing.
- **Worst case.** One call of the provider lasts at most 25 s, from the wait for the lock to the commit. The request
  gets at most 10 s of that and ends 4 s before the deadline, so there is time to save the answer. A caller that
  waits too long gets a temporary error and sends nothing. A crash frees the lock at once. If a process freezes,
  Postgres ends its transaction 14 s after the last statement. These numbers are starting values.
- If the platform is down, each waiting caller sends its own request when its turn comes, and stops at its own
  deadline.

Rules for the authorization code grant:

- Ask for an expiring token with `expiring=1`. The
  [documented default](https://shopify.dev/docs/apps/build/authentication-authorization/migrate-to-expiring-offline-access-tokens)
  is still a non-expiring one, but new apps must use expiring tokens.
- After a lost answer, retry with the refresh token that is stored. It stays valid until the new one is used, a new
  token is acquired, 30 days after its first use, or its own expiry, whichever comes first
  ([source](https://shopify.dev/docs/apps/build/authentication-authorization/access-tokens#token-refresh)). The
  same holds if the process stops between the answer and the commit. If no try succeeds in that time, the shop must be
  authorised again.
- A 401 with `invalid_grant` means "authorize again"
  ([source](https://shopify.dev/docs/apps/build/authentication-authorization/implement-token-exchange#refresh-an-expiring-offline-token)).
  The shop gets the status `authorize_again` and is reported. It is not retried. Its events wait
  ([ADR 0002](0002-webhook-intake-and-reconciliation.md#3-worker-claim-read-apply)).
- The code is sent only if at least 5 s are left for the request. After a long wait for the lock the call ends before
  it sends anything, and the code can be used again.
- An authorization code works once. If the answer to it is lost, the shop must be authorised again, because the lost
  pair has [retired the stored one](https://shopify.dev/docs/apps/build/authentication-authorization/access-tokens#offline-access-tokens).
- A shop that sends no token request for 90 days, for example because it is paused, must be authorised again.

**What the clients see.** `get` returns a valid credential. `replace` reports that one was refused, and gives another:
the newer one if there is one, else the result of one token request. If that one is refused too, the shop becomes
`authorize_again`. So a refused token never leads to a loop. This holds only until the token expires: a refusal after
that says nothing about the authorization, and leads to a new token. A WooCommerce key does not expire; a refused one stops the
shop at once.

| Answer to a token request | Meaning |
|---|---|
| no complete answer, 5xx, or a 200 that cannot be read | temporary; nothing changes |
| 429 | throttled; `Retry-After` counts if it is there |
| refresh: 401 with `invalid_grant`; client credentials: a 4xx with [`app_not_installed` or `shop_not_permitted`](https://shopify.dev/docs/apps/build/authentication-authorization/client-credentials-grant) | the shop becomes `authorize_again` |
| any other, for example 403 for a wrong client secret | `setup`: our own fault. It is tried again like a temporary error and never stops a shop, because it would stop all of them |

**A new authorization** makes the shop active again. A shop that was paused by hand stays paused. It also raises
`shop.authorization_number`. The worker needs that number to ignore a late refusal of the old token (ADR 0002,
section 3).

- The scopes are checked before a token is stored. If the merchant left one out, nothing is stored. After an
  authorization code, the shop then becomes `authorize_again`, because its old pair is retired.
- Without `read_all_orders`, the visible window of the shop is set to
  [60 days](https://shopify.dev/docs/api/usage/access-scopes#orders-permissions). This is checked at each new token,
  because the scope can go away later.

**The callback has no HTTP route.** The command prints the authorization address. The person pastes the address that the
browser lands on, and the command checks it: `state`, signature, shop name and code. The state lives only in that
command. A route would need a public address, a place for the state and a page for the merchant. Nothing in v0.1.0 needs
them, because it does not connect shops of other merchants.

**Where a secret may go.** The name of a Shopify shop must match the
[documented pattern](https://shopify.dev/docs/apps/build/authentication-authorization/authenticate-standalone-apps#validate-the-shop-domain)
before each use, whatever the database holds. Requests use HTTPS with a checked certificate. They follow no redirect and
read no proxy variable. The tests use the same client over real TLS, so there is no switch that turns this off.

**One deadline per call.** The timeouts of httpx are for single steps: a server that sends one byte at a time could hold
a call, and the lock, for ever. A small network layer below httpx gives every step only the time that is left, the name
lookup and the TLS handshake included.

**Limits outside the own organization.** A custom app
[may serve one merchant only](https://www.shopify.com/legal/api-terms) (our reading, not legal advice). It also needs
an enforced [IP allowlist](https://shopify.dev/docs/apps/build/dev-dashboard/ip-allowlist): apps created after
2026-11-20 already do, all apps do from 2027-01-01. Many merchants through this grant would mean a public app with a
review by Shopify. v0.1.0 does not go there.

### 5. Secrets at rest

- Tokens, consumer keys and webhook secrets are encrypted in the application, before they reach Postgres.
- The encrypted text also holds the tenant id, the shop id and the kind of the secret. They are checked after
  decryption, so a value copied to another row is refused, also to another row of the same shop. A secret that changes
  its kind must be encrypted again.
- The kind was added on 2026-12-28, before any real data existed. Text from before that has no kind and is refused.
  There is no path that still reads it: a local test shop must be connected again.
- The key list comes from the environment. The first key encrypts, all keys decrypt. Each row stores a short id of its
  key, never the key.
- Rotation has a fixed order. First every process gets the list with the new key in front. Then a job takes the list
  of all shops, sets the tenant for each one, takes the shop's token lock and encrypts its rows again. The lock stops
  the job from writing an old pair over a new one. The old key is removed only after a count per tenant shows that no
  row uses it.
- The job cannot know which key is the new one. With the list in the wrong order it changes nothing and counts zero. So
  it ends with the place and the id of the key to keep and of each key that can go, and a person compares them. With
  one key in the list it says that nothing can be removed.
- The job also locks the rows of the shop, because a webhook secret can be stored without the token lock. Each shop is
  one transaction, so the job can stop and start again at any point. A row that no key decrypts is reported and left as
  it is, and the other shops go on. The count then stays above zero, so the old key stays too.
- An access token and its refresh token are one encrypted text in one row. So a new pair is saved as a whole or not at
  all.
- The Shopify client secret belongs to the app, not to a shop. It stays in the environment and never enters the database.
- A database dump alone does not reveal a token. A stolen machine with both the key and the database does.
- A lost key means that every shop must connect again. No orders are lost.
- Secret values have a type whose text form is masked, so a log line or an error cannot print them. A function that has
  to hold the plain text returns a problem instead of raising it. So the traceback of an error that the connector raises
  holds no secret, not even in a local variable.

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
| Shopify's Python package [`shopifyapp`](https://github.com/Shopify/shopify-app-python) | It covers one of two platforms, and the token lock and the cost budget are the parts this project exists to build. It is a good reference to compare with, and a better start for an app that serves only Shopify |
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

- the connector must run as a hosted service, or for shops of other merchants;
- one tenant needs its own region or its own backup;
- the event table becomes the bottleneck in a load test against the fake server.
