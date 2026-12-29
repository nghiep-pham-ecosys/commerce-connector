# commerce-connector

A multi-tenant connector that keeps orders and stock in step between online shops and one common model.

Status: **active** · Area: `lab` · Part of the [`nghiep-pham-ecosys`](https://github.com/nghiep-pham-ecosys) workspace.

> **Early stage.** Built and tested: the Postgres schema with row level security per tenant, the migration runner, the
> functions that find a shop and claim an event, the webhook intake, the worker that applies events, the token provider,
> the command that connects a shop, the Shopify client with a cost budget per shop, the WooCommerce client with a shared
> pace per shop, the mappers of both platforms, and the reconciliation job that compares each shop with its copy. All
> were tested with synthetic data and fake servers only, not with a real shop.
> The [open issues](https://github.com/nghiep-pham-ecosys/commerce-connector/issues) are the work list.

Planned to work with Shopify and WooCommerce. This project is not affiliated with, endorsed by or sponsored by
Shopify or WooCommerce. The names are used only to say which platforms the connector reads.

## The problem

A shop platform can tell you about a change with a webhook. That message can come twice, late, in the wrong order or
never. A copy of the orders that trusts webhooks alone becomes wrong, and nothing shows it.

The answer: treat a webhook as a hint, read the real state from the platform, and compare both sides on a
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

    subgraph connector["Connector"]
        I[Intake: verify, store, answer]
        K[Worker: claim, read, apply]
        R[Reconciliation: compare, repair, report]
        C[Platform clients: token and rate budget per shop]
        M[Mappers: drop personal fields]
    end

    subgraph pg["Postgres with row level security"]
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
| [ADR 0003](docs/adr/0003-shopify-cost-budget.md) | How all processes share the cost budget of a Shopify shop |
| [ADR 0004](docs/adr/0004-woocommerce-client.md) | How a WooCommerce shop is read, and what proves that something does not exist |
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

- **Webhooks in the final run ([#9](https://github.com/nghiep-pham-ecosys/commerce-connector/issues/9)).** A real store
  needs a public HTTPS address to send to. A free temporary tunnel is one option. Not decided.
- **WooCommerce in the final run (#9).** It is not decided whether one of the two stores is a local WooCommerce shop.
- **Out of scope for v0.1.0:** retention of old events, removal of a shop's data after an uninstall, and the Shopify
  privacy topics. v0.1.0 runs only against own development stores with synthetic data. All three must exist before the
  shop of any real merchant is connected.

## Quick start

You need Docker with Compose, Python 3.12 and [mise](https://mise.jdx.dev/). You can create the database, run the
tests and start the webhook intake.

```sh
mise install      # just, uv, gitleaks and actionlint at the pinned versions (.mise.toml)
just db-up        # Postgres 18 on 127.0.0.1:55440
just db-migrate   # roles, development database and tables
just ci           # all tests, workflow lint and secret scan, the same as CI
just db-down      # stop Postgres; the data stays in its volume
```

Migration `0009` builds two indexes on the table of events. Nobody can write to that table meanwhile, so run it in a
quiet moment if the table is large.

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

### Webhook intake

```sh
export CONNECTOR_ENCRYPTION_KEYS="<fernet-key>"
export CONNECTOR_SHOPIFY_CLIENT_SECRET="<client-secret-of-your-app>"
just intake       # http://127.0.0.1:8080
```

This prints a new Fernet key:
`uv run python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`.
Keep it in a password manager. Without it the stored secrets cannot be read.

| Variable | Default | Meaning |
|---|---|---|
| `CONNECTOR_ENCRYPTION_KEYS` | none, required | Fernet keys, separated by commas, newest first; the first one encrypts, all decrypt |
| `CONNECTOR_SHOPIFY_CLIENT_SECRET` | none | client secret of the Shopify app; without it every Shopify delivery gets a 503 |
| `CONNECTOR_SHOPIFY_CLIENT_SECRET_PREVIOUS` | none | the old client secret, only during a rotation |
| `CONNECTOR_INTAKE_HOST` | `127.0.0.1` | address to listen on |
| `CONNECTOR_INTAKE_PORT` | `8080` | port to listen on |

| Route | For |
|---|---|
| `POST /webhooks/shopify` | all Shopify shops of the app |
| `POST /webhooks/woocommerce/<key>` | one WooCommerce shop; the key is the `shop_key` of its row |

- The intake speaks plain HTTP. A public address needs a proxy or a tunnel with HTTPS in front of it. That proxy must:
  - buffer each request completely before it passes it on, and limit the number of connections. The intake alone
    holds at most 200 connections, and a sender that drips single bytes can keep one open;
  - not log the path, because it holds the key of a WooCommerce shop.
- A setting that cannot work stops the start with a message that names the variable, never its value.
- WooCommerce shows an error when you save a new webhook, because its first ping has no signature
  ([ADR 0002](docs/adr/0002-webhook-intake-and-reconciliation.md#2-intake-verify-find-store-answer)).

### Event worker

```sh
just worker                                              # needs the variables below
just dead-events list --shop <shop-id>                   # what ran out of tries, and why
just dead-events replay --shop <shop-id>                 # give these events all their tries again
just dead-events replay --tenant <tenant-id> --error-class temporary
```

- It needs `CONNECTOR_ENCRYPTION_KEYS`, and for Shopify also `CONNECTOR_SHOPIFY_CLIENT_ID` and
  `CONNECTOR_SHOPIFY_CLIENT_SECRET`. Without the keys, or with only one of the two Shopify settings, it does not start
  and claims nothing. With none of the Shopify settings it says so once and serves WooCommerce shops only. The events of
  Shopify shops then wait and lose no try.
- All workers of one database need the same settings. A worker without the Shopify settings also claims Shopify events and
  puts each of them off by 30 to 60 minutes, even if another worker could read them at once.
- One process works on one event at a time. Several processes can run side by side.
- SIGTERM or Ctrl-C stops it after the current event. A second signal stops it at once; the event comes back when its
  lease of 2 minutes ends.
- Its log names ids, topics and error classes, never data of a shop. What the classes and outcomes mean:
  [data model](docs/data-model.md#what-happened-to-an-event).
- A shop that refuses access gets the status `authorize_again`. Its events wait and lose no try until the status is
  `active` again. Connect the shop again to repair it (next section).

### Reconciliation

```sh
just reconcile                                           # compare every shop when it is due, until it is stopped
just reconcile --once                                    # the same, but stop when no shop is due
just reconcile --shop <shop-id> --kind full              # one shop, now
just reconcile --shop <shop-id> --report                 # the last runs and what they found
```

- It needs the same variables as the worker. Without the Shopify ones it compares WooCommerce shops only.
- Each shop gets a change read every 15 minutes and a full comparison once a day. The first run loads the whole shop.
- One process compares one shop at a time. Several processes can run side by side; a shop never has two runs at once.
- A stopped or killed run is done again. SIGTERM or Ctrl-C ends it at the next request to the shop.
- **Safety stop.** If more than 10 rows and more than 10% of them look gone, none is marked, and the log and the report
  say `safety_stop`. Check that the address of the shop is right and that nobody restored an old copy. If the objects
  were really deleted, run `just reconcile --shop <shop-id> --kind full --accept-gone` once. That lifts the stop for
  **all** resources of the shop in this run: orders, products with their variants, and stock. Variants and stock levels
  count as rows, so one or two products with many variants can trigger the stop. It then comes again in each run until
  you accept it, and a product that lost variants keeps its old title, price and status until then.
- An object that three runs could not read is reported as `unreadable`, and the job goes on without it. Each full
  comparison tries it again.
- It reports webhooks that are missing or not active, and changes that come without any event. It repairs neither.
- What the classes mean: [data model](docs/data-model.md#what-a-comparison-found).

### Connect a shop

```sh
just connect own-store   --new-tenant acme --shop acme.myshopify.com
just connect authorize   --tenant <tenant-id> --shop example-co.myshopify.com --redirect-uri <uri-of-your-app>
just connect woocommerce --tenant <tenant-id> --url https://shop.example.com
```

| Command | For | It needs |
|---|---|---|
| `own-store` | a Shopify store in the organization of your app, with the app installed | the client id and secret of the app |
| `authorize` | any other Shopify shop. It prints an address for the browser. After the approval, paste the address that the browser lands on; nothing has to answer there | the same, and a redirect address that is set in the app |
| `woocommerce` | a WooCommerce shop with HTTPS | a REST API key with read access of a user who may manage the shop (an administrator or shop manager), and the secret of its webhooks |

- The command prints the ids of the tenant and the shop. Run it again with `--tenant <id>` to authorise a shop again or
  to change its keys. That makes the shop active, unless somebody paused it by hand.
- Secrets are never arguments. They come from a variable, or the command asks for them without showing them.
- The Shopify app needs the scopes `read_orders`, `read_products` and `read_inventory`. Without `read_all_orders` the
  connector notes that it sees orders of the last 60 days only.
- For WooCommerce the command prints the path for the webhooks. It holds the key of the shop, so keep it private. The
  consumer key is stored, not tried. The connector sends it only in the `Authorization` header, so the web server must
  pass that header on to WordPress. The shop needs permalinks other than "Plain".

| Variable | Default | Meaning |
|---|---|---|
| `CONNECTOR_SHOPIFY_CLIENT_ID` | none | client id of the Shopify app |
| `CONNECTOR_SHOPIFY_CLIENT_SECRET` | none | its client secret, the same as for the intake |
| `CONNECTOR_WOOCOMMERCE_CONSUMER_KEY` | asked for | starts with `ck_` |
| `CONNECTOR_WOOCOMMERCE_CONSUMER_SECRET` | asked for | starts with `cs_` |
| `CONNECTOR_WOOCOMMERCE_WEBHOOK_SECRET` | asked for | letters and digits; empty keeps the stored one |

### Change the encryption key

1. Make a new key and put it in front: `CONNECTOR_ENCRYPTION_KEYS="<new-key>,<old-key>"`. Restart **every** process.
2. Run `just rotate-keys`. It can be stopped and started again.
3. The job ends with "Keep key 1 (id ...)" and "Can be removed: key 2 (id ...)". Remove a key only when it is named
   there. Before you do, check that key 1 is the new one: with the list in the wrong order, nothing changes and the
   **new** key is named for removal. With one key in the list, nothing can be removed. While some rows still need an
   old key, the job says so and names no key. `just rotate-keys --count` only counts.

When you change the client secret of the Shopify app, set the new one and keep the old one as
`CONNECTOR_SHOPIFY_CLIENT_SECRET_PREVIOUS`. A token
[belongs to the client secret that made it](https://shopify.dev/docs/apps/build/authentication-authorization/manage-credentials#rotate-your-client-secret).
So revoke the old secret only after every shop got a new token. There is no command that checks this yet.

## Layout

| Path | What |
|---|---|
| `src/commerce_connector/` | the package: `db.py` (connections, tenant transaction), `setup_database.py` (roles), `migrate.py` (runner), `intake.py` (webhook routes), `worker.py` (claim, read, apply), `reader.py` (the common model, and what a reader must keep), `readers.py` (client plus mapper for each platform), `mapping.py`, `shopify_mapper.py`, `woocommerce_mapper.py` (from platform data to the common model), `statuses.py` (all status values), `model.py` (newer state only), `dead_events.py` (list and replay), `reconcile.py` (the comparison job), `comparison.py` (the classes of differences), `lists.py` (the lists of a whole shop), `connect.py` (connect a shop), `tokens.py` (one valid credential per shop), `shopify_oauth.py` (Shopify's token requests and callback check), `platform_http.py` (HTTPS with one deadline), `shopify_client.py` (reads by id and lists), `shopify_queries.py` (its queries), `budget.py` (the cost budget of a Shopify shop), `woocommerce_client.py` (reads by id and lists), `request_pace.py` (the pace of requests to a WooCommerce shop), `rotate_keys.py` (key rotation), `credentials.py` (stored secrets and their lock), `secret_box.py` (encryption, masked secrets) |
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
