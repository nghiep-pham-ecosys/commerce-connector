-- What the worker did with an event (ADR 0002, section 3).

alter table raw_event
    -- How often the event waited for the platform's limit without losing a try. After a set number of
    -- free waits a throttled event uses up tries, so it cannot go round for ever.
    add column waits integer not null default 0 check (waits >= 0),
    -- Set when the event is done. An empty read that proves nothing is "not_visible": the row is kept.
    add column outcome text
        check (outcome in ('applied', 'applied_partly', 'older', 'gone', 'not_visible')),
    add check (outcome is null or status = 'done');

-- For the question "is another event of this resource being read right now?". Few events are claimed at
-- one time, so the index stays tiny.
create index raw_event_claimed on raw_event (tenant_id, shop_id, source_id) where status = 'claimed';
