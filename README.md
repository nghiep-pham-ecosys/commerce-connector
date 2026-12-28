# commerce-connector

A multi-tenant connector that keeps orders and stock in step between online shops and one common model.

Status: **active** · Area: `lab` · Part of the [`nghiep-pham-ecosys`](https://github.com/nghiep-pham-ecosys) workspace.

> **Early stage.** Built and tested: the Postgres schema with row level security per tenant, the migration runner and
> the functions that find a shop and claim an event. Nothing talks to a shop yet; everything else below is planned.
> The [open issues](https://github.com/nghiep-pham-ecosys/commerce-connector/issues) are the work list.

Planned to work with Shopify and WooCommerce. This project is not affiliated with, endorsed by or sponsored by
Shopify or WooCommerce. The names are used only to say which platforms the connector reads.

## The problem

A shop platform can tell you about a change with a webhook. That message can come twice, late, in the wrong order or
never. A copy of the orders that trusts webhooks alone becomes wrong, and nothing shows it.

The planned answer: treat a webhook as a hint, read the real state from the platform, and compare both sides on a
schedule. The comparison (reconciliation) is what makes the copy correct. Webhooks only make it fast.

## What it will do

- Connect many shops of many tenants to one database, and keep the tenants apart inside Postgres.
- Read orders, products, variants and stock from Shopify (GraphQL Admin API) and WooCommerce (REST API `wc/v3`).
- Store them in one [common model](docs/data-model.md), with the source id and the source time on every row.
- Accept webhooks: verify, store, answer, and do the work later.
- Compare each shop with the copy on a schedule, repair the copy and write a report.

## What it will not do

- **No writes to a shop.** Read-only scopes. A repair changes the copy, never the shop.
- **No personal data.** No name, address, e-mail, phone number, customer id or free-text note is stored.
- **No hosted service.** It runs locally. Users bring their own app and credentials.
- **No tax rules and no currency conversion.** Amounts stay in the shop currency.
- **No bulk queries, no embedded app, no storefront** in v0.1.0.
- **No speed or uptime numbers of a platform.** Load tests use a local fake server only.

## How data flows

```mermaid
flowchart LR
    subgraph platforms[Shop platforms]
        S[Shopify]
        W[WooCommerce]
    end

    subgraph connector["Connector (planned)"]
        I[Intake: verify, store, answer]
        K[Worker: claim, read, apply]
        R[Reconciliation: compare, repair, report]
        C[Platform clients: token and rate budget per shop]
        M[Mappers: drop personal fields]
    end

    subgraph pg["Postgres with row level security (tables built, findings planned)"]
        E[(Event queue)]
        D[(Common model)]
        F[(Findings)]
    end

    S -- webhook --> I
    W -- webhook --> I
    I -- event without personal fields --> E
    E --> K
    K -- read by id --> C
    R -- read changes and full list --> C
    C -- read only --> S
    C -- read only --> W
    C --> M
    M -- newer state only --> D
    D -- stored state --> R
    R --> F
```

1. **Intake** checks the signature over the raw body, finds the shop, stores a small event and answers 200.
2. **The worker** claims the event, reads the current state from the platform and applies it in one transaction.
3. **Reconciliation** runs per shop. It reads recent changes often and the full visible list once a day. It repairs
   what differs and records what it found.
4. Both paths use the same clients, the same mappers and the same "newer state only" rule.

## Design documents

| Document | Question it answers |
|---|---|
| [ADR 0001](docs/adr/0001-stack-and-tenancy.md) | Which tools, how tenants are kept apart, how tokens are kept |
| [ADR 0002](docs/adr/0002-webhook-intake-and-reconciliation.md) | How events come in, and why the copy ends up correct |
| [Data model](docs/data-model.md) | Which tables and fields, and what is left out |
| [Failure modes](docs/failure-modes.md) | What can go wrong, the answer, and the test or the issue that brings it |

Platform facts in these documents link to an official page and were checked on **2026-12-28**. They can change.
Facts that are unclear or contradict each other are listed in
[ADR 0002](docs/adr/0002-webhook-intake-and-reconciliation.md#not-confirmed-or-contradictory).

## Main trade-offs

| Choice | Gain | Price |
|---|---|---|
| Read the resource again for each event | One mapper per platform, no personal data in the queue, forged headers do little harm | One more API call per event |
| Queue inside Postgres | One service to run; event and result share one database | Lower ceiling than a broker |
| One shared schema with row level security | One migration for all tenants | A mistake in a policy touches every tenant, so tests must guard it |
| Daily comparison of the full visible list | Finds what the change feed misses | Cost grows with the size of the shop |

## Open points

- **Subscription check ([#8](https://github.com/nghiep-pham-ecosys/commerce-connector/issues/8)).** Shopify's API does
  not list subscriptions made in the app file, so the check needs a second signal
  ([ADR 0002](docs/adr/0002-webhook-intake-and-reconciliation.md#6-check-that-webhooks-still-arrive)).
- **Webhooks in the final run ([#9](https://github.com/nghiep-pham-ecosys/commerce-connector/issues/9)).** A real store
  needs a public HTTPS address to send to. A free temporary tunnel is one option. Not decided.
- **WooCommerce in the final run (#9).** It is not decided whether one of the two stores is a local WooCommerce shop.
- **Out of scope for v0.1.0:** retention of old events, removal of a shop's data after an uninstall, and the Shopify
  privacy topics. v0.1.0 runs only against own development stores with synthetic data. All three must exist before the
  shop of any real merchant is connected.

## Quick start

You need Docker with Compose, Python 3.12 and [mise](https://mise.jdx.dev/). There is no connector to start yet. You
can create the database and run the tests.

```sh
mise install      # just, uv, gitleaks and actionlint at the pinned versions (.mise.toml)
just db-up        # Postgres 18 on 127.0.0.1:55440
just db-migrate   # roles, development database and tables
just ci           # all tests, workflow lint and secret scan, the same as CI
just db-down      # stop Postgres; the data stays in its volume
```

The tests create their own databases and drop them. Without Postgres they fail; they are never skipped.

| Variable | Default | Meaning |
|---|---|---|
| `CONNECTOR_DB_HOST` | `127.0.0.1` | database server |
| `CONNECTOR_DB_PORT` | `55440` | its port, also for Compose |
| `CONNECTOR_DB_NAME` | `commerce_connector` | development database |
| `CONNECTOR_DB_ADMIN_PASSWORD` | `local-dev-only` | superuser `postgres`; only the setup and the tests use it |
| `CONNECTOR_DB_OWNER_PASSWORD` | `local-dev-only` | `connector_owner`, runs the migrations |
| `CONNECTOR_DB_APP_PASSWORD` | `local-dev-only` | `connector_app`, used by the connector |

The default password is a throwaway value for a database that only your machine can reach. The code refuses it for any
other host. The admin password is stored in the volume at the first start, so a later change of the variable has no
effect on it.

## Layout

| Path | What |
|---|---|
| `src/commerce_connector/` | the package: `db.py` (connections, tenant transaction), `setup_database.py` (roles), `migrate.py` (runner) |
| `src/commerce_connector/migrations/` | numbered SQL files, forward only |
| `compose.yaml` | Postgres for development and tests |
| `docs/` | data model, failure modes and decision records |
| `project.yaml` | project card: name, area, status, stack, highlights, links, visibility |
| `CLAUDE.md` | agent notes; the workspace rules in `ecosys` apply |
| `.github/workflows/` | `ci` (jobs `test`, `gitleaks`, `actionlint`, aggregate `ci-result`) and `pr-title` |
| `tests/` | tests (`unittest`), most of them against a real Postgres |
| `.copier-answers.yml` | answers for `copier update` from `tmpl-project`; do not edit by hand |

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md).

## Licence

Code is under the [MIT licence](LICENSE). Text, images and other media are under
[CC BY 4.0](LICENSE-content). Third-party material and its licences are listed in [NOTICE](NOTICE).
