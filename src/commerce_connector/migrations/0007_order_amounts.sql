-- The parts of an order's total, so that the choice of `total` can change without a new read
-- (docs/data-model.md, "Which total"). Null means that the platform has no such value.
alter table shop_order
    add column total_original numeric,  -- when the order was placed
    add column total_current  numeric,  -- after edits and returns
    add column total_refunded numeric;  -- the money that went back, zero or more

alter table order_line
    -- Units that are left after edits and returns.
    add column quantity_current numeric,
    -- A line of WooCommerce can have an amount and no units. It has no unit price, and none is made up.
    alter column unit_price drop not null;
