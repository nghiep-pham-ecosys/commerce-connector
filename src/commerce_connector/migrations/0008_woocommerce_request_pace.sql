-- The pace of the requests to a WooCommerce shop, shared by all processes (ADR 0004).
-- The policies and the keys follow the rules at the top of 0001_tenant_tables.sql.

create table request_pace (
    id        uuid primary key default uuidv7(),
    tenant_id uuid not null,
    shop_id   uuid not null,
    -- No process sends a request to this shop before this time. It holds no state of a request, so a process
    -- that dies leaves nothing behind.
    next_at   timestamptz not null,

    foreign key (tenant_id, shop_id) references shop (tenant_id, id),
    unique (tenant_id, shop_id)
);

alter table request_pace enable row level security;
alter table request_pace force row level security;
create policy tenant_isolation on request_pace
    using (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid)
    with check (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid);
grant select, insert, update on request_pace to connector_app;
