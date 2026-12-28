-- Tokens of a shop, and how the shop was authorised (ADR 0001, sections 4 and 5).

-- 'shopify_token' holds an access token and, if the grant gives one, its refresh token. They are one
-- encrypted text in one row, so a new pair can only be saved as a whole.
-- 'woocommerce_key' holds the consumer key and the consumer secret in the same way.
-- expires_at is the end of the access token. Null means that it does not expire.
alter table shop_credential drop constraint shop_credential_kind_check;
alter table shop_credential add constraint shop_credential_kind_check
    check (kind in ('webhook_secret', 'webhook_secret_previous', 'shopify_token', 'woocommerce_key'));

alter table shop
    -- How a new token is made. Null until the shop is connected. It is needed before the first token, when
    -- there is no row in shop_credential.
    add column access_grant text
        check (access_grant in ('client_credentials', 'authorization_code', 'key_pair')),
    -- Goes up when a person authorises the shop, not when a token is refreshed. The worker notes it before
    -- a read. If it has changed when the read is refused, the refusal is about an earlier authorisation and
    -- must not stop the shop.
    add column authorization_number integer not null default 0,
    add check (access_grant is null or (platform = 'woocommerce') = (access_grant = 'key_pair'));
