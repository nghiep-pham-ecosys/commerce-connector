# ADR 0004: How the WooCommerce client reads a shop

- **Status:** Accepted. Built and tested with a fake server
  ([#16](https://github.com/nghiep-pham-ecosys/commerce-connector/issues/16)), not with a real shop.
- **Date:** 2026-12-28
- **Issue:** [#16](https://github.com/nghiep-pham-ecosys/commerce-connector/issues/16)
- **Links checked:** 2026-12-28. Source links point to release 11.4.1

## Context

- A WooCommerce shop is a WordPress site on a server of its owner. Plugins, a proxy or a maintenance page can answer in
  place of the [REST API](https://developer.woocommerce.com/docs/apis/rest-api/), also with the status 200.
- The documentation names no rate limit, no order that is stable while rows change, and no list of error codes. These
  points were read in the [source](https://github.com/woocommerce/woocommerce/tree/11.4.1/plugins/woocommerce/includes/rest-api/Controllers).
- Lists have pages and offsets, but no cursor.

## Decision

### 1. "Does not exist" needs two answers

An id counts as not existing only if

1. the read by id gives **404 with the code of this resource** (`woocommerce_rest_shop_order_invalid_id` or
   `woocommerce_rest_product_invalid_id`), and
2. the list, asked for this one id with `status=any`, answers **200 with no row and `X-WP-Total: 0`**.

The first answer alone is not enough. WooCommerce gives it also for an order or product that exists but
[cannot be loaded](https://github.com/woocommerce/woocommerce/blob/11.4.1/plugins/woocommerce/includes/class-wc-order-factory.php),
and for a product even if the key was deleted: an
[unknown key](https://github.com/woocommerce/woocommerce/blob/11.4.1/plugins/woocommerce/includes/class-wc-rest-authentication.php)
is no error of its own, the request goes on without a user. The list needs a valid key, and its total comes from the
database. `any` is not every status, so a small hole stays ("Known limits").

An order or product in the trash is not missing. It is found by its id, with the status `trash`.

Every other answer is an error. The body is never shown in it, only the status and a code that has the form of a REST
code:

| Answer | Error |
|---|---|
| 401 or 403 with a code that WooCommerce uses for keys and rights | the shop stops with `authorize_again` |
| 401, 403 or 404 with another code or none, a redirect, a page in HTML, a PHP notice in front of the JSON, a field that is missing | temporary |
| 429; 502, 503 or 504 with `Retry-After` | throttled; the try is given back |
| other 5xx, a timeout, no connection | temporary |
| 400 with a REST code | `setup`: our request is wrong |

### 2. Reads by id

- **Product.** The id of a variation leads to its parent. All pages of the variations are read. Prices name no currency,
  so the [currency of the shop](https://woocommerce.github.io/woocommerce-rest-api-docs/#retrieve-current-currency) is
  read each time. The user of the key needs the right `manage_woocommerce` for that.
  If the shop does not show all variations, the one that was asked for is added to the list, unless it is in the trash.
  If the list looks whole but does not have it, the read is a temporary error: the worker would mark the variation as
  gone. If it was really deleted, the next try gets the proof.
- **Stock.** One request, for the product or the variation itself. If `manage_stock` is `"parent"`, the quantity is the
  one of the parent.
- **Order.** One request. Amounts are asked for with `dp=6`, the precision that WooCommerce calculates with.
- Only named fields leave the client. [`_fields`](https://developer.wordpress.org/rest-api/using-the-rest-api/global-parameters/)
  cannot look into a list, so lines and refunds come with free text. The client drops it.

### 3. Lists: oldest first, with an overlap that proves itself

A list is sorted by `id` (by creation) or by `modified` (by update), **ascending**. New and changed objects then come at
the end, in front of the reader. Only rows that go away can hide another one, because all rows behind them move up.

- Each page starts ten rows before the end of the last one (`offset`, 100 rows for each page).
- The first row of a page must be one that was read before, and in a list by update it must be unchanged. Then nothing
  between the two pages was skipped.
- Each page must rise in the order that was asked for. For a list by update either the GMT times or the local times must
  rise, with 5 s of tolerance: WooCommerce sorts products, and orders in the older storage, by the
  [local time](https://github.com/woocommerce/woocommerce/blob/11.4.1/plugins/woocommerce/includes/data-stores/class-wc-product-data-store-cpt.php).
  The first row of a page is known, so this also covers the step between two pages.
- If the first row is not known, the page is not used. The place goes back by 90 rows, and `next()` raises a temporary error. The next
  call goes on from there.
- `X-WP-Total` counts objects that the shop cannot show, but the page leaves them out. Such a page is marked `hidden`:
  the list is not whole, and a missing id proves nothing. In a product, the list of variations is then incomplete.
- A page is checked completely before the place moves. So any error can be followed by the same page again.

A list ends in every case: after more than 10 pages of a changing or wrong list it is a permanent error, and a list that
hands out 25,000 objects is an error too, never a whole list.

**For the comparison ([ADR 0002](0002-webhook-intake-and-reconciliation.md#4-reconciliation-is-the-source-of-correctness)):**

- The newest source time is on the last page. The cursor is the newest time of the whole run.
- **A missing id proves nothing, also in a whole list.** Every id that is missing must be confirmed with a read by id.
  An order with a status that `any` leaves out is not in the list, but the read finds it.
- **The list of products by creation is cut by the local time.** WordPress stores no creation time in GMT for a draft or
  pending product that was never published
  ([`date_floating`](https://github.com/WordPress/WordPress/blob/7.0/wp-includes/post.php)). So with a filter
  by GMT, every span with a start leaves it out without a word, and the span without a start holds all of them. The
  local time is always stored, and without `dates_are_gmt` the filter [uses it](https://github.com/woocommerce/woocommerce/blob/11.4.1/plugins/woocommerce/includes/rest-api/Controllers/Version3/class-wc-rest-crud-controller.php).
  So a list above 25,000 products can be split without a gap. Only the digits of a limit count there, not its zone. This
  was read in the source, not tried on a running shop.
- Each page says how long the whole list is (`total`), so a list that is too long is split before it is read.
- A draft that another program stored without a date and that was never saved again has no time of its last change
  either. The change read does not see it; the full list does.

**Webhooks.** `webhooks()` reads the [list of webhooks](https://github.com/woocommerce/woocommerce/blob/11.4.1/plugins/woocommerce/includes/rest-api/Controllers/Version1/class-wc-rest-webhooks-v1-controller.php):
status, topic and address. The address holds the key of the shop, so it is a masked secret in memory and is in no log.

### 4. One pace for each shop

A request starts at the earliest 0.5 s after the start of the last one, whichever process sent that. The table
`request_pace` holds one time for each shop: before it, nobody sends a request. One statement checks and moves it. No
connection, transaction or lock is open during a wait or a request.

- A pause that the shop asks for moves the same time, so all processes keep it. It is never made shorter, and it is
  at most 24 h. A 429 without `Retry-After` counts as 10 s.
- One request waits up to 5 s for its turn. Longer waits raise `ThrottledError`, and the worker gives the try back.
- The table holds no state of a request, so a process that dies leaves nothing behind.

### 5. The key goes into the header only

HTTP Basic over HTTPS. WooCommerce would also accept the key
[in the address](https://woocommerce.github.io/woocommerce-rest-api-docs/#authentication-over-https), but addresses end
up in logs. If a server drops the `Authorization` header, the shop stops with `authorize_again`. No redirect is followed.

## Rejected options

| Option | Why not |
|---|---|
| The tables of the Shopify budget ([ADR 0003](0003-shopify-cost-budget.md)) with a cost of one | a bucket allows a burst, which a small server cannot take, and there is no answer that corrects the count |
| Newest first | every change moves rows, and nothing shows that a row was skipped |
| `page` without an overlap | one deleted order hides another one |
| Read all ids first | many requests before the first result, and the ids change too |
| The field `variations` of a product | it comes from a cache and holds only published and private ones |
| The body of an error in the log | plugins write anything into it |

## Consequences

- A resource that does not exist costs two requests, a simple product two, a variable product at least three.
- Ten of a hundred rows of each page are read twice.
- The pace limits the start of requests, not how many run at once. If a shop needs longer than 0.5 s for an answer, two
  processes can ask it at the same time.

## Known limits

- **Orders with a status that `any` leaves out.** In the order tables that is every status with
  `exclude_from_search` (for example `checkout-draft`) and every status that no active plugin registers
  ([source](https://github.com/woocommerce/woocommerce/blob/11.4.1/plugins/woocommerce/src/Internal/DataStores/Orders/OrdersTableQuery.php)).
  Such an order is found by its id. But if the shop also cannot load it, both answers say that it does not exist, and
  after a delete event or in the full comparison it is marked as gone. The API has no list that is free of this filter.
- **Products with very many variations on a slow shop can never be read.** The worker gives a read 30 s, and a request
  starts only in the first 23 s. If a request takes 1.5 s, that is about 15 requests: two or three for the product, its
  parent and the currency, and 12 pages of variations, so about 1,100 variations. At 0.5 s it is about 45 requests and
  3,900 variations. Each try starts at the first page. The event ends in the dead-letter list as `temporary`, and the log
  says "no time is left for a request". Half a list is never returned as a whole one.
- **A long run of rows that the shop cannot show** (about ten or more in a row at a bad place) ends the list with an
  error. The text names this cause. A shorter span of time around it helps, or a repair in the shop.
- **A shop whose time zone was changed, or an import with wrong local times,** can have times that rise neither in GMT
  nor in local time. A list by update over such rows ends with an error. The list by creation still works.
- A shop that ignores the order is not noticed if all rows of a page were changed within 5 s.
- An order or product **in the trash** that cannot be loaded looks as if it did not exist: the list does not count the
  trash. The same holds for a **variation** that cannot be loaded, because the list of products does not count variations.
- After a variation was deleted, a read of its id is empty. The worker finds the parent through the stored variant.
- An object that was hidden from the list (in the trash) and comes back behind the reader is not in this list. The
  event or the next run brings it.
- `id` as the second key for equal times was read in release 11.4.1 only. Older releases may order them in another way.
- An answer above 1 MiB is an error. No order or page of that size was tested.
- The price of one unit is a number that PHP calculated. It is no float here, but it was one there. The mapper should
  use `subtotal` and `total`.

## Revisit when

- shops older than release 10.3 no longer matter: since then
  [`/variations`](https://github.com/woocommerce/woocommerce/tree/11.4.1/plugins/woocommerce/includes/rest-api/Controllers/Version3)
  lists the variations of all products, so the full comparison would not have to read each variable product by id;
- a real shop answers in another way ([#9](https://github.com/nghiep-pham-ecosys/commerce-connector/issues/9));
- the comparison of a large shop takes all turns from the worker of the same shop.
