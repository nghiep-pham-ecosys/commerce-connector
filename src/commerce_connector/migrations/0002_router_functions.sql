-- Steps that come before the tenant is known (ADR 0001, section 3).
--
-- These functions run as connector_router, which passes every policy. So they stay few and small:
--   * They return ids only.
--   * search_path is fixed. pg_temp is last, so a temporary table cannot take the place of a real one.
--   * EXECUTE is revoked from PUBLIC in the transaction that creates them. Only connector_app gets it.
--
-- BYPASSRLS gives no table rights. The grants below are all that connector_router has.
-- The function that lists shops due for reconciliation comes with its table (issue #8).

grant usage on schema public to connector_router;
grant select on shop, raw_event to connector_router;
grant update on raw_event to connector_router;
grant update (last_claimed_at) on shop to connector_router;


-- For the intake. It also finds a paused shop: the events of that shop are stored and wait.
create function find_shop(p_platform text, p_shop_key text)
returns table (tenant_id uuid, shop_id uuid)
language sql stable security definer
set search_path = pg_catalog, public, pg_temp
as $$
    select s.tenant_id, s.id
    from public.shop s
    where s.platform = p_platform and s.shop_key = p_shop_key;
$$;


-- For key rotation, which must visit every tenant in turn.
create function list_all_shops()
returns table (tenant_id uuid, shop_id uuid)
language sql stable security definer
set search_path = pg_catalog, public, pg_temp
as $$
    select s.tenant_id, s.id
    from public.shop s
    order by s.tenant_id, s.id;
$$;


-- For the worker: claim one due event (ADR 0002, section 3). Returns one row, or none.
-- The caller commits at once. The claim must be stored before the platform is asked.
-- No row can also mean that a shop still has more events to close than one call may close.
-- Nothing is lost then: the next call goes on from there.
create function claim_event(p_lease interval, p_max_attempts integer)
returns table (event_id uuid, tenant_id uuid, shop_id uuid, claim_token uuid)
language plpgsql volatile security definer
set search_path = pg_catalog, public, pg_temp
as $$
#variable_conflict use_column
declare
    -- How many events one call may close per shop. Each step reads the index from its start again, past
    -- the entries that this same call has just closed, so the time grows with the square of this number.
    c_max_closed constant integer := 100;
    v_closed integer;
    v_shop  record;
    v_event record;
    v_token uuid := gen_random_uuid();
    -- Read once: with a fixed value the index can stop at the first event that is not due yet.
    v_now   timestamptz := clock_timestamp();
begin
    -- A null here would make every comparison below null, and the queue would look empty.
    if p_lease is null or p_lease <= interval '0' or p_max_attempts is null or p_max_attempts < 1 then
        raise exception 'claim_event needs a positive lease and at least one attempt'
            using errcode = 'invalid_parameter_value';
    end if;

    -- The shop that was served longest ago comes first, so a busy shop cannot block the others.
    -- Shops that are not active are skipped: their events wait and lose no try.
    for v_shop in
        select s.tenant_id, s.id
        from public.shop s
        where s.status = 'active'
        order by s.last_claimed_at nulls first, s.id
    loop
        v_closed := 0;
        loop
            -- Due means: waiting and its time has come, or claimed by a worker whose lease has ended.
            -- SKIP LOCKED leaves an event alone that another worker is claiming at this moment.
            select e.id, e.status, e.attempts
            into v_event
            from public.raw_event e
            where e.tenant_id = v_shop.tenant_id
              and e.shop_id = v_shop.id
              and e.status in ('pending', 'claimed')
              and e.next_attempt_at <= v_now
              and (e.status = 'pending' or e.lease_until <= v_now)
            order by e.next_attempt_at, e.id
            limit 1
            for update skip locked;

            exit when not found;

            if v_event.attempts >= p_max_attempts then
                -- Out of tries. A claimed event gets here when its last worker never reported back.
                update public.raw_event e
                set status = 'dead',
                    lease_until = null,
                    claim_token = null,
                    error_class = case
                        when v_event.status = 'claimed' then 'lease_expired'
                        else coalesce(e.error_class, 'out_of_tries')
                    end
                where e.id = v_event.id;
                v_closed := v_closed + 1;
                -- Enough for this shop. Go on to the next one, so that the others are still served.
                exit when v_closed >= c_max_closed;
                continue;
            end if;

            -- The try is counted now, not at the end, so an event that kills the worker runs out of tries too.
            update public.raw_event e
            set status = 'claimed',
                attempts = e.attempts + 1,
                lease_until = v_now + p_lease,
                claim_token = v_token
            where e.id = v_event.id;

            -- If the shop row is locked, another worker is claiming for this shop and sets the same time.
            -- Waiting for it would gain nothing.
            update public.shop s
            set last_claimed_at = v_now
            where s.id = (
                select l.id from public.shop l where l.id = v_shop.id for no key update skip locked
            );

            return query select v_event.id, v_shop.tenant_id, v_shop.id, v_token;
            return;
        end loop;
    end loop;
end;
$$;


revoke all on function find_shop(text, text) from public;
revoke all on function list_all_shops() from public;
revoke all on function claim_event(interval, integer) from public;
grant execute on function find_shop(text, text) to connector_app;
grant execute on function list_all_shops() to connector_app;
grant execute on function claim_event(interval, integer) to connector_app;

-- SECURITY DEFINER means "run as the owner", so the owner must be connector_router. A new owner needs
-- CREATE on the schema at this moment. The right is taken back in the same transaction.
grant create on schema public to connector_router;
alter function find_shop(text, text) owner to connector_router;
alter function list_all_shops() owner to connector_router;
alter function claim_event(interval, integer) owner to connector_router;
revoke create on schema public from connector_router;
