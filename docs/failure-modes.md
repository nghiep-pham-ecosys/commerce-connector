# Failure modes

What can go wrong and how the design answers. The reasons are in
[ADR 0001](adr/0001-stack-and-tenancy.md) and [ADR 0002](adr/0002-webhook-intake-and-reconciliation.md),
with links to the official pages (checked on 2026-12-28).

**Status.** "Tested" links to the test that proves the handling. "Planned" means that the handling is not complete and
not proven. Each issue updates its own rows, and [#9] checks that none is left.

The claim function already covers the database part of F19, F20, F37 and F38
([tests](../tests/test_router_functions.py)). These rows stay "planned" until the worker exists.

The intake already covers its part of F04, F05 and F26: [secrets are masked](../tests/test_secret_box.py), a webhook
secret that was copied to another shop is refused, and personal data in a body reaches no table and no log
([tests](../tests/test_intake.py)). These rows stay "planned" until the tokens and the mappers exist.

## Tenants and secrets

| Id | Failure | What goes wrong | Planned handling | Test comes with | Status |
|---|---|---|---|---|---|
| F01 | A query has no tenant filter | Another tenant's orders are shown | Forced row level security; no tenant set means no rows | [#2] | [tested](../tests/test_tenancy.py) (`TenantIsolationTest`) |
| F02 | A new table has no policy | The table is open to every tenant | A test lists all tables and fails if a policy is missing | [#2] | [tested](../tests/test_tenancy.py) (`PolicyCheckTest`) |
| F03 | A pooled connection keeps the last tenant | The next request reads as the wrong tenant | The tenant is set per transaction and ends with it | [#2] | [tested](../tests/test_tenancy.py) (`TenantTransactionTest`) |
| F04 | A token appears in a log or an error | Anyone who reads the log can read the shop | Secret values have a masked text form; bodies are not logged | [#5] | planned |
| F05 | A stored token is copied to another row | One shop's token is used for another shop | Tenant and shop are inside the encrypted text and are checked | [#5] | planned |
| F06 | Two processes refresh a token at once | Each result retires the other; the shop is locked out | One lock per shop, also for the first token; the second caller finds the new token | [#5] | planned |
| F07 | The answer to a refresh is lost | The new pair is unknown | Retry with the stored refresh token, which is still valid | [#5] | planned |
| F08 | The merchant removes the access | Endless retries | The shop is paused and reported as "authorize again" | [#5] | planned |
| F34 | Key rotation or a data migration runs without a tenant | It changes no row and reports success; after the old key is removed, no token can be read | The job goes shop by shop with the tenant set; the old key is removed only after a count | [#5] | planned |
| F35 | Key rotation and a refresh touch one shop at once | The old token pair replaces the new one | The rotation job takes the same lock as the token provider | [#5] | planned |

## Webhook intake

| Id | Failure | What goes wrong | Planned handling | Test comes with | Status |
|---|---|---|---|---|---|
| F09 | The body was changed or the secret is wrong | False events enter | Signature over the raw bytes, constant-time compare, 401 | [#3] | [tested](../tests/test_intake.py) (`SignatureTest`) |
| F10 | The secret is being rotated | Good events are refused | The old and the new secret are both accepted | [#3] | [tested](../tests/test_intake.py) (`SignatureTest`) |
| F11 | A valid body comes with a forged shop or topic header | An event is stored for the wrong shop | The event only causes a read with that shop's own token; a delete needs a read as proof, and an order outside the visible window is never marked as gone | [#4] | planned |
| F12 | The same delivery comes twice | Double work | Unique delivery key; the second one gets 200 and stores nothing | [#3] | [tested](../tests/test_intake.py) (`DuplicateTest`) |
| F13 | Two WooCommerce orders share one delivery id | The second event is dropped as a duplicate | The key also holds the resource id and the modified time | [#3] | [tested](../tests/test_intake.py) (`DuplicateTest`) |
| F14 | The sender's time limit passes | The delivery counts as failed | The intake stores and answers; all other work comes later | [#3] | [tested](../tests/test_intake.py) (`NoProcessingTest`) |
| F15 | The database is down during a delivery | The event is lost | 503, never a false 200; Shopify sends again, reconciliation covers WooCommerce | [#3] | [tested](../tests/test_intake.py) (`DatabaseFailureTest`) |
| F36 | A WooCommerce delete event has no modified time | The insert fails, or duplicates are not caught | The fixed text `none` stands in the key | [#3] | [tested](../tests/test_intake.py) (`DuplicateTest`) |
| F47 | The database connection goes silent, also during the commit | Request threads wait for ever and the intake stops | One deadline in the client over all database work, then 503; an event that was stored anyway is found as a duplicate | [#3] | [tested](../tests/test_intake.py) (`SilentDatabaseTest`) |
| F48 | Many senders open a connection and stop sending | No place is left for real deliveries | A connection limit and a short timeout; a proxy in front must do the rest | [#3] | [tested](../tests/test_intake.py) (`SlowSenderTest`), without a proxy |

## Worker

| Id | Failure | What goes wrong | Planned handling | Test comes with | Status |
|---|---|---|---|---|---|
| F16 | Events come in the wrong order | An old state replaces a new one | The worker reads the current state; an older one is not applied | [#4] | planned |
| F17 | The process stops between two steps | Half of a change is stored | One transaction for the change and the event; the lease ends and the event is claimed again | [#4] | planned |
| F18 | A slow worker loses its lease | Two workers apply one event | Every status change needs the current claim token | [#4] | planned |
| F19 | One event always fails | It blocks the queue or is retried for ever | Limited tries, then the dead-letter list; replay by hand | [#4] | planned |
| F20 | One shop sends very many events | Other shops wait | The shop served longest ago comes first; budgets are per shop | [#6] | planned |
| F37 | An event kills the worker process | It is claimed again for ever | `attempts` goes up at claim time; the claim step moves it to the dead-letter list | [#4] | planned |
| F38 | A shop is paused while events wait | They use up their tries and go to the dead-letter list | The claim skips shops that are not active | [#4] | planned |
| F39 | An order line, variant or stock location is removed | The old child row stays live | Parent and children are written as one set | [#4] | planned |
| F40 | A deleted order is restored | It stays marked as gone | A successful read of a live resource clears `gone_at` | [#4] | planned |
| F41 | The platform answers with an older state than the event had | The event is closed and the change is missed | The read counts as stale and is retried | [#4] | planned |

## Platform clients and mapping

| Id | Failure | What goes wrong | Planned handling | Test comes with | Status |
|---|---|---|---|---|---|
| F21 | Shopify throttles inside an HTTP 200 | An empty answer looks like a success | `errors` is checked first; retry after the time the budget needs | [#6] | planned |
| F22 | The platform retires the pinned version | Fields change silently | The version header of each answer is compared; a difference raises an alert | [#6] | planned |
| F23 | Access to orders is missing | Empty data looks like "all orders are gone" | An access error is a connection fault and never marks a row as gone | [#6] | planned |
| F24 | A status is new or unknown | A wrong guess enters the reports | Stored as `unknown` with the source value, and reported | [#7] | planned |
| F25 | Money passes through a float | Totals differ by a cent | `Decimal` and `numeric` only | [#7] | planned |
| F26 | A payload holds personal fields | Personal data is stored | Field lists at intake and in the mappers; everything else is dropped | [#7] | planned |
| F42 | A WooCommerce product event carries a variation id | A variation is stored as a product | The parent product is read and applied | [#7] | planned |

## Reconciliation

| Id | Failure | What goes wrong | Planned handling | Test comes with | Status |
|---|---|---|---|---|---|
| F27 | A webhook never arrives | A change is missing and nobody knows | The change read finds and repairs it | [#8] | planned |
| F28 | A change happens while pages are read | A row is skipped | Newest first, overlap, and the daily full comparison | [#8] | planned |
| F29 | A run stops half way | The next run starts too late | The cursor is saved only after a complete run | [#8] | planned |
| F30 | An order is older than the visible window | It is reported as lost | Class "not visible", counted separately | [#8] | planned |
| F31 | Stock changes without an event or a new modified time | Stock is wrong | Stock is compared in full | [#8] | planned |
| F32 | The platform removes or disables a webhook | Only the slow path is left and nobody notices | The webhook list where the API shows it, and the "webhooks silent" signal | [#8] | planned |
| F43 | Two runs for one shop start at once | Double work and wrong counts | One advisory lock per shop; the second run does not start | [#8] | planned |
| F44 | The source times go back, for example after a restore | Every repair is refused and the difference stays | Class "time went back": the row is replaced and reported | [#8] | planned |
| F45 | The shop address is wrong or leads to a restored site | Every row looks gone | Safety stop: too many missing rows are reported, not marked | [#8] | planned |
| F46 | The first load stops half way | It starts again from zero | Progress is saved after each slice of time | [#8] | planned |
| F33 | The fake server behaves unlike a real shop | Tests pass and the real run fails | A final run against real development stores; differences are written down | [#9] | planned |

## Not covered

- **A person with full access to the machine** can read the key and the database.
- **A wrong value at the source** is copied as it is. The connector compares; it does not judge the shop's data.
- **`Expect: 100-continue` with an empty body** gets no final answer from the web server. The connection is closed
  after the 15 s without traffic. A webhook always has a body, so no delivery is lost.
- **A very long chunk line** in a request without `Content-Length` costs the web server CPU time before the body limit
  applies. The proxy in front should send requests on with a `Content-Length`.
- **Loss of the database.** The model can be read again from the shops, but only as far back as the platform allows.
  Older orders would be lost, so a real deployment needs backups.
- **Retention of old events, removal of a shop's data after an uninstall and the Shopify privacy topics** are out of
  scope for v0.1.0. They must exist before a real merchant's shop is connected
  ([README](../README.md#open-points)).

[#2]: https://github.com/nghiep-pham-ecosys/commerce-connector/issues/2
[#3]: https://github.com/nghiep-pham-ecosys/commerce-connector/issues/3
[#4]: https://github.com/nghiep-pham-ecosys/commerce-connector/issues/4
[#5]: https://github.com/nghiep-pham-ecosys/commerce-connector/issues/5
[#6]: https://github.com/nghiep-pham-ecosys/commerce-connector/issues/6
[#7]: https://github.com/nghiep-pham-ecosys/commerce-connector/issues/7
[#8]: https://github.com/nghiep-pham-ecosys/commerce-connector/issues/8
[#9]: https://github.com/nghiep-pham-ecosys/commerce-connector/issues/9
