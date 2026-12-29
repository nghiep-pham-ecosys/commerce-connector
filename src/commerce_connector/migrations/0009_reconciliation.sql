-- The comparison of a shop with its copy (ADR 0002, section 4).
-- The policies and the keys follow the rules at the top of 0001_tenant_tables.sql, the function those of
-- 0002_router_functions.sql.

-- How far the change read of one resource has come.
create table sync_cursor (
    id                 uuid primary key default uuidv7(),
    tenant_id          uuid not null,
    shop_id            uuid not null,
    resource           text not null check (resource in ('order', 'product')),
    -- The clock of the platform, never ours. Null: the shop has shown no object yet.
    newest_source_time timestamptz,
    -- The first load goes back in time, slice by slice. All that is younger than this is loaded.
    loaded_back_to     timestamptz,
    -- When the first load was complete. Null until then.
    completed_at       timestamptz,

    foreign key (tenant_id, shop_id) references shop (tenant_id, id),
    unique (tenant_id, shop_id, resource)
);

alter table sync_cursor enable row level security;
alter table sync_cursor force row level security;
create policy tenant_isolation on sync_cursor
    using (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid)
    with check (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid);
grant select, insert, update on sync_cursor to connector_app;


-- One comparison and its counts. A run without finished_at is on its way, or its process died. Such a row blocks
-- nothing: only the advisory lock of a run says that it is alive.
create table reconciliation_run (
    id          uuid primary key default uuidv7(),
    tenant_id   uuid not null,
    shop_id     uuid not null,
    kind        text not null check (kind in ('changes', 'full')),
    started_at  timestamptz not null default clock_timestamp(),
    finished_at timestamptz,
    -- Why the run is not complete. Null, together with finished_at: it is.
    error_class text,
    compared    integer not null default 0 check (compared >= 0),    -- objects that the shop showed
    loaded      integer not null default 0 check (loaded >= 0),      -- stored by the first load
    repaired    integer not null default 0 check (repaired >= 0),    -- differences that are gone now
    marked_gone integer not null default 0 check (marked_gone >= 0), -- rows marked as gone, variants and levels too
    remaining   integer not null default 0 check (remaining >= 0),   -- differences that are still there
    not_visible integer not null default 0 check (not_visible >= 0), -- orders that the platform no longer shows

    foreign key (tenant_id, shop_id) references shop (tenant_id, id),
    -- The target of the foreign key in reconciliation_finding.
    unique (tenant_id, id),
    check (error_class is null or finished_at is not null)
);

create index reconciliation_run_newest on reconciliation_run (tenant_id, shop_id, kind, started_at desc);

alter table reconciliation_run enable row level security;
alter table reconciliation_run force row level security;
create policy tenant_isolation on reconciliation_run
    using (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid)
    with check (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid);
grant select, insert, update on reconciliation_run to connector_app;


-- One difference, or one thing that a person has to look at. Ids and classes only, no data of the shop.
create table reconciliation_finding (
    id               uuid primary key default uuidv7(),
    tenant_id        uuid not null,
    run_id           uuid not null,
    resource         text not null check (resource in ('order', 'product', 'stock', 'webhook')),
    -- Null: the finding is about all objects of the resource. For a webhook it is the topic.
    source_id        text,
    difference_class text not null,
    action           text not null check (action in ('added', 'replaced', 'marked_gone', 'none')),
    -- Did the intake get an event about this change? Null: the question does not apply.
    event_seen       boolean,

    foreign key (tenant_id, run_id) references reconciliation_run (tenant_id, id)
);

create index reconciliation_finding_run on reconciliation_finding (tenant_id, run_id);
-- The history of one object: did earlier runs fail to read it?
create index reconciliation_finding_source on reconciliation_finding (tenant_id, source_id);

alter table reconciliation_finding enable row level security;
alter table reconciliation_finding force row level security;
create policy tenant_isolation on reconciliation_finding
    using (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid)
    with check (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid);
grant select, insert, update on reconciliation_finding to connector_app;


-- These two are built while the table is locked for writes, so the intake waits (README, "Quick start").
-- For two questions about one shop: did an event come for this object, and did any event come since a moment?
create index raw_event_source on raw_event (tenant_id, shop_id, source_id);
create index raw_event_received on raw_event (tenant_id, shop_id, received_at);


-- For the job: the shops whose last complete run of this kind started at least p_every ago. After a run that
-- failed, the shop waits p_retry. A run without an end does not count, so a crash delays nothing. The shop whose
-- last try is the oldest comes first.
create function shops_due(p_kind text, p_every interval, p_retry interval)
returns table (tenant_id uuid, shop_id uuid)
language plpgsql stable security definer
set search_path = pg_catalog, public, pg_temp
as $$
#variable_conflict use_column
declare
    v_now timestamptz := clock_timestamp();
begin
    -- A null or a wrong kind would make the list look empty, or full.
    if p_kind is null or p_kind not in ('changes', 'full')
        or p_every is null or p_every <= interval '0' or p_retry is null or p_retry < interval '0'
    then
        raise exception 'shops_due needs a kind, a positive interval and a wait'
            using errcode = 'invalid_parameter_value';
    end if;
    return query
        select s.tenant_id, s.id
        from public.shop s
        left join lateral (
            select r.started_at from public.reconciliation_run r
            where r.tenant_id = s.tenant_id and r.shop_id = s.id and r.kind = p_kind
              and r.finished_at is not null and r.error_class is null
            order by r.started_at desc limit 1
        ) complete on true
        left join lateral (
            select r.finished_at, r.error_class from public.reconciliation_run r
            where r.tenant_id = s.tenant_id and r.shop_id = s.id and r.kind = p_kind and r.finished_at is not null
            order by r.started_at desc limit 1
        ) ended on true
        left join lateral (
            select r.started_at from public.reconciliation_run r
            where r.tenant_id = s.tenant_id and r.shop_id = s.id and r.kind = p_kind
            order by r.started_at desc limit 1
        ) tried on true
        where s.status = 'active'
          and (complete.started_at is null or complete.started_at <= v_now - p_every)
          and (ended.error_class is null or ended.finished_at <= v_now - p_retry)
        order by tried.started_at nulls first, s.id;
end;
$$;

grant select on reconciliation_run to connector_router;
revoke all on function shops_due(text, interval, interval) from public;
grant execute on function shops_due(text, interval, interval) to connector_app;
grant create on schema public to connector_router;
alter function shops_due(text, interval, interval) owner to connector_router;
revoke create on schema public from connector_router;
