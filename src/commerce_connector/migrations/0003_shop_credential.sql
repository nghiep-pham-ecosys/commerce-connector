-- Encrypted secrets of a shop (ADR 0001, section 5). This table starts with the webhook secrets of
-- WooCommerce. The tokens come with issue #5, which adds its own kinds.
-- The policy and the keys follow the rules at the top of 0001_tenant_tables.sql.

create table shop_credential (
    id         uuid primary key default uuidv7(),
    tenant_id  uuid not null,
    shop_id    uuid not null,
    -- During a rotation the old secret stays valid under the second kind.
    kind       text not null check (kind in ('webhook_secret', 'webhook_secret_previous')),
    -- Encrypted by the application. The text inside also holds the tenant id and the shop id.
    ciphertext bytea not null,
    -- Which key encrypted it: a short id, never the key.
    key_id     text not null,
    -- Null means that it does not expire. An expired secret is no longer accepted.
    expires_at timestamptz,

    foreign key (tenant_id, shop_id) references shop (tenant_id, id),
    unique (tenant_id, shop_id, kind)
);

alter table shop_credential enable row level security;
alter table shop_credential force row level security;
create policy tenant_isolation on shop_credential
    using (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid)
    with check (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid);
grant select, insert, update on shop_credential to connector_app;
