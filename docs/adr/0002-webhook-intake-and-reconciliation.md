# ADR 0002: Webhook intake and reconciliation

- **Status:** Accepted. Built: the intake of sections 1 and 2 ([#3](https://github.com/nghiep-pham-ecosys/commerce-connector/issues/3)),
  and the worker of section 3 ([#2](https://github.com/nghiep-pham-ecosys/commerce-connector/issues/2),
  [#4](https://github.com/nghiep-pham-ecosys/commerce-connector/issues/4)), which has only a fake reader until
  [#6](https://github.com/nghiep-pham-ecosys/commerce-connector/issues/6). Everything else is planned.
- **Date:** 2026-12-28
- **Issue:** [#1](https://github.com/nghiep-pham-ecosys/commerce-connector/issues/1)
- **Links checked:** 2026-12-28, for every platform page linked here. WooCommerce source links point to release 11.4.1

## Context

What the platforms promise decides this design.

| Fact | Shopify | WooCommerce |
|---|---|---|
| Is delivery guaranteed? | [No](https://shopify.dev/docs/apps/build/webhooks). Shopify advises reconciliation jobs | No such promise found |
| Is a failed delivery sent again? | [8 times over 4 hours](https://shopify.dev/docs/apps/build/webhooks/troubleshoot) | No code found that does so in the [source](https://github.com/woocommerce/woocommerce/blob/11.4.1/plugins/woocommerce/includes/class-wc-webhook.php) |
| Is the order of events kept? | [No](https://shopify.dev/docs/apps/build/webhooks) | No statement found, so not assumed |
| Time to answer | [5 s for the whole request](https://shopify.dev/docs/apps/build/webhooks/verify-deliveries) | 60 s by default ([source](https://github.com/woocommerce/woocommerce/blob/11.4.1/plugins/woocommerce/includes/class-wc-webhook.php)) |
| What happens after repeated failures? | Subscriptions made through the API are [deleted; those in the app file are not](https://shopify.dev/docs/apps/build/webhooks/subscribe) | The webhook is [disabled](https://woocommerce.com/document/webhooks/) |
| What is signed? | [The raw body](https://shopify.dev/docs/apps/build/webhooks/verify-deliveries) | [The body](https://developer.woocommerce.com/docs/apis/rest-api/v3/webhooks/) |

Three results follow:

1. A connector that relies on webhooks alone loses changes and does not know it.
2. Only the body is signed. The shop, topic and delivery id come in headers, so they are claims, not proof.
3. Work inside the request risks the time limit.

## Decision

### 1. A webhook is a hint, not data

The intake keeps only what is needed to find the resource: platform topic, resource id, source time if present, and
location id for stock. The rest of the body is dropped before anything is stored. The worker then reads the current
state from the platform.

This gives:

- **One mapper per platform.** Shopify webhook bodies
  [have the shape of the older REST API](https://shopify.dev/docs/apps/build/webhooks/delivery-structure), even for an
  app that uses GraphQL only. Using them as data would need a second Shopify mapper.
- **No personal data in the queue.** An order body can hold names and addresses. They never reach a table.
- **Less harm from a forged header.** A wrong shop name leads to a read with that shop's own token. It returns that
  shop's own data or nothing.
- **Order matters less.** A late event reads the state of now, not the state of then.

The price is one API call per event. The cost budget of the shop limits it (section 5).

### 2. Intake: verify, find, store, answer

| Step | Shopify | WooCommerce |
|---|---|---|
| Address | one route for the app | one route per shop, with a long random key in the path |
| Secret | the app's client secret | a secret per shop, stored encrypted |
| Order of checks | signature, then shop from the header | shop from the path, then signature |
| Signature | base64 of HMAC-SHA256, `X-Shopify-Hmac-Sha256` | base64 of HMAC-SHA256, `X-WC-Webhook-Signature` |

- The signature is computed over the raw bytes and compared in constant time, before the body is parsed.
- Two secrets are accepted during a rotation. Shopify may sign with the old one
  [for up to 1 hour](https://shopify.dev/docs/apps/build/webhooks/verify-deliveries).
- A missing or wrong signature gives 401. An unknown WooCommerce key gives the same 401, so nobody can test keys.
  A valid Shopify signature for an unknown shop gives 404. None of these stores anything.
- The event is committed first, then the answer is 200. If the database is down, the answer is 503. Shopify sends the
  event again; for WooCommerce, reconciliation finds the change.
- Bodies are never logged. The size of a body is limited to 5 MiB, our own number. A larger one gets a 413.
- **After the signature.** A missing or malformed header, or a signed body that is not a JSON object with a usable id
  and time, gives 400 and stores nothing. The 401 stays reserved for signatures.
- **Shop that is not active.** Its events are stored and answered with 200, because they wait for the worker
  (section 3).
- **Topic that is not supported.** It gets a 200 and stores nothing, because an error would make the platform repeat it,
  or disable the webhook, without any gain. A warning names the topic if it has the form of one. This also holds for the Shopify privacy topics: they must be built before
  a real merchant's shop is connected, or a 200 would confirm a request that nobody handles.
- **Stored secret that cannot be decrypted.** It counts as no match, so the answer is 401 and an error is logged. A
  different answer would show that the key exists.
- **Time to answer.** An unknown WooCommerce key takes the same steps as a known one: the same queries, one decryption
  and one HMAC with a random secret. Small differences stay, for example when a rotation has two secrets to check.
  This is accepted, because the key is long and random and the signature is still needed.
- **Slow or silent database.** All database work of a request, from connecting to the commit, has one deadline of 3 s
  in the client. When it passes, the connection is closed and the answer is 503. The connection class overrides
  psycopg's `wait()`, which every statement goes through, also `COMMIT`; so no extra thread is needed, and a server
  that is frozen or unreachable cannot hold a request. Connecting stops after 2 s, and Postgres stops a statement
  after 2 s, but that second limit does not cover a commit. If the deadline passes during the commit, the event may be
  stored although the answer was 503. The next delivery then gets "already stored".
  Two limits remain for a database host given by name: the name lookup has no deadline, and the 2 s count for each
  address of that name. An IP address avoids both.
- **Refused after a valid signature.** The platform itself sent such a delivery, so a warning with the shop id and a
  fixed reason text is logged, never a value from the request. One known case: WooCommerce does not check for an error
  when it reads the resource ([source](https://github.com/woocommerce/woocommerce/blob/11.4.1/plugins/woocommerce/includes/class-wc-webhook.php),
  `get_wp_api_payload`), so it can sign and send an error text without an id. That gets a 400, and repeated failures
  disable the webhook.
- **Slow senders.** The intake holds at most 200 connections and closes one that sends nothing for 15 s. A sender that
  drips single bytes is not stopped by this, so the HTTPS proxy in front must buffer requests and limit connections.
- WooCommerce sends a ping without a signature when a webhook is created
  ([source](https://github.com/woocommerce/woocommerce/blob/11.4.1/plugins/woocommerce/includes/class-wc-webhook.php),
  `deliver_ping`). It gets a 401 like any unsigned request. WooCommerce then
  [shows an error on the edit screen](https://woocommerce.com/document/webhooks/) but does not count it as a failed
  delivery. The setup guide must say so.

**Duplicates.** One unique key: tenant, shop and delivery key. A shop has exactly one platform, so the shop also names
the source. A repeated delivery gets a 200 and changes nothing.

- Shopify: the delivery key is `X-Shopify-Webhook-Id`, which is
  [the same for every retry](https://shopify.dev/docs/apps/build/webhooks/verify-deliveries). `X-Shopify-Event-Id` is
  not used, because several deliveries can share it.
- WooCommerce: the delivery id alone is **not safe**. The
  [source](https://github.com/woocommerce/woocommerce/blob/11.4.1/plugins/woocommerce/includes/class-wc-webhook.php)
  (`get_new_delivery_id`) builds it from the webhook id and the current second. Two orders changed in the same second
  can share one id. The delivery key is therefore the delivery id, the resource id and the modified time from the body.
  A delete event carries only the id (same source, `build_payload`), so the fixed text `none` takes the place of the
  time. The key is never null.

### 3. Worker: claim, read, apply

1. **Claim.** A short transaction takes one due event with `FOR UPDATE SKIP LOCKED`, writes a lease and a random claim
   token, and commits. The shop with the oldest `last_claimed_at` comes first, so a busy shop cannot block the others.
   The claim skips shops that are not active, so the events of a paused shop wait and lose no try. It never waits for
   another worker: if the shop row is locked, `last_claimed_at` is left alone. A transaction that updates a shop row
   must therefore stay short and never span an HTTP call: while the row is locked, the turns between shops do not work.
2. **Read.** The worker asks the platform for the resource. No database connection is open during this call.
3. **Apply.** One transaction closes the event and writes the common model.

The claim and the apply each use a new connection with the client-side deadline of section 2, here 10 s. A database that
is away or silent therefore cannot hang the worker. The loop logs the class of the error, waits and asks again.
An empty claim never ends the loop, because it does not prove an empty queue.

**Lease and token.** Every status change by a worker (done, retry, wait, dead) requires the current claim token. If
another worker took the event, the whole transaction is rolled back, with its changes to the model. If the process
stops at any point, the lease ends and the event is claimed again.

- The lease (120 s) must be longer than the deadline of the claim, the total read timeout and the deadline of the apply
  together (10 + 30 + 10 s). The settings refuse any other combination.
- The worker cannot interrupt a read. The reader gets the total timeout and must keep it. A reader that takes longer
  loses the lease, not the data.
- If a worker freezes inside a transaction, Postgres ends that transaction after 10 s and frees its locks
  (`idle_in_transaction_session_timeout`).

**Newer state only.** A row is replaced only if the new state is not older. The order is: source modified time, then
`fetched_at`, the time when our read started, taken from the database clock. The second value decides when two edits
share one second or a change does not move the source time. Two reads that overlap can then keep the older stock value
until the next comparison. This is accepted.

- The check and the write are one conditional upsert, or one step under a lock on the parent row. A separate read and
  write would lose updates. If two workers insert the same new order, the second one waits inside the upsert and then
  compares with the row of the first.
- Two equal pairs keep the stored row.
- A row that is gone comes back only through a read that started after the one that found it gone, whatever the source
  times say.
- Marking a row as gone follows the same order and sets `fetched_at`. An empty read has no source time, so only
  `fetched_at` counts. Otherwise a slow older read brings a deleted order back.
- If the read returns an older source time than the event had, the read was stale. The event is retried, not closed.
  Whole seconds are compared. For stock, the level at the location of the event is compared; if it is no longer listed,
  there is nothing to compare. A stale state is still a real one, so it is stored if it is newer than the copy. If it
  stays stale until the last try, the event goes to the dead-letter list as `stale_read`. The copy then holds the best
  state that the platform gave, and somebody can see that a newer one was promised.
- Only reconciliation may go against this order, in one case (section 4).

**Parent and children.** They are written as one set, and only if the parent's new state wins. Order lines are
replaced as a set. Variants, and stock levels of an item, that are missing from a complete read get `gone_at`. A
partial or paged list of children never counts as complete: what it lists is stored, nothing is removed, and the event
is closed as `applied_partly`. If a product is gone, its variants are gone too. Its stock levels are not touched; their
own events and the full comparison do that.

**Stock has no parent row.** The writers of one item take turns on a transaction-level advisory lock on shop and item.
Each level then follows the usual order with its own source time. Reconciliation must take the same lock.

**When no row can remember a read.** An empty read of a resource that is not stored leaves nothing behind. A slower read
that started earlier could then insert the row and bring a deleted order to life. So the worker does not guess:

- A delete event with an empty read and no stored row is retried as `overlapping_read` while another event of the same
  resource is claimed. A worker that claims later also reads later, so it cannot bring old news.
- The same holds for a complete stock read without any level, if no level is stored.
- A stock read that is older than a stored level of the item, and lists a location that is not stored, is retried too.
  The newer read may have found that location gone.

This check sees events only. Reconciliation ([#8](https://github.com/nghiep-pham-ecosys/commerce-connector/issues/8))
reads without an event and must cover its own overlap.

**Deletes.** A resource is marked as gone in two cases:

- A delete event came, and the read by id returns nothing without an error.
- WooCommerce returns the status `trash`. Its delete event means "moved to trash"
  ([source](https://github.com/woocommerce/woocommerce/blob/11.4.1/plugins/woocommerce/includes/class-wc-webhook.php), `order.deleted`), and the
  [read by id](https://github.com/woocommerce/woocommerce/blob/11.4.1/plugins/woocommerce/includes/rest-api/Controllers/Version3/class-wc-rest-crud-controller.php) still finds a trashed order.

Any other empty answer is recorded as "not visible": the row stays as it is, and the event is closed with the outcome
`not_visible`. So is an empty answer for an order outside the visible window,
even after a delete event: the topic header is not signed, and such an order always reads as empty. The age comes from
the stored `source_created_at`, and the last day of the window counts as outside, as in section 4. If the order is not
stored, its age is unknown and there is nothing to mark, so the event is also closed as "not visible". The rule uses
the setting `order_window_days` of the shop. A Shopify shop without that setting has no protection for old orders, so
the step that connects a shop must set it.

A disconnect event for stock names one location. If the item itself reads as empty, only that level is marked.

A later successful read of a live resource clears `gone_at`. The WooCommerce topics for "restored" are subscribed for that
reason.

**Retries.** `attempts` goes up at claim time, so an event that kills the process also runs out of tries. After the last
of 8 tries the event moves to the dead-letter list, which is a status in the same table, with an error class
and no payload. If the last try ended in a crash, the claim step moves it there. The reader knows four kinds of errors:

| What happened | Answer |
|---|---|
| temporary: timeout, network, 5xx | try again after a random time between zero and a limit that doubles from 10 s up to 15 min |
| throttled, with a wait | waits as long as asked, plus up to a quarter as jitter. A wait above 1 h is cut to 1 h. The try is given back 50 times and counted in `waits`. After that each throttle uses up a try, so the event cannot go round for ever |
| access refused | the shop becomes `authorize_again`, so all its events wait. The try is given back. A shop paused by hand stays `paused` |
| permanent | dead at once, because another try changes nothing |
| any other exception, in the reader or in the apply | like temporary, with the class name of the exception, never its text |
| the shop is not active when the read ends | nothing is written, the try is given back. Somebody may have paused it because its address is wrong |

These numbers are starting values. A dead event can be replayed for one tenant or one shop
(`python -m commerce_connector.dead_events`): it gets all its tries again. A replay is safe, because the worker reads
the state of now.

One claim moves at most 100 such events per shop and then asks the next shop, so an empty answer can mean that more are
left, and the next call goes on from there.

### 4. Reconciliation is the source of correctness

Two comparisons run per shop. Only one run per shop is active at a time: the run holds a
[session-level advisory lock](https://www.postgresql.org/docs/18/explicit-locking.html) on the shop id, separate from
the token lock. A crash releases it. An unfinished row in the run table does not block the next run.

| | Change read | Full comparison |
|---|---|---|
| Reads | everything modified since the last run, minus an overlap | id, source time, total and stock of everything visible |
| Finds | lost or late webhooks | rows that the change read missed, deletes, stock drift |
| Starting value | every 15 minutes, 10 minutes overlap | once a day |

The numbers are starting values, not measured results. They are settings.

- **Filters.** Shopify orders are filtered by
  [`updated_at`](https://shopify.dev/docs/api/admin-graphql/latest/queries/orders), WooCommerce by
  [`modified_after`](https://github.com/woocommerce/woocommerce/blob/11.4.1/plugins/woocommerce/includes/rest-api/Controllers/Version3/class-wc-rest-crud-controller.php) with
  `dates_are_gmt`, always in UTC.
- **The cursor uses the platform's clock.** It is the newest source time on the first page, never our own time.
  It is saved only when the run is complete. An empty first page keeps the old cursor.
- **The first load has no cursor.** It reads slices of time, newest first, and saves its progress after each complete
  slice. After a crash it goes on from there. The newest slice sets the cursor.
- **Newest first.** If an item changes while pages are read, the others move back. A row is then read twice, not
  skipped. A delete can still cause a skip; the full comparison catches it.
- **Long lists are split by time.** Shopify stops paging
  [at 25,000 objects](https://shopify.dev/docs/api/usage/limits).
- **Stock is always compared in full.** WooCommerce has
  [no stock topic in its list](https://developer.woocommerce.com/docs/apis/rest-api/v3/webhooks/) and writes stock with
  a [direct database update](https://github.com/woocommerce/woocommerce/blob/11.4.1/plugins/woocommerce/includes/data-stores/class-wc-product-data-store-cpt.php)
  (`update_product_stock`). It is not confirmed that the product's modified time moves each time.

Each difference gets one class:

| Class | Meaning | Action |
|---|---|---|
| missing here | the shop has it, the copy does not | add it |
| stale here | the shop's state is newer | replace it |
| different at the same time | same source time, other total or stock | replace it and report it; this points to a bug or a silent change |
| gone at source | inside the visible window, absent from the full list, and a read by id confirms it (empty or `trash`) | mark as gone |
| not visible | outside the window that the platform lets us read | keep it and count it separately |
| newer here | our source time is newer, and our `fetched_at` is later than the start of the page read | no action |
| time went back | our source time is newer, but we read it before the page read started, and a read by id confirms it; for example, the shop was restored from a backup | replace the row against the usual order, and report it |

A repair uses the same mapper and the same "newer state only" rule as the worker. A second run directly after the first
therefore changes nothing, unless the shop changed. The report holds counts and ids, no personal data.

**The visible window.** By default Shopify shows only
[orders created in the last 60 days](https://shopify.dev/docs/api/usage/access-scopes). Older ones need an extra scope.
An older order that is absent is "not visible". It is not an error. The window is a setting per shop, because the
extra scope changes it. Orders in the last day of the window also count as "not visible" when they are absent, because
they can leave it during a run.

**Safety stop.** A wrong or restored shop address can make every row look gone. If one full comparison would mark more
than 10 rows and more than 10% of a resource as gone, it marks none, reports it and waits for a person. Both numbers
are starting values.

### 5. Platform clients

- **Shopify: GraphQL only, version `2026-10`, set in one place.** REST has been
  [legacy since October 2024](https://shopify.dev/docs/api/admin-rest). A version is supported for at least 12 months;
  `2026-10` is accessible [until 2027-10-16](https://shopify.dev/docs/api/usage/versioning). After that, Shopify
  silently answers with another version. The client compares the `X-Shopify-API-Version` header of every answer and
  raises an alert if it differs.
- **Shopify cost budget.** The limit is a [bucket of points per app and store](https://shopify.dev/docs/apps/build/apis/graphql-admin/rate-limits).
  One row per shop in Postgres holds the estimate, so all processes share it. The client reserves the expected cost
  before a call and corrects it from `extensions.cost` after it. Plan sizes are read from the answer, not written into
  the code.
- **A throttle is not a 429.** GraphQL answers
  [HTTP 200 with the code `THROTTLED`](https://shopify.dev/docs/api/usage/response-codes). The client checks `errors`
  in every answer before it uses the data.
- **WooCommerce.** No API rate limit is documented on the [REST API page](https://developer.woocommerce.com/docs/apis/rest-api/), and a host may set one. The client uses its own
  low limit per shop and obeys 429 and `Retry-After`.
- **Ask for less.** Shopify queries name no personal field. WooCommerce calls use
  [`_fields`](https://developer.wordpress.org/rest-api/using-the-rest-api/global-parameters/) to limit the answer, and
  the mapper drops every field that is not on its list.
- **An error is never "no data".** An answer with an access error is a failure of the shop connection. It never marks
  a row as gone.

### 6. Check that webhooks still arrive

| Platform | Check |
|---|---|
| WooCommerce | read the list of webhooks and compare status, topic and address |
| Shopify, app file | the API [does not list these](https://shopify.dev/docs/api/admin-graphql/latest/queries/webhookSubscriptions), so use the signal below |
| Both | if reconciliation finds changes and no event came for them over several runs, report "webhooks silent" |

Shopify subscriptions are planned in the app file (`shopify.app.toml`), because they
[are not deleted after failures](https://shopify.dev/docs/apps/build/webhooks/subscribe). The check only reports.
A person repairs the subscription, because the connector has no write access.

## Rejected options

| Option | Why not |
|---|---|
| Use the webhook body as data | Needs a second Shopify mapper, puts personal data near the queue, and an old body can overwrite a new state |
| Store the full body, encrypted | Useful for replay, but a read by id gives a better state without keeping personal data |
| Do the work inside the request | A slow platform call breaks the 5 s limit, and WooCommerce does not send again |
| Webhooks only | Lost events stay lost |
| Polling only | Correct and simpler, but slow to notice a change; webhooks shorten the delay |
| Google Pub/Sub or Amazon EventBridge for Shopify | Shopify [offers both](https://shopify.dev/docs/apps/build/webhooks/subscribe), but they are cloud services and do not help WooCommerce |
| Shopify Events instead of classic webhooks | Fewer topics, and the official pages disagree on its status |
| Shopify subscriptions through the API | They can be listed, but Shopify deletes them after repeated failures and creating them is a write call |
| "Exactly once" delivery | Cannot be promised over HTTP; the plan is "at least once" with an apply step that is safe to repeat |
| Our own clock for the cursor | Clock difference between two machines can skip changes |
| Bulk queries for the full list | Good for large shops, but [they must be enabled, and again after 31 days without use](https://shopify.dev/docs/apps/build/apis/graphql-admin/bulk-operations/queries); out of scope for v0.1.0 |
| A parent table for stock items | It would hold the lock and the time of the last read, but adds a table for a rare overlap that a second read settles |
| Close a delete event at once if nothing is stored | A slow read that started earlier could insert the deleted order as live |
| `LISTEN` and `NOTIFY` to wake the worker | A short polling interval is enough; this can be added without a new design |

## Not confirmed or contradictory

These points were open on 2026-12-28. The design does not depend on one reading of them.

| Point | State | How the design copes |
|---|---|---|
| When does WooCommerce disable a webhook? | **Contradictory.** The [developer page](https://developer.woocommerce.com/docs/apis/rest-api/v3/webhooks/) says 5 failures; the [merchant page](https://woocommerce.com/document/webhooks/) and the 11.4.1 source say the seventh failure in a row | reads the status, does not count failures |
| Status of Shopify Events | **Contradictory** between the [versioning page](https://shopify.dev/docs/api/usage/versioning) and the [Events page](https://shopify.dev/docs/apps/build/events-webhooks) | not used |
| Access to orders for a new custom app | **Contradictory.** A [changelog post](https://shopify.dev/changelog/posts/new-custom-apps-must-enable-access-to-protected-customer-data) says that apps created since 2026-12-10 must enable it; the [authentication overview](https://shopify.dev/docs/apps/build/authentication-authorization) still says it is automatic | treats an access error as a setup fault; #9 checks it |
| Authorization code grant on an own development store before a distribution method is chosen | **Not confirmed** | tested against the fake server first |
| WooCommerce behaviour | **Read in docs and source, not tested** on a running shop | the fake server copies the documented behaviour; a real shop may differ |
| WooCommerce stock change and product modified time | **Not confirmed** | full stock comparison |

## Consequences

- The copy is correct as of the last complete reconciliation, not at every moment. A report always shows that time.
- A lost webhook costs a delay of one change read, not a lost order.
- The worker ([#4](https://github.com/nghiep-pham-ecosys/commerce-connector/issues/4)) comes before the real clients
  ([#6](https://github.com/nghiep-pham-ecosys/commerce-connector/issues/6)). It gets a small "read by id" interface and
  a fake behind it.
- The connector is not usable for a shop that blocks API reads, even if its webhooks arrive.
- A local WooCommerce shop does not send webhooks to a private address or an unusual port by default
  ([WordPress reference](https://developer.wordpress.org/reference/functions/wp_http_validate_url/)). A local run must
  plan for this.

## Revisit when

- a shop is so large that the daily full comparison uses too much of its budget;
- Shopify Events covers all needed topics and the pages agree on its status;
- the connector gets write access.
