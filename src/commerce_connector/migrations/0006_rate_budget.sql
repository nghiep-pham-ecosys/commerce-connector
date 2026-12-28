-- The cost budget of a Shopify shop, shared by all processes (ADR 0003).
-- The policies and the keys follow the rules at the top of 0001_tenant_tables.sql.

-- What we know about the bucket of the platform. `available` never counts more points than the platform has,
-- as long as every request to the shop goes through this table.
create table rate_budget (
    id                 uuid primary key default uuidv7(),
    tenant_id          uuid not null,
    shop_id            uuid not null,
    -- The points at `measured_at`, without the cost of the requests in rate_reservation. It can be below zero.
    available          numeric not null,
    maximum            numeric not null check (maximum > 0),
    restore_per_second numeric not null check (restore_per_second > 0),
    measured_at        timestamptz not null default clock_timestamp(),
    -- All points that were ever counted as used. A reservation notes this number. The difference says what
    -- other requests used since then.
    spent              numeric not null default 0 check (spent >= 0),

    foreign key (tenant_id, shop_id) references shop (tenant_id, id),
    unique (tenant_id, shop_id)
);

alter table rate_budget enable row level security;
alter table rate_budget force row level security;
create policy tenant_isolation on rate_budget
    using (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid)
    with check (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid);
grant select, insert, update on rate_budget to connector_app;


-- One row per request that may be on its way. If the process dies, nobody removes the row, and after
-- `expires_at` its cost counts as used.
create table rate_reservation (
    id           uuid primary key default uuidv7(),
    tenant_id    uuid not null,
    shop_id      uuid not null,
    cost         numeric not null check (cost >= 0),
    spent_before numeric not null,
    expires_at   timestamptz not null,

    foreign key (tenant_id, shop_id) references rate_budget (tenant_id, shop_id)
);

create index rate_reservation_shop on rate_reservation (tenant_id, shop_id);
alter table rate_reservation enable row level security;
alter table rate_reservation force row level security;
create policy tenant_isolation on rate_reservation
    using (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid)
    with check (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid);
grant select, insert, update, delete on rate_reservation to connector_app;


-- The requested cost of each query, as the platform last reported it. Without a row, a query counts with the
-- highest cost that the platform allows. A changed query gets a new key.
create table query_cost (
    id        uuid primary key default uuidv7(),
    tenant_id uuid not null,
    shop_id   uuid not null,
    query_key text not null,
    requested numeric not null check (requested >= 0),

    foreign key (tenant_id, shop_id) references shop (tenant_id, id),
    unique (tenant_id, shop_id, query_key)
);

alter table query_cost enable row level security;
alter table query_cost force row level security;
create policy tenant_isolation on query_cost
    using (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid)
    with check (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid);
grant select, insert, update on query_cost to connector_app;
