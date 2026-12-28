"""One valid credential per shop, however it is made (ADR 0001, section 4).

A platform client does this:

    credential = provider.get(tenant_id, shop_id)
    ... the platform answers 401 ...
    credential = provider.replace(credential)   # at most one token request
    ... 401 again ...
    provider.replace(credential) raises AccessError, and the shop waits for a new authorisation

Everything that asks for a token runs under one lock per shop, in one transaction: lock, look again, ask,
save. The transaction is open during that one HTTP call. This is safe, because it holds only the advisory
lock and no row until the answer is there, so only callers that need the same lock wait. If the process
stops or loses the lock, it also loses the connection and can save nothing.
"""

import hmac
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

import psycopg

from commerce_connector import credentials, db, shopify_oauth
from commerce_connector.platform_http import PlatformHttp
from commerce_connector.reader import AccessError, ReadError, SetupError, ShopNotActiveError, TemporaryError
from commerce_connector.secret_box import Secret, SecretBox, SecretBoxError
from commerce_connector.shopify_oauth import NewToken, ShopifyApp

CLIENT_CREDENTIALS = "client_credentials"
AUTHORIZATION_CODE = "authorization_code"
KEY_PAIR = "key_pair"

logger = logging.getLogger("commerce_connector.tokens")


@dataclass(frozen=True)
class Settings:
    """Starting values, not measured results. Times are in seconds."""

    total: float = 25  # one call of the provider: the wait for the lock, the token request and the saving
    request: float = 10  # the token request
    save: float = 4  # kept free after the request, to store the answer
    code: float = 5  # an authorization code works once, so it is not sent with less time than this
    connect_timeout: int = 3
    margin: float = 120  # a token that ends earlier than this counts as used up

    def __post_init__(self) -> None:
        if min(self.total, self.request, self.save, self.code, self.connect_timeout) <= 0 or self.margin < 0:
            raise ValueError("every time must be above zero")
        if self.total < self.connect_timeout + self.request + self.save:
            raise ValueError("total must cover connect_timeout + request + save")


@dataclass(frozen=True)
class Credential:
    """What a client needs for its requests. Secrets are masked in every text form."""

    tenant_id: UUID
    shop_id: UUID
    platform: str
    address: str  # https, without a slash at the end
    secret: Secret  # the access token, or the consumer secret
    key: Secret | None = None  # the consumer key, WooCommerce only
    replacement: bool = False  # it came after a refusal, so another refusal is final


@dataclass(frozen=True)
class _Shop:
    platform: str
    base_url: str
    shop_key: str
    status: str
    grant: str | None
    ciphertext: bytes | None
    fresh: bool  # not near its end
    expired: bool
    now: datetime


class TokenProvider:
    def __init__(
        self,
        box: SecretBox,
        app: ShopifyApp | None = None,
        http: PlatformHttp | None = None,
        settings: Settings | None = None,
        dbname: str | None = None,
    ) -> None:
        self.box, self.app, self.dbname = box, app, dbname
        self.http = http or PlatformHttp()
        self.settings = settings or Settings()

    def get(self, tenant_id: UUID, shop_id: UUID, timeout_seconds: float | None = None) -> Credential:
        """A credential that is valid now. Raises a ReadError: AccessError only if a person has to act."""
        return self._credential(tenant_id, shop_id, None, timeout_seconds)

    def replace(self, refused: Credential, timeout_seconds: float | None = None) -> Credential:
        """The platform refused this credential. Gives another one, or raises AccessError and stops the shop."""
        return self._credential(refused.tenant_id, refused.shop_id, refused, timeout_seconds)

    def _credential(
        self, tenant_id: UUID, shop_id: UUID, refused: Credential | None, timeout_seconds: float | None
    ) -> Credential:
        def work(conn: psycopg.Connection, deadline: float) -> Credential | ReadError:
            with db.tenant_transaction(conn, tenant_id):
                shop = self._load(conn, tenant_id, shop_id)
                found = self._usable(tenant_id, shop_id, shop, refused)
            if found:
                return found
            with db.tenant_transaction(conn, tenant_id):
                self._lock(conn, shop_id, deadline)
                # Another caller may have saved a new token while this one waited.
                shop = self._load(conn, tenant_id, shop_id)
                found = self._usable(tenant_id, shop_id, shop, refused)
                if found:
                    return found
                try:
                    return self._new_token(conn, tenant_id, shop_id, shop, refused, deadline)
                except AccessError as error:
                    self._stop(conn, tenant_id, shop_id)
                    # Returned, not raised: an exception would roll the new status back.
                    return error

        return self._run(shop_id, timeout_seconds, work)

    def _new_token(
        self,
        conn: psycopg.Connection,
        tenant_id: UUID,
        shop_id: UUID,
        shop: _Shop,
        refused: Credential | None,
        deadline: float,
    ) -> Credential:
        """Only under the lock."""
        if shop.grant is None:
            raise AccessError("the shop was never connected")
        if shop.grant == KEY_PAIR:
            # A key has no end, so it is missing or refused. Only a person can make another one.
            raise AccessError("the shop refuses its consumer key, or has none")
        stored = self._decrypt(tenant_id, shop_id, shop, "access_token")
        # An expired token is refused in any case, so this says nothing about the authorization.
        if refused and refused.replacement and stored and not shop.expired and _same(stored[0], refused.secret):
            raise AccessError("the shop refuses the new token too")
        until = self._request_deadline(deadline)
        app = self._app()
        if shop.grant == CLIENT_CREDENTIALS:
            token = shopify_oauth.client_token(self.http, app, shop.shop_key, until)
        else:
            pair = self._decrypt(tenant_id, shop_id, shop, "refresh_token")
            if not pair:
                raise AccessError("there is no refresh token")
            # If the answer is lost, or this process stops before the commit, the stored refresh token stays as
            # it is. Shopify accepts it until its successor is used, so the next call repeats this request.
            token = shopify_oauth.refreshed_token(self.http, app, shop.shop_key, pair[0], until)
        self._save(conn, tenant_id, shop_id, shop, token)
        logger.info("shop %s: new token", shop_id)
        return self._shopify_credential(tenant_id, shop_id, shop, token.access_token, refused)

    # --- a person authorises the shop ---

    def authorize_own_store(self, tenant_id: UUID, shop_id: UUID) -> str:
        """Client credentials: app and store are in one organization. Returns the status of the shop."""

        def fetch(shop: _Shop, until: float) -> NewToken:
            return shopify_oauth.client_token(self.http, self._app(), shop.shop_key, until)

        return self._authorize_shopify(tenant_id, shop_id, CLIENT_CREDENTIALS, fetch)

    def authorize_with_code(self, tenant_id: UUID, shop_id: UUID, code: Secret) -> str:
        """The code comes from `shopify_oauth.code_from_callback`. It works once."""

        def fetch(shop: _Shop, until: float) -> NewToken:
            return shopify_oauth.first_token(self.http, self._app(), shop.shop_key, code, until)

        return self._authorize_shopify(tenant_id, shop_id, AUTHORIZATION_CODE, fetch)

    def _authorize_shopify(
        self, tenant_id: UUID, shop_id: UUID, grant: str, fetch: Callable[[_Shop, float], NewToken]
    ) -> str:
        def work(conn: psycopg.Connection, deadline: float) -> str | ReadError:
            with db.tenant_transaction(conn, tenant_id):
                self._lock(conn, shop_id, deadline)
                shop = self._load(conn, tenant_id, shop_id, any_status=True)
                if shop.platform != "shopify":
                    raise SetupError("this is not a Shopify shop")
                if grant == AUTHORIZATION_CODE and self._time_for_request(deadline) < min(
                    self.settings.code, self.settings.request
                ):
                    raise TemporaryError("too little time was left to send the authorization code; try again")
                token = fetch(shop, self._request_deadline(deadline))
                missing = shopify_oauth.missing_scopes(token.scopes)
                if missing:
                    if grant == AUTHORIZATION_CODE:
                        # The new token has retired the stored one, and it is of no use itself.
                        self._stop(conn, tenant_id, shop_id)
                    return SetupError(f"the shop did not grant: {', '.join(missing)}")
                self._save(conn, tenant_id, shop_id, shop, token)
                return self._activate(conn, tenant_id, shop_id, grant, token)

        return self._run(shop_id, None, work)

    def authorize_woocommerce(
        self, tenant_id: UUID, shop_id: UUID, key: Secret, secret: Secret, webhook_secret: Secret | None = None
    ) -> str:
        """Store a key pair, and the webhook secret if there is one. The shop is not asked."""

        def work(conn: psycopg.Connection, deadline: float) -> str:
            with db.tenant_transaction(conn, tenant_id):
                self._lock(conn, shop_id, deadline)
                if self._load(conn, tenant_id, shop_id, any_status=True).platform != "woocommerce":
                    raise SetupError("this is not a WooCommerce shop")
                pair = credentials.pack({"consumer_key": key, "consumer_secret": secret})
                credentials.store(conn, self.box, tenant_id, shop_id, credentials.WOOCOMMERCE_KEY, pair)
                if webhook_secret:
                    credentials.store_webhook_secret(conn, self.box, tenant_id, shop_id, webhook_secret)
                return self._activate(conn, tenant_id, shop_id, KEY_PAIR, None)

        return self._run(shop_id, None, work)

    @staticmethod
    def _activate(
        conn: psycopg.Connection, tenant_id: UUID, shop_id: UUID, grant: str, token: NewToken | None
    ) -> str:
        """The way back from authorize_again. A shop that was paused by hand stays paused."""
        all_orders = token is not None and shopify_oauth.ALL_ORDERS_SCOPE in token.scopes
        return conn.execute(
            """
            update shop
            set access_grant = %s, authorization_number = authorization_number + 1,
                status = case when status = 'paused' then status else 'active' end,
                order_window_days = case when %s then null else order_window_days end
            where tenant_id = %s and id = %s
            returning status
            """,
            (grant, all_orders, tenant_id, shop_id),
        ).fetchone()[0]

    # --- steps ---

    def _run[T](
        self, shop_id: UUID, timeout_seconds: float | None, work: Callable[[psycopg.Connection, float], T | ReadError]
    ) -> T:
        seconds = self.settings.total if timeout_seconds is None else timeout_seconds
        deadline = time.monotonic() + seconds
        idle = self.settings.request + self.settings.save
        try:
            with db.connect(
                db.APP_ROLE,
                self.dbname,
                connect_timeout=self.settings.connect_timeout,
                statement_timeout_ms=max(1, int(seconds * 1000)),
                idle_in_transaction_timeout_ms=int(idle * 1000),
                deadline_seconds=seconds,
            ) as conn:
                result = work(conn, deadline)
        except psycopg.errors.LockNotAvailable:
            raise TemporaryError("another process holds the credentials of this shop") from None
        except psycopg.Error as error:
            # The message can hold values of a row.
            logger.warning("shop %s: database error %s (%s)", shop_id, type(error).__name__, error.sqlstate)
            raise TemporaryError("the database failed") from None
        if isinstance(result, ReadError):
            raise result
        return result

    def _lock(self, conn: psycopg.Connection, shop_id: UUID, deadline: float) -> None:
        wait = deadline - self.settings.save - time.monotonic()
        if wait <= 0:
            raise TemporaryError("no time is left")
        conn.execute("select set_config('lock_timeout', %s, true)", (str(max(1, int(wait * 1000))),))
        credentials.lock(conn, shop_id)

    def _request_deadline(self, deadline: float) -> float:
        """Never so late that the answer could not be saved."""
        seconds = self._time_for_request(deadline)
        if seconds <= 0:
            raise TemporaryError("no time is left for a token request")
        return time.monotonic() + seconds

    def _time_for_request(self, deadline: float) -> float:
        return min(self.settings.request, deadline - self.settings.save - time.monotonic())

    def _app(self) -> ShopifyApp:
        if self.app is None:
            raise SetupError("the client id and the client secret of the Shopify app are not set")
        return self.app

    def _load(self, conn: psycopg.Connection, tenant_id: UUID, shop_id: UUID, any_status: bool = False) -> _Shop:
        # now() would be the start of the transaction, which is before the wait for the lock.
        row = conn.execute(
            """
            select s.platform, s.base_url, s.shop_key, s.status, s.access_grant, c.ciphertext,
                   c.id is not null
                       and (c.expires_at is null or c.expires_at > clock_timestamp() + make_interval(secs => %s)),
                   coalesce(c.expires_at <= clock_timestamp(), false),
                   clock_timestamp()
            from shop s
            left join shop_credential c on c.tenant_id = s.tenant_id and c.shop_id = s.id
                and c.kind = case s.platform when 'shopify' then %s else %s end
            where s.tenant_id = %s and s.id = %s
            """,
            (self.settings.margin, credentials.SHOPIFY_TOKEN, credentials.WOOCOMMERCE_KEY, tenant_id, shop_id),
        ).fetchone()
        if row is None:
            raise SetupError("this tenant has no such shop")
        shop = _Shop(*row)
        if not any_status:
            if shop.status == "authorize_again":
                raise AccessError("the shop must be authorised again")
            if shop.status != "active":
                raise ShopNotActiveError("the shop is paused")
        return shop

    def _usable(self, tenant_id: UUID, shop_id: UUID, shop: _Shop, refused: Credential | None) -> Credential | None:
        """The stored credential, unless it is missing, used up or the refused one."""
        if shop.grant is None or not shop.fresh:
            return None
        if shop.platform == "shopify":
            token = self._decrypt(tenant_id, shop_id, shop, "access_token")[0]
            if refused and _same(token, refused.secret):
                return None
            return self._shopify_credential(tenant_id, shop_id, shop, token, refused)
        key, secret = self._decrypt(tenant_id, shop_id, shop, "consumer_key", "consumer_secret")
        if refused and _same(secret, refused.secret) and refused.key and _same(key, refused.key):
            return None
        if not shop.base_url.startswith("https://"):
            raise SetupError("the shop address is not https")
        return Credential(tenant_id, shop_id, shop.platform, shop.base_url, secret, key, refused is not None)

    @staticmethod
    def _shopify_credential(
        tenant_id: UUID, shop_id: UUID, shop: _Shop, token: Secret, refused: Credential | None
    ) -> Credential:
        # Built from the checked name, not from base_url, so that a token goes to Shopify only.
        address = f"https://{shopify_oauth.check_domain(shop.shop_key)}"
        return Credential(tenant_id, shop_id, shop.platform, address, token, None, refused is not None)

    def _decrypt(self, tenant_id: UUID, shop_id: UUID, shop: _Shop, *names: str) -> list[Secret]:
        """Empty if nothing is stored, or if the stored secret has no part with this name."""
        if shop.ciphertext is None:
            return []
        try:
            kind = credentials.SHOPIFY_TOKEN if shop.platform == "shopify" else credentials.WOOCOMMERCE_KEY
            packed = self.box.decrypt(shop.ciphertext, tenant_id, shop_id, kind)
        except SecretBoxError as error:
            # Either our key list is wrong, which is no fault of the shop, or the row was changed. No new token
            # is requested, because that would hide it.
            logger.error("shop %s: the stored credential cannot be used: %s", shop_id, error)
            raise SetupError("the stored credential cannot be decrypted for this shop") from None
        parts = credentials.unpack(packed, *names)
        if parts is None:
            logger.error("shop %s: the stored credential does not have the expected parts", shop_id)
            raise SetupError("the stored credential does not have the expected parts")
        return parts

    def _save(self, conn: psycopg.Connection, tenant_id: UUID, shop_id: UUID, shop: _Shop, token: NewToken) -> None:
        """The whole pair in one row. The life counts from before the request, so the end is never too late."""
        packed = credentials.pack({"access_token": token.access_token, "refresh_token": token.refresh_token})
        ends = shop.now + timedelta(seconds=token.expires_in)
        credentials.store(conn, self.box, tenant_id, shop_id, credentials.SHOPIFY_TOKEN, packed, ends)
        if shopify_oauth.ALL_ORDERS_SCOPE not in token.scopes:
            # Also after a refresh: the scope may be gone by now, and without a window an old order that can no
            # longer be read would be marked as gone (ADR 0002, section 3).
            conn.execute(
                """
                update shop set order_window_days = %(days)s
                where tenant_id = %(tenant)s and id = %(shop)s
                  and (order_window_days is null or order_window_days > %(days)s)
                """,
                {"days": shopify_oauth.DEFAULT_ORDER_WINDOW_DAYS, "tenant": tenant_id, "shop": shop_id},
            )

    @staticmethod
    def _stop(conn: psycopg.Connection, tenant_id: UUID, shop_id: UUID) -> None:
        """Only under the lock, so a new authorisation cannot come between the refusal and this status."""
        changed = conn.execute(
            "update shop set status = 'authorize_again' where tenant_id = %s and id = %s and status = 'active'",
            (tenant_id, shop_id),
        ).rowcount
        if changed:
            logger.error("shop %s: the authorization is no longer valid, the shop must be authorised again", shop_id)


def _same(one: Secret, other: Secret) -> bool:
    return hmac.compare_digest(one.reveal().encode(), other.reveal().encode())
