-- The order of reads, and what the worker did with an event (ADR 0002, section 3).

-- Every read of a platform takes one number before it starts. A higher number means a later start. The
-- clock of the server cannot say that, because it can step back.
-- Without a cache: each session would keep numbers of its own, and they would no longer follow the time.
create sequence read_number_seq as bigint cache 1;
-- USAGE allows nextval() only. Nobody but the owner can set the sequence back.
grant usage on sequence read_number_seq to connector_app;

-- Rows that exist already get 0, so every new read counts as later. An UPDATE could not do this: the
-- forced policies hide all rows from a migration. The default is dropped again, so that a writer that
-- forgets the number fails.
alter table product         add column read_number bigint not null default 0;
alter table variant         add column read_number bigint not null default 0;
alter table shop_order      add column read_number bigint not null default 0;
alter table inventory_level add column read_number bigint not null default 0;
alter table product         alter column read_number drop default;
alter table variant         alter column read_number drop default;
alter table shop_order      alter column read_number drop default;
alter table inventory_level alter column read_number drop default;

alter table raw_event
    -- The number of the newest read for this event. Null until the first one.
    add column read_number bigint,
    -- How often the event waited for the platform's limit without losing a try. After a set number of
    -- free waits a throttled event uses up tries, so it cannot go round for ever.
    add column waits integer not null default 0 check (waits >= 0),
    -- Set when the event is done. An empty read that proves nothing is "not_visible": the row is kept.
    add column outcome text
        check (outcome in ('applied', 'applied_partly', 'older', 'gone', 'not_visible')),
    -- A dead event that no worker has written to its log yet: the claim itself closed it.
    add column dead_logged boolean not null default false,
    add check (outcome is null or status = 'done');

-- For the question "is another event of this resource being read right now?". Few events are claimed at
-- one time, so the index stays tiny.
create index raw_event_claimed on raw_event (tenant_id, shop_id, source_id) where status = 'claimed';
-- For the function below. Almost always empty.
create index raw_event_unlogged_dead on raw_event (id) where status = 'dead' and not dead_logged;


-- For the worker: dead events that nobody has logged. claim_event closes an event whose last worker never
-- reported back, and returns nothing about it. Each event is returned once. The rules of 0002 apply.
create function take_unlogged_dead()
returns table (event_id uuid, tenant_id uuid, shop_id uuid)
language sql volatile security definer
set search_path = pg_catalog, public, pg_temp
as $$
    update public.raw_event e
    set dead_logged = true
    where e.id = any (array(
        select d.id from public.raw_event d
        where d.status = 'dead' and not d.dead_logged
        order by d.id
        limit 1000
        for update skip locked
    ))
    returning e.id, e.tenant_id, e.shop_id;
$$;

revoke all on function take_unlogged_dead() from public;
grant execute on function take_unlogged_dead() to connector_app;
grant create on schema public to connector_router;
alter function take_unlogged_dead() owner to connector_router;
revoke create on schema public from connector_router;
