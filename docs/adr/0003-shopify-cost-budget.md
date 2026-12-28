# ADR 0003: The cost budget of a Shopify shop

- **Status:** Accepted. Built and tested with a fake server
  ([#6](https://github.com/nghiep-pham-ecosys/commerce-connector/issues/6)), not with a real shop.
- **Date:** 2026-12-28
- **Issue:** [#6](https://github.com/nghiep-pham-ecosys/commerce-connector/issues/6)
- **Links checked:** 2026-12-28

## Context

- Shopify gives each pair of app and shop a [bucket of points](https://shopify.dev/docs/apps/build/apis/graphql-admin/rate-limits).
  Its size and its restore rate depend on the plan, and Shopify can lower them for a while.
- A request needs its **requested** cost before it runs. Afterwards the unused part comes back.
- The requested cost is known only from an answer. One query may cost at most 1,000 points on every plan.
- Several processes read one shop. Any of them can die at any moment.

## Decision

The count lives in Postgres, in three tables with the tenant policy: `rate_budget` (one row per shop),
`rate_reservation` (one row per request on its way) and `query_cost` (what each query costs in this shop).

### Reserve, send, settle

1. **Reserve.** A short transaction locks the budget row of this shop and adds what was restored. It then compares: points
   minus all open reservations minus a spare against the cost of the query. If the query fits, it writes a reservation
   and commits. If not, it returns the seconds to wait. It never waits itself.
2. **Send.** No connection, transaction or lock is open.
3. **Settle.** A second short transaction removes the reservation and takes over the size, the rate and the level that
   the answer reports.

The count must never be higher than the real bucket. These rules keep it so:

| Problem | Rule |
|---|---|
| A request on its way may or may not be in a reported level | it counts in full until its own answer is here |
| Answers come back in another order than the requests ran | each reservation notes the total of points used so far. What was used since then is subtracted from the reported level |
| Points were restored since the level was measured | they are not added |
| The cost of a query is unknown | it counts as 1,000 points, the highest that is allowed. The first answer corrects it |
| The shop is new to us | the start is 1,100 points of the smallest plan: one query of any cost and the spare |
| The clock of the database jumps forward | 100 spare points (at most a tenth of the bucket) cover a small jump. For a larger one the throttle of Shopify is the safety net |

Every answer replaces the estimate, so a mistake does not grow.

**A process that dies** leaves its reservation. It ends 15 s after the deadline of the request.
Its whole cost then counts as used, until the next answer shows the real level. The same happens after a
request without an answer, because Shopify may still be working on it. An answer that comes after the end changes nothing.

### Waiting

- **The first request of a read never waits.** The client raises `ThrottledError` with the seconds. The worker gives the
  try back and takes an event of another shop.
- **After the first answer** a read may wait up to 5 s in all, because a new start would cost all its points again. During
  that time this worker process does nothing else. More processes keep the other shops moving.
- **A throttle from Shopify** is settled like any answer: it used nothing and shows the real level. The client waits at
  least 1 s after it, as [Shopify recommends](https://shopify.dev/docs/api/usage/limits#avoiding-rate-limit-errors), or
  the time that the budget needs, if that is longer.
- **A list** (for the comparison) never waits itself. After `ThrottledError` the caller waits, and `next()` asks for
  the same page.

### A query above the limit

It is a fault in our code. The client raises `PermanentError` at once and logs the name of the query. A test adds up the
highest possible cost of every query, one point per object, and fails above 1,000.

## Rejected options

| Option | Why not |
|---|---|
| Redis or another store with counters | a second service for a few small rows |
| A count in each process, with a fixed share | nobody knows how many processes run, and an idle one wastes its share |
| One lock per shop during the request | simple and exact, but only one request per shop at a time, and a frozen process stops the shop |
| One number without reservation rows | the cost of a dead process never comes back while the shop is busy, and answers in another order make the count too high |
| Only react to a throttle | the platform sees more than the budget. Shops that exceed it again and again [can be locked](https://shopify.dev/docs/api/usage/response-codes#423-locked) |
| The plan sizes in the code | they change, and a shop can change its plan |
| Our own formula for the cost | Shopify may set the cost of a field by hand |

## Consequences

- Each request costs two short transactions.
- The count is careful: with many requests at once, some points stay unused for a moment.
- There is no queue inside one shop, so cheap queries can keep taking the points that an expensive one waits for. On a
  shop that is always busy, its event can end in the dead-letter list. The worker gives the try back for 50 waits; after
  that each wait uses up one of the 20 tries, so the 70th wait in a row ends the event as `throttled`
  ([ADR 0002](0002-webhook-intake-and-reconciliation.md#3-worker-claim-read-apply)). It can be replayed.
- The first read of a new query needs 1,100 points, once per shop. Until its answer is here, the other processes are
  told to wait for up to 11 s, although the answer often comes much sooner.
- Another installation of the connector with the same app is not in this count. The next answer shows what it used.

## Revisit when

- a real shop reports numbers that do not fit these rules
  ([#9](https://github.com/nghiep-pham-ecosys/commerce-connector/issues/9));
- the comparison of a large shop starves the worker of the same shop.
