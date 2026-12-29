# Common data model

Status: **built**. The eight tables of [#2]
([migration](../src/commerce_connector/migrations/0001_tenant_tables.sql)) and `shop_credential`
([migration](../src/commerce_connector/migrations/0003_shop_credential.sql), kinds for tokens in
[0005](../src/commerce_connector/migrations/0005_shop_tokens.sql)) exist. The worker ([#4]) and the token provider
([#5]) write them. The three tables of the cost budget
([migration](../src/commerce_connector/migrations/0006_rate_budget.sql)) belong to the Shopify client ([#6]), and
`request_pace` ([module](../src/commerce_connector/request_pace.py)) to the WooCommerce client ([#16]). The mappers of
both platforms exist ([#7]). The comparison ([#8]) writes the last three tables
([migration](../src/commerce_connector/migrations/0009_reconciliation.sql)). Platform links were checked on 2026-12-28.

## Tables

```mermaid
erDiagram
    TENANT ||--o{ SHOP : owns
    SHOP ||--o{ SHOP_CREDENTIAL : uses
    SHOP ||--o{ RAW_EVENT : receives
    SHOP ||--o{ PRODUCT : sells
    SHOP ||--o{ VARIANT : sells
    PRODUCT ||--|{ VARIANT : has
    SHOP ||--o{ SHOP_ORDER : takes
    SHOP_ORDER ||--o{ ORDER_LINE : contains
    SHOP ||--o{ INVENTORY_LEVEL : stocks
    VARIANT |o..o{ INVENTORY_LEVEL : "matched by source item id"
    VARIANT |o..o{ ORDER_LINE : "matched by source variant id"
    SHOP ||--o{ SYNC_CURSOR : tracks
    SHOP ||--o| RATE_BUDGET : limits
    RATE_BUDGET ||--o{ RATE_RESERVATION : "holds back"
    SHOP ||--o{ QUERY_COST : charges
    SHOP ||--o| REQUEST_PACE : "slows down"
    SHOP ||--o{ RECONCILIATION_RUN : checks
    RECONCILIATION_RUN ||--o{ RECONCILIATION_FINDING : reports

    TENANT {
        uuid id PK
        text label
    }
    SHOP {
        uuid id PK
        uuid tenant_id FK
        text platform "shopify or woocommerce"
        text base_url "normalised, unique in the whole system"
        text shop_key "found by intake, unique per platform"
        text currency "null until the first read"
        text status "active, paused or authorize again"
        text access_grant "how a token is made; null until connected"
        int authorization_number "goes up with each new authorization"
        int order_window_days "null means no limit"
        timestamptz last_claimed_at
    }
    SHOP_CREDENTIAL {
        uuid id PK
        uuid tenant_id FK
        uuid shop_id FK
        text kind "webhook secret, Shopify token or WooCommerce key"
        bytea ciphertext
        text key_id "which key encrypted it"
        timestamptz expires_at "of the access token or the old webhook secret"
    }
    RAW_EVENT {
        uuid id PK
        uuid tenant_id FK
        uuid shop_id FK
        text delivery_key "unique per tenant and shop"
        text topic
        text source_id "resource to read"
        text source_location_id "stock events only"
        timestamptz source_updated_at "if the platform sent it"
        timestamptz received_at
        text status "pending, claimed, done or dead"
        int attempts
        int waits "throttled without losing a try"
        timestamptz next_attempt_at
        timestamptz lease_until
        uuid claim_token
        text error_class "of the last failed try"
        text outcome "only when done"
        bigint read_number "newest read for this event"
        boolean dead_logged "a worker wrote it to its log"
    }
    PRODUCT {
        uuid id PK
        uuid tenant_id FK
        uuid shop_id FK
        text source_id
        text title
        text status
        text source_status
        timestamptz source_updated_at
        bigint read_number "which read is later"
        timestamptz fetched_at
        timestamptz gone_at
    }
    VARIANT {
        uuid id PK
        uuid tenant_id FK
        uuid shop_id FK
        uuid product_id FK
        text source_id
        text source_item_id "key for stock"
        text sku
        numeric price
        text currency
        timestamptz source_updated_at
        bigint read_number "which read is later"
        timestamptz fetched_at
        timestamptz gone_at
    }
    SHOP_ORDER {
        uuid id PK
        uuid tenant_id FK
        uuid shop_id FK
        text source_id
        text order_number
        text status
        text source_status
        numeric total "before returns and refunds"
        numeric total_original "when placed; null if not sent"
        numeric total_current "after edits and returns; null if not sent"
        numeric total_refunded "the money that went back"
        text currency
        timestamptz source_created_at
        timestamptz source_updated_at
        bigint read_number "which read is later"
        timestamptz fetched_at
        timestamptz gone_at
    }
    ORDER_LINE {
        uuid id PK
        uuid tenant_id FK
        uuid order_id FK
        text source_id
        text source_variant_id
        text sku
        text title
        numeric quantity "units ordered"
        numeric quantity_current "units left; null if not sent"
        numeric unit_price "before discounts; null without units"
        text currency
        timestamptz source_updated_at "copied from the order"
    }
    INVENTORY_LEVEL {
        uuid id PK
        uuid tenant_id FK
        uuid shop_id FK
        text source_item_id
        text source_location_id
        numeric available "null means not tracked"
        timestamptz source_updated_at
        bigint read_number "which read is later"
        timestamptz fetched_at
        timestamptz gone_at
    }
    SYNC_CURSOR {
        uuid id PK
        uuid tenant_id FK
        uuid shop_id FK
        text resource "order or product"
        timestamptz newest_source_time
        timestamptz loaded_back_to "progress of the first load"
        timestamptz completed_at
    }
    RATE_BUDGET {
        uuid id PK
        uuid tenant_id FK
        uuid shop_id FK "one row per shop"
        numeric available "without the open reservations"
        numeric maximum "from the last answer"
        numeric restore_per_second "from the last answer"
        timestamptz measured_at
        numeric spent "all points ever counted as used"
    }
    RATE_RESERVATION {
        uuid id PK
        uuid tenant_id FK
        uuid shop_id FK
        numeric cost
        numeric spent_before "spent, when it was made"
        timestamptz expires_at "then it counts as used"
    }
    QUERY_COST {
        uuid id PK
        uuid tenant_id FK
        uuid shop_id FK
        text query_key "name and hash of the query"
        numeric requested "as the platform reported it"
    }
    REQUEST_PACE {
        uuid id PK
        uuid tenant_id FK
        uuid shop_id FK "one row per shop"
        timestamptz next_at "no request before this time"
    }
    RECONCILIATION_RUN {
        uuid id PK
        uuid tenant_id FK
        uuid shop_id FK
        text kind "changes or full"
        timestamptz started_at
        timestamptz finished_at "null: on its way, or it crashed"
        text error_class "null and finished: complete"
        int compared
        int loaded "by the first load"
        int repaired
        int marked_gone "rows, also variants and levels"
        int remaining
        int not_visible
    }
    RECONCILIATION_FINDING {
        uuid id PK
        uuid tenant_id FK
        uuid run_id FK
        text resource
        text source_id
        text difference_class
        text action
        bool event_seen "null: does not apply"
    }
```

| Tables | Come with |
|---|---|
| tenant, shop, raw_event, product, variant, shop_order, order_line, inventory_level | [#2] |
| shop_credential | [#3] for webhook secrets, [#5] for tokens and keys |
| rate_budget, rate_reservation, query_cost | [#6]; how they work: [ADR 0003](adr/0003-shopify-cost-budget.md) |
| request_pace | [#16]; how it works: [ADR 0004](adr/0004-woocommerce-client.md#4-one-pace-for-each-shop) |
| sync_cursor, reconciliation_run, reconciliation_finding | [#8] |

The table for orders is called `shop_order`, because `order` is a reserved word in SQL.

## Rules for every table

- **Tenant.** Every table except `tenant` has `tenant_id` and a forced row level policy. In `tenant` the policy
  compares the table's own `id`. Foreign keys include `tenant_id`; the diagram leaves this out to stay readable.
  Parents have a unique key on (`tenant_id`, `id`), or on (`tenant_id`, `shop_id`, `id`) if the child also has
  `shop_id`. Children reference that key. A variant can therefore not point to a product of another shop.
  See [ADR 0001](adr/0001-stack-and-tenancy.md#3-tenancy-one-schema-tenant_id-row-level-security).
- **Source.** Shop data keeps the id and the time of the platform. The source id is unique within a tenant and a shop
  (for a line: within its order). It is text, because Shopify and WooCommerce use different forms. A line takes its
  source time from its order. If a platform gives no time for a row, the time of its parent is used. A WooCommerce draft
  that another program stored without a date has no time at all. It gets 1970-01-01, so every real time is newer.
- **Source time and read number.** `source_updated_at` is the platform's time. `read_number` comes from one sequence for
  the whole database and is taken before a read starts. Together they decide which state is newer. `fetched_at` is the
  clock at that moment. It is for people and for the visible window; it decides no order, because a clock can step back
  ([ADR 0002](adr/0002-webhook-intake-and-reconciliation.md#3-worker-claim-read-apply)).
- **UTC.** All times are `timestamptz`. The WooCommerce mapper reads the GMT fields.
- **Money.** `numeric` with a currency next to it, `Decimal` in Python, never a float. WooCommerce sends money as
  [text with two decimals](https://developer.woocommerce.com/docs/apis/rest-api/). The `dp` parameter changes that, and the
  client asks for six. Amounts are in the shop currency, and the connector does not round them.
- **Status.** The common value comes from a short list. The platform's own value stays in `source_status`. A value that
  is not on the list becomes `unknown` and is reported. It is not guessed. The lists are in
  [`statuses.py`](../src/commerce_connector/statuses.py); the database does not check them.
- **Gone.** A row that no longer exists at the source gets `gone_at`. It is not removed. Order lines are the exception:
  they are replaced together with their order. When a row counts as gone:
  [ADR 0002](adr/0002-webhook-intake-and-reconciliation.md#3-worker-claim-read-apply).

## Credentials of a shop

| `kind` | Inside the encrypted text |
|---|---|
| `webhook_secret`, `webhook_secret_previous` | one secret |
| `shopify_token` | the access token and, for an authorization code, its refresh token |
| `woocommerce_key` | the consumer key and the consumer secret |

A shop has at most one row per kind. The encrypted text also holds the tenant, the shop and the kind, so
no row can be renamed to another kind without encrypting it again. `access_grant` is `client_credentials`,
`authorization_code` or `key_pair`. How they are used:
[ADR 0001](adr/0001-stack-and-tenancy.md#4-tokens-one-provider-per-shop).

## What happened to an event

`outcome` is set when an event is done ([#4]):

| Outcome | Meaning |
|---|---|
| `applied` | the state was stored |
| `applied_partly` | stored, but the list of children was not complete, so nothing was removed |
| `older` | the copy already had a newer state; nothing changed |
| `gone` | the resource was marked as gone |
| `not_visible` | the read was empty and proves nothing; the row, if there is one, was kept |

`error_class` says why an event waits for another try or is dead: `temporary`, `throttled`, `access`, `setup`, `permanent`,
`no_reader` (this worker cannot read the platform, or its settings are missing; the event waits and loses no
try), `stale_read`, `partial_read`, `overlapping_read`, `shop_not_active`, `unexpected:<class>`, or from the claim `lease_expired` and
`out_of_tries`. `next_attempt_at` of a closed event is the time when the worker closed it.

`gone_at` is the start of the newest read that found the row gone, not the time of the delete in the shop.

## What a comparison found

`reconciliation_finding` has one row for each difference ([#8]). `action` is `added`, `replaced`, `marked_gone` or
`none`. `event_seen` says if the intake got an event about this change; null means that the question does not apply.

| `difference_class` | Meaning |
|---|---|
| `missing_here`, `stale_here`, `different_at_same_time`, `gone_at_source`, `newer_here`, `time_went_back` | the classes of [ADR 0002](adr/0002-webhook-intake-and-reconciliation.md#4-reconciliation-is-the-source-of-correctness). `gone_at_source` with the action `replaced` means that a part is gone, for example a variation |
| `unreadable` | the platform's data for this object cannot be used, or three runs could not read it; the log names the reason |
| `not_repaired` | a temporary error or an overlap; the run is not complete and the next one tries again |
| `readable_again` | earlier runs could not read this object, and now nothing is wrong with it |
| `safety_stop` | too many rows look gone (variants and levels count too), so none was marked |
| `list_not_whole` | the shop counts objects that it does not show |
| `webhook_missing`, `webhook_not_active` | `source_id` is the topic |
| `webhooks_silent` | changes come without any event |
| `webhooks_not_checked` | the list of webhooks could not be read |

Orders that are not visible are only counted, in `reconciliation_run.not_visible`. A finished run without an
`error_class` is complete, also if `remaining` is not zero. `error_class` has the values of an event, for example
`temporary`, `throttled`, `access` or `overlapping_read`. `database` means that a database error ended two runs in a row.

## How the platforms map

| Common | Shopify | WooCommerce |
|---|---|---|
| shop address | shop domain | address of the site |
| shop key | shop domain | long random key made by the connector |
| product and variant | product with its variants | variable product with its variations; a simple product becomes one product with one variant |
| stock | one level per inventory item and location | one quantity, stored under the location `default`; none for a product in the trash |
| order status | payment and fulfilment status, combined; the source value is for example `PAID/UNFULFILLED` | one status |
| removed resource | delete topic, then an empty read | delete topic, then status `trash`, or a 404 that [a second answer confirms](adr/0004-woocommerce-client.md#1-does-not-exist-needs-two-answers) |

Order lines and stock levels have **no foreign key to a variant**. An order can arrive before its product, and a
product can be deleted while its orders stay. They are matched by source id when both exist.

WooCommerce product events also fire for variations
([source](https://github.com/woocommerce/woocommerce/blob/11.4.1/plugins/woocommerce/includes/class-wc-webhook.php)), so the id in the event can be a variation. If the read returns a variation, or
the id belongs to a stored variant, the worker reads and applies the parent product. The effect was not tested on a
running shop.

- The read by the id of a variation returns the parent product with the id of the parent. The event is applied to it.
- After a delete, that read is empty. If the copy knows the variation, the worker reads its stored parent. The delete
  event and the empty read prove that this variation is gone, also if the list of the parent is not complete.
- If the read of the parent is empty too, the parent and all its variations are gone. The reason is in
  [ADR 0002](adr/0002-webhook-intake-and-reconciliation.md), section 3, "Deletes".
- An id that is stored as a product is never treated as a variation, even if it was one before.
- Such an event is compared with the time of its variation, because the time of the parent does not have to move.

## Mappers

A mapper ([Shopify](../src/commerce_connector/shopify_mapper.py),
[WooCommerce](../src/commerce_connector/woocommerce_mapper.py)) is a set of pure functions. It reads named fields only,
so a field that nobody named cannot come out. What it cannot read is a `MappingError`: the event is dead at once
(`permanent`), and the log names the field, never its value. After a repair the event can be replayed.

- **Missing or null.** A field that is missing is always an error: the client did not ask for it, or the platform
  changed. Null is accepted only where the platform documents it or its source shows it, for example a variant that was
  deleted.
- **Money** must be a text. A JSON number was a float at the platform, so it is refused. The decimals stay as they were
  sent. WooCommerce can send the price of a product as somebody typed it, for example `.5` or `5.`
  ([source](https://github.com/woocommerce/woocommerce/blob/11.4.1/plugins/woocommerce/includes/wc-formatting-functions.php), `wc_format_decimal`).
  Only that price may have these forms. The currency of a Shopify variant price is the currency of the shop; for WooCommerce products the client must
  give it, because a product does not name one. All amounts of one order must have one currency. It is the currency of
  the shop, not the one that the customer saw.
- **Unit price** is the price before discounts, without the rule for taxes, which is out of scope. Shopify:
  `originalUnitPriceSet`. WooCommerce: `subtotal` divided by `quantity`, with 28 digits if the quotient has no end. The
  WooCommerce field `price` is not used:
  [its source](https://github.com/woocommerce/woocommerce/blob/11.4.1/plugins/woocommerce/includes/rest-api/Controllers/Version2/class-wc-rest-orders-v2-controller.php)
  (`get_order_item_data`) divides floats, after discounts. WooCommerce sends `subtotal` without tax. The Shopify price
  can include tax, so the two differ in a shop whose prices include it.
- **A WooCommerce line without units** can still have an amount
  ([source](https://github.com/woocommerce/woocommerce/blob/11.4.1/plugins/woocommerce/includes/admin/wc-admin-functions.php), `wc_save_order_items`).
  Its unit price is null, because there is nothing to divide by. The amount of the line is not stored, but it is part of
  the total of the order. The other lines are not touched.
- **Ids.** `gid://shopify/<Type>/<n>` becomes `<n>`, the number that webhooks use. Another type is an error.
- **Times** need a zone. Only the `_gmt` fields of WooCommerce may come without one, and they are read as UTC.
- **An order without lines** is a normal order. Shipping, fees and taxes are part of the total and are no lines.
- **A line of a deleted product** keeps its title and has no variant id. WooCommerce keeps the id of the parent if only
  the variation was deleted; that id then belongs to no variant.
- **The title of a line.** Shopify sends the title of the product, WooCommerce the name of the item, which can include
  the options of the variation. They are copied as they are.
- **Stock that is not tracked** is null, not zero. A WooCommerce variation can take its stock from its parent
  (`manage_stock` is `parent`). Its `source_item_id` is then the id of the parent, so the stock is not counted twice.
- **Kinds of WooCommerce products.** A grouped product has no variant, because nobody can order it. A `variable` one
  has its variations. Every other kind counts as a simple product.

### Status

| Common | Shopify | WooCommerce |
|---|---|---|
| `pending` | `PENDING`, `AUTHORIZED`, `PARTIALLY_PAID` | `pending`, `on-hold` |
| `paid` | `PAID` or `PARTIALLY_REFUNDED`, and something is still to be delivered | `processing` |
| `completed` | the same, and `FULFILLED` or `FULFILLMENT_NOT_REQUIRED` | `completed` |
| `refunded` | `REFUNDED` | `refunded` |
| `failed` | `VOIDED`, `EXPIRED` | `failed` |
| `cancelled` | `cancelledAt` is set, whatever the payment and the delivery say, also if one is missing or not known | `cancelled` |
| `draft`, `trashed` | none | the drafts; `trash` |
| `unknown` | not cancelled, and any other value in one of the two parts, or no payment status | any other value, for example from a plugin |

Products: `active`, `unlisted`, `private`, `archived`, `draft`, `trashed` and `unknown`. This is our reading of the
short descriptions of both platforms (links in `statuses.py`). The worker logs a warning for each `unknown`.

### Which total

**Decision: `total` is Shopify's `totalPriceSet` and WooCommerce's `total`.** Both are the value of the order before
returns and refunds. The other amounts are stored next to it.

What the platforms say:

| Amount | Definition |
|---|---|
| WooCommerce `total` | the sum of what the order holds now, [calculated again after an edit](https://github.com/woocommerce/woocommerce/blob/11.4.1/plugins/woocommerce/includes/abstracts/abstract-wc-order.php) (`calculate_totals`). A refund is [an object of its own](https://github.com/woocommerce/woocommerce/blob/11.4.1/plugins/woocommerce/includes/wc-order-functions.php) (`wc_create_refund`) and does not change it |
| Shopify [`totalPriceSet`](https://shopify.dev/docs/api/admin-graphql/2026-10/objects/Order) | before returns |
| Shopify `currentTotalPriceSet` | after returns |
| Shopify `originalTotalPriceSet` | when the order was placed |
| Shopify `totalRefundedSet` | the money that was refunded |

One order as an example: two mugs at 10.00 and a plate at 20.00. Then one mug is removed before the payment. Then the
order is paid, and the plate comes back and is refunded.

| After | WooCommerce `total` | refunded | Shopify `original` | `total` | `current` | refunded |
|---|---|---|---|---|---|---|
| the order | 40.00 | 0 | 40.00 | 40.00 | 40.00 | 0 |
| the edit | **30.00** | 0 | 40.00 | **30.00 or 40.00** | 30.00 | 0 |
| the refund | **30.00** | 20.00 | 40.00 | **as in the line above** | 10.00 | 20.00 |

- **After a refund** only `total` can be equal: `current` goes down and the WooCommerce total does not.
- **After an edit that adds something** both totals grow. For Shopify this follows from the definitions: the value at
  the start has a field of its own.
- **After an edit that removes something Shopify's pages are silent.** The page on
  [`LineItem`](https://shopify.dev/docs/api/admin-graphql/2026-10/objects/LineItem) says that `quantity` still counts
  removed units, so `total` may count them too. It would then be higher than in WooCommerce. This needs a check on a
  real store ([#9]).
- `current` plus `refunded` was not chosen. The pages do not say if a refund without a return lowers `current`. If it
  does not, the sum is too high.

`quantity` follows the same choice: the units ordered. Here the difference is documented: after an edit, Shopify still
counts a removed unit and WooCommerce does not. `quantity_current` holds what is left, for Shopify only.

All parts are stored: `total_original`, `total_current`, `total_refunded` and `quantity_current`. So the choice can
change without a new read. Orders that the open point can touch are those where `total` is not `total_current` and
`total_refunded` is zero.

## What is not stored

| Left out | Reason |
|---|---|
| name, address, e-mail, phone | personal data; nothing here needs it |
| customer id | points to a person and is not needed to compare orders |
| order notes, custom line fields, metadata | free text can hold personal data |
| IP address and browser details | personal data |
| payment details | never needed |
| the raw webhook body | can hold all of the above |

Shopify treats orders as
[protected customer data](https://shopify.dev/docs/apps/launch/protected-customer-data) even without these fields.
Order data without names and contact details is its level 1. The connector plans to ask for level 1 only.

A test looks for forbidden column names ([#2]). Other tests send orders and products with personal fields through the
mappers and check that none comes out, and that none reaches any table ([#7]).

Order numbers and product titles are stored. Shop owners write them, so they are not expected to name a customer, but
the connector cannot prove it.

[#2]: https://github.com/nghiep-pham-ecosys/commerce-connector/issues/2
[#3]: https://github.com/nghiep-pham-ecosys/commerce-connector/issues/3
[#4]: https://github.com/nghiep-pham-ecosys/commerce-connector/issues/4
[#5]: https://github.com/nghiep-pham-ecosys/commerce-connector/issues/5
[#6]: https://github.com/nghiep-pham-ecosys/commerce-connector/issues/6
[#7]: https://github.com/nghiep-pham-ecosys/commerce-connector/issues/7
[#8]: https://github.com/nghiep-pham-ecosys/commerce-connector/issues/8
[#9]: https://github.com/nghiep-pham-ecosys/commerce-connector/issues/9
[#16]: https://github.com/nghiep-pham-ecosys/commerce-connector/issues/16
