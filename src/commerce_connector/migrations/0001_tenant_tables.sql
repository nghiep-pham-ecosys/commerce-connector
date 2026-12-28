-- Tenants, shops, the event queue and the common model (docs/data-model.md).
--
-- Rules for every tenant table (ADR 0001, section 3). A test fails if a table breaks one:
--   * Row level security is enabled and FORCED. Without FORCE the owner of the table is not checked.
--   * There is one policy, the same everywhere, for reading (USING) and for writing (WITH CHECK).
--     Without a tenant the setting is missing or empty, nullif() makes it null, and no row matches.
--   * Foreign keys and unique keys contain tenant_id. Postgres does not apply row security to these
--     checks, so a key without it could link to a row of another tenant, or reveal that it exists.
--     Accepted exceptions: two keys of shop (see there), and the primary keys. A primary key shows that
--     an id exists, but only to somebody who already knows that random id.
--
-- connector_app never gets TRUNCATE, because row security does not apply to it. It gets DELETE only
-- where rows are really removed. Rows that are gone at the source get gone_at instead.

revoke all on schema public from public;
grant usage on schema public to connector_app;


create table tenant (
    id    uuid primary key default uuidv7(),
    -- A technical label, for example "acme". Not the name of a person.
    label text not null
);

alter table tenant enable row level security;
alter table tenant force row level security;
-- The one table that is compared by its own id.
create policy tenant_isolation on tenant
    using (id = nullif(current_setting('app.tenant_id', true), '')::uuid)
    with check (id = nullif(current_setting('app.tenant_id', true), '')::uuid);
grant select, insert, update on tenant to connector_app;


create table shop (
    id                uuid primary key default uuidv7(),
    tenant_id         uuid not null references tenant (id),
    platform          text not null check (platform in ('shopify', 'woocommerce')),
    -- The code normalises the address. This check only refuses common forms that are not normalised:
    -- upper case in the host, a slash at the end, a query, a fragment or a user name.
    base_url          text not null
        check (base_url ~ '^https?://[a-z0-9.-]+(:[0-9]+)?(/[^?#[:space:]]*[^/?#[:space:]])?$'),
    shop_key          text not null,
    -- Null until the shop was read for the first time.
    currency          text check (currency ~ '^[A-Z]{3}$'),
    status            text not null default 'active' check (status in ('active', 'paused', 'authorize_again')),
    -- How far back the platform lets us read orders. Null means no limit.
    order_window_days integer check (order_window_days > 0),
    -- Null means that no event was claimed yet. Such a shop comes first.
    last_claimed_at   timestamptz,

    unique (tenant_id, id),
    -- These two keys are unique across all tenants on purpose. One shop belongs to one tenant, and the
    -- intake must find exactly one shop for a key.
    unique (base_url),
    unique (platform, shop_key)
);

alter table shop enable row level security;
alter table shop force row level security;
create policy tenant_isolation on shop
    using (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid)
    with check (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid);
grant select, insert, update on shop to connector_app;


-- The queue. An event says what to read again; it holds no data of the shop.
create table raw_event (
    id                 uuid primary key default uuidv7(),
    tenant_id          uuid not null,
    shop_id            uuid not null,
    delivery_key       text not null,
    topic              text not null,
    source_id          text not null,
    source_location_id text,
    source_updated_at  timestamptz,
    received_at        timestamptz not null default now(),
    status             text not null default 'pending' check (status in ('pending', 'claimed', 'done', 'dead')),
    attempts           integer not null default 0 check (attempts >= 0),
    next_attempt_at    timestamptz not null default now(),
    lease_until        timestamptz,
    claim_token        uuid,
    error_class        text,

    foreign key (tenant_id, shop_id) references shop (tenant_id, id),
    -- The same delivery is stored once.
    unique (tenant_id, shop_id, delivery_key),
    -- A claimed event has a lease and a token. Any other event has neither, so an old token never fits.
    check (num_nonnulls(lease_until, claim_token) = case when status = 'claimed' then 2 else 0 end)
);

-- For the claim: the oldest open event of one shop. Closed events are not in the index.
create index raw_event_open on raw_event (tenant_id, shop_id, next_attempt_at, id)
    where status in ('pending', 'claimed');

alter table raw_event enable row level security;
alter table raw_event force row level security;
create policy tenant_isolation on raw_event
    using (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid)
    with check (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid);
grant select, insert, update on raw_event to connector_app;


-- The common model. source_updated_at is the time of the platform, fetched_at is when our read started.
-- Together they decide which state is newer, so neither may be null.
-- The list of common status values comes with the mappers (issue #7); until then status is free text.

create table product (
    id                uuid primary key default uuidv7(),
    tenant_id         uuid not null,
    shop_id           uuid not null,
    source_id         text not null,
    title             text not null,
    status            text not null,
    source_status     text not null,
    source_updated_at timestamptz not null,
    fetched_at        timestamptz not null,
    gone_at           timestamptz,

    foreign key (tenant_id, shop_id) references shop (tenant_id, id),
    unique (tenant_id, shop_id, source_id),
    -- The target of the foreign key in variant.
    unique (tenant_id, shop_id, id)
);

alter table product enable row level security;
alter table product force row level security;
create policy tenant_isolation on product
    using (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid)
    with check (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid);
grant select, insert, update on product to connector_app;


create table variant (
    id                uuid primary key default uuidv7(),
    tenant_id         uuid not null,
    shop_id           uuid not null,
    product_id        uuid not null,
    source_id         text not null,
    source_item_id    text not null,
    sku               text,
    -- Null when the shop has set no price.
    price             numeric,
    currency          text not null check (currency ~ '^[A-Z]{3}$'),
    source_updated_at timestamptz not null,
    fetched_at        timestamptz not null,
    gone_at           timestamptz,

    foreign key (tenant_id, shop_id) references shop (tenant_id, id),
    -- With shop_id in the key, a variant cannot point to a product of another shop of the same tenant.
    foreign key (tenant_id, shop_id, product_id) references product (tenant_id, shop_id, id),
    unique (tenant_id, shop_id, source_id)
);

-- A product and its variants are read and written as one set.
create index variant_product on variant (tenant_id, shop_id, product_id);

alter table variant enable row level security;
alter table variant force row level security;
create policy tenant_isolation on variant
    using (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid)
    with check (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid);
grant select, insert, update on variant to connector_app;


create table shop_order (
    id                uuid primary key default uuidv7(),
    tenant_id         uuid not null,
    shop_id           uuid not null,
    source_id         text not null,
    order_number      text not null,
    status            text not null,
    source_status     text not null,
    total             numeric not null,
    currency          text not null check (currency ~ '^[A-Z]{3}$'),
    source_created_at timestamptz not null,
    source_updated_at timestamptz not null,
    fetched_at        timestamptz not null,
    gone_at           timestamptz,

    foreign key (tenant_id, shop_id) references shop (tenant_id, id),
    unique (tenant_id, shop_id, source_id),
    -- The target of the foreign key in order_line.
    unique (tenant_id, id)
);

alter table shop_order enable row level security;
alter table shop_order force row level security;
create policy tenant_isolation on shop_order
    using (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid)
    with check (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid);
grant select, insert, update on shop_order to connector_app;


create table order_line (
    id                uuid primary key default uuidv7(),
    tenant_id         uuid not null,
    order_id          uuid not null,
    source_id         text not null,
    -- No foreign key to variant: an order can arrive before its product, and outlive it.
    source_variant_id text,
    sku               text,
    title             text not null,
    quantity          numeric not null,
    unit_price        numeric not null,
    currency          text not null check (currency ~ '^[A-Z]{3}$'),
    source_updated_at timestamptz not null,

    foreign key (tenant_id, order_id) references shop_order (tenant_id, id),
    unique (tenant_id, order_id, source_id)
);

alter table order_line enable row level security;
alter table order_line force row level security;
create policy tenant_isolation on order_line
    using (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid)
    with check (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid);
-- The only table with DELETE: the lines of an order are replaced as a set.
grant select, insert, update, delete on order_line to connector_app;


create table inventory_level (
    id                 uuid primary key default uuidv7(),
    tenant_id          uuid not null,
    shop_id            uuid not null,
    -- No foreign key to variant, for the same reason as in order_line.
    source_item_id     text not null,
    source_location_id text not null,
    -- Null means that the shop does not track this item. It does not mean zero.
    available          numeric,
    source_updated_at  timestamptz not null,
    fetched_at         timestamptz not null,
    gone_at            timestamptz,

    foreign key (tenant_id, shop_id) references shop (tenant_id, id),
    unique (tenant_id, shop_id, source_item_id, source_location_id)
);

alter table inventory_level enable row level security;
alter table inventory_level force row level security;
create policy tenant_isolation on inventory_level
    using (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid)
    with check (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid);
grant select, insert, update on inventory_level to connector_app;
