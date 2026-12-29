# ADR 0002: Webhook intake and reconciliation

- **Status:** Accepted. Built: the intake of sections 1 and 2 ([#3](https://github.com/nghiep-pham-ecosys/commerce-connector/issues/3)),
  and the worker of section 3 ([#2](https://github.com/nghiep-pham-ecosys/commerce-connector/issues/2),
  [#4](https://github.com/nghiep-pham-ecosys/commerce-connector/issues/4),
  [#5](https://github.com/nghiep-pham-ecosys/commerce-connector/issues/5)), and the platform clients of section 5
  ([#6](https://github.com/nghiep-pham-ecosys/commerce-connector/issues/6),
  [#16](https://github.com/nghiep-pham-ecosys/commerce-connector/issues/16)). The mappers of
  [#7](https://github.com/nghiep-pham-ecosys/commerce-connector/issues/7) are built too, so the worker processes the
  events of both platforms. The reconciliation of sections 4 and 6 is built too
  ([#8](https://github.com/nghiep-pham-ecosys/commerce-connector/issues/8)). All of it was tested with fake servers only.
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
`read_number`, which says which of our reads started later. The second value decides when two edits
share one second or a change does not move the source time. Two reads that overlap can then keep the older stock value
until the next comparison. This is accepted.

**The number of a read.** Every read takes one number from the Postgres sequence `read_number_seq`, and commits it,
before the platform is asked. The clock of the server cannot order reads, because it can step back by a second or two.
A delete that was read just after such a step would then count as older, and the order would stay live.

- `fetched_at` is still stored, for people and for the visible window. It decides no order, and there a second or two
  does not matter. Leases and waits use the clock too; a step only makes them a little longer or shorter.
- The sequence has no cache. With one, each session would keep numbers of its own, and they would no longer follow the
  time. Gaps are harmless.
- Row level security does not cover sequences. The application may take a number (`USAGE`) but not set the sequence
  back. Tenants share it, so a number shows how many reads all tenants made. It is not shown to a tenant.
- Rows from before the number have 0, so every new read counts as later. The migration sets this with a column default,
  because the forced policies hide all rows from an `UPDATE` of the owner. The default is then dropped, so a writer that
  forgets the number fails.
- A copy of the database must bring the sequence along, as `pg_dump` does. If the sequence starts again below the stored
  numbers, new reads lose against old rows.
- **What the number does not solve.** It says when a read was announced, not when the platform looked. A worker can take
  its number, stand still, and ask later than a worker with a higher number. If the source times are equal, its newer
  answer then loses. The next event or the comparison repairs that. The other direction is safe: a read with a higher
  number never started before the number was taken.

- The check and the write are one conditional upsert, or one step under a lock on the parent row. A separate read and
  write would lose updates. If two workers insert the same new order, the second one waits inside the upsert and then
  compares with the row of the first.
- Two equal pairs keep the stored row.
- A row that is gone comes back only through a read with a higher number than the one that found it gone, whatever the
  source times say.
- Marking a row as gone follows the same order and sets `read_number`. An empty read has no source time, so only the
  number counts. Otherwise a slow older read brings a deleted order back.
- If the read returns an older source time than the event had, the read was stale. The event is retried, not closed.
  Whole seconds are compared. For stock, the level at the location of the event is compared; if it is no longer listed,
  there is nothing to compare. A stale state is still a real one, so it is stored if it is newer than the copy. If it
  stays stale until the last try, the event goes to the dead-letter list as `stale_read`. The copy then holds the best
  state that the platform gave, and somebody can see that a newer one was promised. One case is not retried: if the
  copy already holds a live row with the source time of the event or a later one, the change is known and the event is
  closed, for an order or a product as `older`. This does not hold for a delete event, which a live row cannot know.
- Only reconciliation may go against this order, in one case (section 4).

**Parent and children.** They are written as one set, and only if the parent's new state wins. Order lines are
replaced as a set. Variants, and stock levels of an item, that are missing from a complete read get `gone_at`. A
partial or paged list of children never counts as complete: what it lists is stored, nothing is removed, and the event
is closed as `applied_partly`. There is one exception: a partial list without the location of a stock event, or without
the variation of a WooCommerce event, says nothing about the event, so the event is retried as `partial_read`. The reader gets that location and must return its level or a
complete list. For a location that was disconnected, only a complete list will do. If a product is gone, its variants
are gone too. Its stock levels are not touched; their own events and the full comparison do that.

A variant can move to another product. The two products have no common lock and their source times do not compare. So a
product takes a variant from another one only with a higher read number. If the other product holds it live from a later
read, it stays there. If a later read of the other product found it gone, it was removed or has just moved to us, and no
row can tell; the event is retried as `overlapping_read`.

**Stock has no parent row.** The writers of one item take turns on a transaction-level advisory lock on shop and item.
Each level then follows the usual order with its own source time. Reconciliation must take the same lock.

**When no row can remember a read.** An empty read of a resource that is not stored leaves nothing behind. A slower read
that started earlier could then insert the row and bring a deleted order to life. So the worker does not guess:

- A delete event with an empty read and no stored row is retried as `overlapping_read` while a read of the same
  resource with a lower number is open: another event that is claimed. A read with a higher number started later and
  cannot bring old news. A claimed event without a visible number counts as lower, because its number may not be
  committed yet.
- In WooCommerce the event of a variation reads its product, and before the answer nobody knows which one. So for a
  WooCommerce product every open product read of the shop with a lower number counts. The price is a retry that was not
  needed now and then.
- The delete event of a variation finds the product through the stored variation. The worker looks at the claim and
  again in the apply. If the variation was stored in between, the event is retried as `overlapping_read`.
- The same holds for a complete stock read without any level, if no level is stored.
- A stock read that is older than a stored level of the item, and lists a location that is not stored, is retried too.
  The newer read may have found that location gone.

**What reconciliation must do** ([#8](https://github.com/nghiep-pham-ecosys/commerce-connector/issues/8)). It takes one
number from the same sequence, and commits it, before each request to the platform, so each page has its own. It writes
through the same function with that number. The overlap check above sees events only, so reconciliation must cover the
overlap of its own reads with a delete event.

**Deletes.** A resource is marked as gone in two cases:

- A delete event came, and the read by id returns nothing without an error.
- WooCommerce returns the status `trash`. Its delete event means "moved to trash"
  ([source](https://github.com/woocommerce/woocommerce/blob/11.4.1/plugins/woocommerce/includes/class-wc-webhook.php), `order.deleted`), and the
  [read by id](https://github.com/woocommerce/woocommerce/blob/11.4.1/plugins/woocommerce/includes/rest-api/Controllers/Version3/class-wc-rest-crud-controller.php) still finds a trashed order.

**The product of a deleted WooCommerce variation.** A product that is deleted without the trash sends no delete event
of its own; only its variations do
([source](https://github.com/woocommerce/woocommerce/blob/11.4.1/plugins/woocommerce/includes/class-wc-webhook.php),
`is_valid_variation_delete_action`). So after the delete event of a stored variation, the worker reads the variation
and then its product, both by id. If both reads are empty, the first case above counts for both: they are marked as gone.

- Why this is proof enough: the rule needs a delete event because an empty read alone can have another cause. Here a
  delete event came for a part of this product, the variation is gone as the event said, and the product has its own
  empty read by id. The deletion of the product is the known cause of exactly this.
- A wrong permission or an outage does not look like this. The reader must return an error for them and may return
  "nothing" only if the platform says that the id does not exist. An error in either read changes nothing.
- Without a delete event, two empty reads prove nothing.
- A wrong mark is not final: the next successful read of the product clears it.
- What stays open: a product whose variations are not stored or that has none, and a product that still existed when the
  event of its last variation was handled. No event tells about them. The full comparison
  ([#8](https://github.com/nghiep-pham-ecosys/commerce-connector/issues/8)) must find them.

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
of 20 tries the event moves to the dead-letter list, which is a status in the same table, with an error class
and no payload. If the last try ended in a crash, the claim step moves it there. The next claim of any worker then logs
how many events of which shop ended that way; the function `take_unlogged_dead` returns each one once. The reader knows these kinds of errors:

| What happened | Answer |
|---|---|
| temporary: timeout, network, 5xx | try again after a random time between zero and a limit that doubles from 10 s up to 1 h |
| throttled, with a wait | waits as long as asked, plus up to a quarter as jitter. A wait above 1 h is cut to 1 h. The try is given back 50 times and counted in `waits`. After that each throttle uses up a try, so the event cannot go round for ever |
| access refused | the shop becomes `authorize_again`, so all its events wait. The try is given back. A shop paused by hand stays `paused`. If the shop was authorised again since the claim, its status stays as it is (see below) |
| our own setup is at fault, for example a wrong client secret | like temporary, with the class `setup`. It never stops a shop |
| permanent, also an answer that the mapper cannot read | dead at once, because another try changes nothing |
| no client for this platform in this version | waits 30 to 60 minutes. The try is given back. Each worker process logs one warning per shop |
| any other exception, in the reader or in the apply | like temporary, with the class name of the exception, never its text |
| the shop is not active when the read ends | nothing is written, the try is given back. Somebody may have paused it because its address is wrong |

**How long an outage may last.** With 20 tries an event of a shop that is down ends after 5.7 h in the middle, after
3.6 h or later in 99 of 100 cases, and after 11.4 h at most (simulated in a test, without the time of the reads). So an
outage of about 3 h needs no person. The price: after the outage an event can wait up to 1 h for its next try, and an
event that kills the worker does so 20 times. Reconciliation repairs a shop earlier than that.

**A late refusal of an old token.** A slow read with the old token can fail after the shop was authorised again. It must
not set the shop back to `authorize_again`. So each new authorization raises `shop.authorization_number`. The claim notes
the number, and the refusal counts only if it is still the same. The check is part of the update of the shop row, so
there is no gap between the two. If the new token is refused as well, the next claim notes the new number and that
refusal counts. A refresh does not raise the number: a token that is refreshed and refused in every read would
otherwise never stop the shop.

These numbers are starting values. A dead event can be replayed for one tenant or one shop
(`python -m commerce_connector.dead_events`): it gets all its tries again. A replay is safe, because the worker reads
the state of now.

One claim moves at most 100 such events per shop and then asks the next shop, so an empty answer can mean that more are
left, and the next call goes on from there.

### 4. Reconciliation is the source of correctness

Two comparisons run per shop. Only one run per shop is active at a time: the run holds a
[session-level advisory lock](https://www.postgresql.org/docs/18/explicit-locking.html) on the shop id, separate from
the token lock. A crash releases it. An unfinished row in the run table does not block the next run.

The lock and every write of a run use the same connection. So a run that lost its lock cannot write any more. Postgres
closes a connection that shows nothing for 10 minutes (`idle_session_timeout`); a run that only waits shows itself every
minute. So a frozen process keeps its lock for 10 minutes at most. No transaction is open while the run asks the
platform or waits.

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
  It is saved only when the run is complete. An empty first page keeps the old cursor. WooCommerce lists come oldest
  first, so there it is the newest source time of the whole run.
  It never goes back. A source time more than 1 hour ahead of our clock does not count, because after it the change read
  would see nothing for years. If an object could not be repaired because of a temporary error, the cursor stays too,
  but only for a few runs ("An object that cannot be read").
- **The first load has no cursor.** It reads slices of creation times, newest first: 7 days, then each slice as long as
  all before it together. It saves its progress after each complete slice, and after a crash it goes on from there. The
  cursor is the newest source time on the first page that shows an object. If every slice so far was empty, the load
  starts again, because nothing else would find an object that was created since. A change read follows in the same run.
  WooCommerce products are the exception: they are one whole list, because the creation time of a draft moves with each
  save. If that load stops, the next one reads the list again, but only what is not stored yet costs a read by id. The
  first load reports only how many objects it stored. The full comparison waits until it is complete.
  Shopify stock is not part of the first load. The first full comparison brings it and reports each item as "missing
  here".
- **Newest first (Shopify).** An object that changes while pages are read
  [moves in front of the cursor and is not received](https://shopify.dev/docs/api/usage/pagination-graphql#read-every-node-in-a-list).
  It is skipped, not read twice. Its new source time is later than every time on the first page, so the next change
  read starts before it and brings it. This is why the cursor must not come from a later moment than the first page.
  For WooCommerce the order is **oldest first**, with an overlap that shows a skip
  ([ADR 0004](0004-woocommerce-client.md#3-lists-oldest-first-with-an-overlap-that-proves-itself)).
- **Long lists are split by time**, because a client reads at most 25,000 objects in one go
  ([Shopify's limit](https://shopify.dev/docs/api/usage/limits), and our own for WooCommerce). `lists.py` does it, for
  the first load, the change read and the full comparison alike:
  - Shopify orders and products: all down to the last one received were read, so the next list ends there (plus 1 s).
  - Shopify stock: the list has no sort key. It is cut at the middle creation time of what was received, and both parts
    are read from the start.
  - WooCommerce: the first page says how long the list is. If it is too long, the span is halved, the older half first.
    For products the span is the **local** creation time, which drafts have too
    ([ADR 0004](0004-woocommerce-client.md#3-lists-oldest-first-with-an-overlap-that-proves-itself)).
  - If 25,000 objects share the same second, the run ends with the error `permanent`.
- **After an error.** The run waits after `throttled` and after a temporary error, then asks for the same page again,
  with a new read number. Waits for one request may take 10 minutes together. After 5 temporary errors in a row the
  list ends, and the run goes on with the next one: orders must not hold up products, stock and the webhook check.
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
| newer here | our source time is newer, and our `read_number` is higher than the number of the page read | no action |
| time went back | our source time is newer (also if our row is marked as gone), but our `read_number` is lower than the number of the page read, and a read by id confirms it; for example, the shop was restored from a backup | replace the row against the usual order, and report it |

A row is compared with the copy first, and only a difference leads to a read by id and a write. So a second run directly
after the first changes nothing, unless the shop changed. A repair uses the same mapper and the same "newer state only"
rule as the worker. The one exception is "time went back". The report holds counts and ids, no personal data.

Some lists do not show enough. These objects are read by id in each full comparison: WooCommerce products with
variations, and Shopify stock items with more than 10 locations.

**Absent rows.** A list never proves that an object is gone. WooCommerce leaves out some statuses, and a row can move
while pages are read. So the full comparison asks for each absent id by its id. It asks only for rows whose
`read_number` is lower than the start of the list. If a page was `hidden` (the shop counts more objects than it shows),
the run reports `list_not_whole` and still asks for the absent ids: an object that the shop counts but cannot load
answers with an error, not with "does not exist" (the exceptions are in
[ADR 0004](0004-woocommerce-client.md#known-limits)).

**A delete during a repair.** The worker can read a delete after the read of the run and before its write. If nothing is
stored yet, no row remembers the empty read, and the repair would bring the object back. So after each write the run
looks for a delete event with a higher read number for this id or one of its variations. If there is one, it reads
again. The worker commits its number before it reads, so the run cannot miss it.

**The visible window.** By default Shopify shows only
[orders created in the last 60 days](https://shopify.dev/docs/api/usage/access-scopes). Older ones need an extra scope.
An older order that is absent is "not visible". It is not an error. The window is a setting per shop, because the
extra scope changes it. Orders in the last day of the window also count as "not visible" when they are absent, because
they can leave it during a run.

**Safety stop.** A wrong or restored shop address can make every row look gone. If one full comparison would mark more
than 10 rows and more than 10% of a resource as gone, it marks none, reports it and waits for a person. Both numbers
are starting values. The person can start one full comparison with `--accept-gone`. It lifts the stop for all resources
of the shop in that run.

Parts count too, because an object can stay in the list and lose all of them: the variants of a product, and the levels
of a stock item. A state that would mark a live part as gone is held back until the end of its list. Then all lost parts
are counted against the live parts of the shop, together with those of the objects that are missing. If it is too much,
none of these states is written. The object then also keeps its old title, price and status. The row keeps its old source
time, so the next full comparison finds it again. In a
change read the same check covers what that list would remove.

**An object that cannot be read.** A read by id can end with a temporary error each time, for example because a plugin
breaks one order. Alone it would hold the first load and the cursor for ever. So after the third run that could not read
it, it is reported as `unreadable`. The slice and the cursor then move on, and the run counts as complete. Every full
comparison tries it again and reports it until it works. A success starts the count anew: a repair, or a read or list
that shows no difference (`readable_again`). So do 7 days without a failure.

A shop that is away must not make its objects unreadable. So after a failed read the run asks for two objects of the
same kind that could be read before: the one that was read last, and another one. If both fail, it tries up to
three of the next objects on the same page of the list that differ from the copy. Perhaps a plugin broke most of the old
orders, and a healthy new one waits behind them. Known limit (#20): objects on the next page are not tried, and objects
already known as unreadable can take the three places. Then the list ends there, and nothing is written or counted. If one of all these is answered, the failure counts for the object, and the list goes on. If none is, the list
ends and nothing counts. The answer "this id does not exist" that the list contradicts comes from a shop that works, so
it needs no such question, and it is tried twice only, not five times. If nothing of this kind is stored yet, the next successful read decides, and ten failures in a row end the
list. One case stays: a shop with fewer than ten orders, none of them ever read, while other reads work. After three runs
these orders are `unreadable`, and the full comparison adds them when they work again.

**The schedule.** The function `shops_due` lists the shops whose last complete run is old enough. A run that failed is
tried again after 5 minutes (full: 1 hour), a run without an end at once. If a database error ends two runs in a row, the
second one gets the end `database` and waits like any other failure. Change reads go before full comparisons. But with
more change reads than one process can do, a full comparison would never start. So one that is more than 1 hour late goes
first, and after it a change read has its turn. A shop that never had a complete full comparison counts as late at once.

### 5. Platform clients

- **Shopify: GraphQL only, version `2026-10`, set in one place.** REST has been
  [legacy since October 2024](https://shopify.dev/docs/api/admin-rest). A version is supported for at least 12 months;
  `2026-10` is accessible [until 2027-10-16](https://shopify.dev/docs/api/usage/versioning). After that, Shopify
  silently answers with another version. The client compares the `X-Shopify-API-Version` header of every answer and
  raises an alert if it differs or is missing. An alert is one log line with the level ERROR that starts with `ALERT`,
  once per shop and version in each process. The answer is still used: a field that no longer exists is an error of its
  own.
- **Shopify cost budget.** The limit is a [bucket of points per app and store](https://shopify.dev/docs/apps/build/apis/graphql-admin/rate-limits).
  Postgres holds the count, so all processes share it. The client reserves the cost before a call and corrects it from
  `extensions.cost` after it. Plan sizes are read from the answer. Details: [ADR 0003](0003-shopify-cost-budget.md).
- **A throttle is not a 429.** GraphQL answers
  [HTTP 200 with the code `THROTTLED`](https://shopify.dev/docs/api/usage/response-codes). The client checks `errors`
  in every answer before it uses the data.
- **Refused access.** An HTTP 401 and the code `ACCESS_DENIED` inside an HTTP 200 go the same way: one new token, which
  could have the missing scope, and after a second refusal the shop becomes `authorize_again`. A shop that Shopify
  itself closed (402, 403, 423, `SHOP_INACTIVE`) counts as temporary, because a new authorization would not open it.
- **Pages.** At most 250 objects per page and [25,000 per list](https://shopify.dev/docs/api/usage/pagination-graphql#pagination-limits).
  Shopify does not document what the answer looks like at that limit. So a list that reaches 25,000 objects is never
  taken as whole, even if the answer says that nothing follows: the caller must split it by time.
  A page that repeats its cursor or brings nothing new ends the read with an error. If the resource changes between two
  pages of its children, the read fails and is tried again: a list made of two states could hide a child.
- **WooCommerce.** No API rate limit is documented on the [REST API page](https://developer.woocommerce.com/docs/apis/rest-api/), and a host may set one. The client uses its own
  low limit per shop and obeys 429 and `Retry-After`. Details: [ADR 0004](0004-woocommerce-client.md).
- **Ask for less.** Shopify queries name no personal field. WooCommerce calls use
  [`_fields`](https://developer.wordpress.org/rest-api/using-the-rest-api/global-parameters/) to limit the answer, and
  the mapper drops every field that is not on its list.
- **An error is never "no data".** An answer with an access error is a failure of the shop connection. It never marks
  a row as gone.

### 6. Check that webhooks still arrive

| Platform | Check |
|---|---|
| WooCommerce | read the list of webhooks in each change read. Each of the eight topics (`created`, `updated`, `deleted`, `restored` for `order` and `product`) needs one active webhook with HTTPS and the path of this shop. The host is not compared, because the connector does not know its public name |
| Shopify, app file | the API [does not list these](https://shopify.dev/docs/api/admin-graphql/latest/queries/webhookSubscriptions), so use the signal below |
| Both | if three change reads within 7 days found changes without an event, and no event of that kind (order or product) came since the first of them, report "webhooks silent" |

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
| How long Shopify signs webhooks with the old client secret | **Contradictory.** The [page on webhooks](https://shopify.dev/docs/apps/build/webhooks/verify-deliveries) says up to 1 hour; the [page on credentials](https://shopify.dev/docs/apps/build/authentication-authorization/manage-credentials#rotate-your-client-secret) says until the old secret is revoked | accepts both secrets as long as both are set |
| How long a lost refresh can be repeated | **Contradictory.** The [text](https://shopify.dev/docs/apps/build/authentication-authorization/access-tokens#token-refresh) says until the new token is used, at most 30 days; a comment in the [sample code](https://shopify.dev/docs/apps/build/authentication-authorization/authenticate-standalone-apps) speaks of one hour | the worker tries again within seconds; after an `invalid_grant` a person authorises again |
| Encoding of the callback signature | Hex, but only in the [sample code](https://shopify.dev/docs/apps/build/authentication-authorization/authenticate-standalone-apps#verify-the-hmac), not in the text | accepts hex only |
| Status and format of `app_not_installed` and `shop_not_permitted` | **Not documented**; the [page](https://shopify.dev/docs/apps/build/authentication-authorization/client-credentials-grant) shows only a text | looks for the two words in any 4xx answer |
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
