"""The REST API of WooCommerce shops, on this machine, over real TLS with a certificate made at run time.

It copies what the source of release 11.4.1 does, also where that is surprising:

  * An unknown key is no error of its own: the request goes on without a user. So a product that does not exist gives
    "invalid ID" even without a valid key, while an order needs the right to read first.
  * An order or product that the shop cannot load gives "invalid ID" too, and a list counts it but does not show it.
  * A page behind the end of a list says that the total is 0.
  * `_fields` works for the first level only, and `_links` comes in any case.
  * A creation time without `dates_are_gmt` is compared with `post_date`, which is the local time and which every
    product has, also a draft (`date_created` here, made from the GMT time if a test does not set it).

All keys start with a marker, so that a test can search for them in logs.
https://github.com/woocommerce/woocommerce/tree/11.4.1/plugins/woocommerce/includes/rest-api/Controllers
"""

import base64
import json
import re
import secrets
import socket
import ssl
import tempfile
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, tzinfo
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from commerce_connector.platform_http import PlatformHttp
from commerce_connector.secret_box import Secret
from fake_shopify import http_client
from leaks import MARK
from woocommerce_data import PERSON

JSON = {"Content_Type": "application/json; charset=UTF-8"}


def _write_certificate(folder: Path) -> None:
    key, now = ec.generate_private_key(ec.SECP256R1()), datetime.now(UTC)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "shops")])
    certificate = (
        x509.CertificateBuilder(name, name, key.public_key(), x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("*.example.com")]), critical=False)
        .sign(key, hashes.SHA256())
    )
    (folder / "shops.pem").write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    # The name must not end in .pem or .key: it is no key of anybody.
    (folder / "shops.private").write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )


@dataclass
class Shop:
    keys: dict[str, tuple[str, str]] = field(default_factory=dict)  # consumer key -> secret, permission
    user_may_read: bool = True
    currency: str = "USD"
    orders: list[dict] = field(default_factory=list)
    products: list[dict] = field(default_factory=list)  # and variations
    webhooks: list[dict] = field(default_factory=list)
    unloadable: set[int] = field(default_factory=set)
    unlisted: set[int] = field(default_factory=set)  # found by id, but counted and not shown in a list
    # Set: products and orders are in the posts table, which is sorted by the local time.
    zone: tzinfo | None = None
    ignores: set[str] = field(default_factory=set)  # parameters that this shop does not obey


@dataclass
class Asked:
    """One request, as it came in."""

    shop: str
    path: str  # without the prefix of the API
    query: dict[str, str]
    line: str  # the whole address
    authorization: str


class Refusal(Exception):
    def __init__(self, status: int, code: str) -> None:
        super().__init__(code)
        self.status, self.code = status, code


class FakeWooCommerce:
    def __init__(self) -> None:
        self.shops: dict[str, Shop] = {}
        self.asked: list[Asked] = []
        self.hold: Callable[[Asked], object] = lambda asked: None  # called in every request; the answer waits for it
        # One entry per request, first in first out: None, a status (a JSON error of a plugin), "lost" (no answer),
        # (status, body, headers), or a function that gets the content and the headers of the good answer.
        self.faults: list[object] = []
        # One entry per request: called after the answer was made, so before the next request.
        self.then: list[Callable[[], object] | None] = []
        self.lock = threading.Lock()
        self._folder = tempfile.TemporaryDirectory()
        folder = Path(self._folder.name)
        _write_certificate(folder)
        self.authority = str(folder / "shops.pem")
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(folder / "shops.pem", folder / "shops.private")
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def setup(self) -> None:
                self.request.settimeout(10)
                self.request = context.wrap_socket(self.request, server_side=True)
                super().setup()

            def finish(self) -> None:
                super().finish()
                self.request.close()

            def do_GET(self) -> None:
                fake.handle(self)

            def log_message(self, *_: object) -> None:
                pass

        class Server(ThreadingHTTPServer):
            daemon_threads = True

            def handle_error(self, *_: object) -> None:
                pass  # a client that goes away is part of the tests

        self.server = Server(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._folder.cleanup()

    def http(self) -> PlatformHttp:
        return http_client(self.port, self.authority)

    def shop(self, name: str) -> Shop:
        return self.shops.setdefault(name, Shop())

    def new_key(self, name: str, permission: str = "read") -> tuple[Secret, Secret]:
        key, secret = f"ck_{MARK}{secrets.token_hex(16)}", f"cs_{MARK}{secrets.token_hex(16)}"
        self.shop(name).keys[key] = (secret, permission)
        return Secret(key), Secret(secret)

    def paths(self) -> list[str]:
        return [asked.path for asked in self.asked]

    def handle(self, handler: BaseHTTPRequestHandler) -> None:
        address, name = urlsplit(handler.path), handler.headers["Host"]
        path = address.path.partition("/wp-json/wc/v3/")[2]
        asked = Asked(name, path, dict(parse_qsl(address.query)), handler.path, handler.headers["Authorization"] or "")
        with self.lock:
            self.asked.append(asked)
            fault = self.faults.pop(0) if self.faults else None
            then = self.then.pop(0) if self.then else None
        self.hold(asked)
        headers = dict(JSON)
        if isinstance(fault, int):
            status, content = fault, _error(fault, "some_plugin_error", asked)
        elif isinstance(fault, tuple):
            status, content, headers = fault
        else:
            with self.lock:
                try:
                    status, (content, total) = 200, self.answer(self.shop(name), asked)
                    if total is not None:
                        headers["X_WP_Total"] = str(total)
                except Refusal as refusal:
                    status, content = refusal.status, _error(refusal.status, refusal.code, asked)
            if callable(fault):
                content = fault(content, headers) or content
        if then:
            then()
        if fault != "lost":
            body = content if isinstance(content, bytes) else json.dumps(content).encode()
            # Not `send_response`, which would add a second Date to the one of a test.
            handler.send_response_only(status)
            for header, value in ({"Content_Length": len(body)} | headers).items():
                handler.send_header(header.replace("_", "-"), str(value))
            handler.end_headers()
            handler.wfile.write(body)

    def answer(self, shop: Shop, asked: Asked) -> tuple[object, int | None]:
        user = self._user(shop, asked.authorization)
        may_read = user and shop.user_may_read
        path, query = asked.path, asked.query
        refused = Refusal(403 if user else 401, "woocommerce_rest_cannot_view")
        if path == "data/currencies/current":
            if not may_read:
                raise refused
            return self._shown({"code": shop.currency, "name": PERSON, "symbol": "$"}, query), None
        if path == "webhooks":
            if not may_read:
                raise refused
            start, size = int(query["offset"]), int(query["per_page"])
            return [self._shown(row, query) for row in shop.webhooks[start : start + size]], len(shop.webhooks)
        if found := re.fullmatch(r"(orders|products)/([0-9]+)", path):
            kind, number = found[1], int(found[2])
            item = next((item for item in getattr(shop, kind) if item["id"] == number), None)
            if item is None or number in shop.unloadable:
                if kind == "orders" and not may_read:
                    raise refused
                raise Refusal(404, f"woocommerce_rest_{'shop_order' if kind == 'orders' else 'product'}_invalid_id")
            if not may_read:
                raise refused
            return self._shown(item, query), None
        if found := re.fullmatch(r"orders|products(?:/([0-9]+)/variations)?", path):
            if not may_read:
                raise refused
            rows = getattr(shop, path.partition("/")[0])
            if path != "orders":
                parent = int(found[1]) if found[1] else 0
                rows = [row for row in rows if row["parent_id"] == parent]
            return self._page(shop, rows, query)
        raise Refusal(404, "rest_no_route")

    @staticmethod
    def _user(shop: Shop, authorization: str) -> bool:
        kind, _, packed = authorization.partition(" ")
        key, _, secret = base64.b64decode(packed).decode().partition(":") if kind == "Basic" else ("", "", "")
        if key not in shop.keys:
            return False
        right, permission = shop.keys[key]
        if secret != right or "read" not in permission:
            raise Refusal(401, "woocommerce_rest_authentication_error")
        return True

    def _page(self, shop: Shop, rows: list[dict], query: dict[str, str]) -> tuple[list, int]:
        query = {name: value for name, value in query.items() if name not in shop.ignores}
        rows = [row for row in rows if row["status"] != "trash"]
        if "include" in query:
            rows = [row for row in rows if row["id"] == int(query["include"])]
        for row in rows:
            for name in ("date_created", "date_modified"):
                if not row[f"{name}_gmt"].startswith("0000"):
                    moment = datetime.fromisoformat(row[f"{name}_gmt"]).replace(tzinfo=UTC)
                    row[name] = moment.astimezone(shop.zone or UTC).strftime("%Y-%m-%dT%H:%M:%S")
                else:
                    row.setdefault(name, row[f"{name}_gmt"])
        # Both limits are exclusive, and without this parameter they are in the time of the shop.
        gmt = "_gmt" if query.get("dates_are_gmt") == "true" else ""
        for name, column in (("", f"date_created{gmt}"), ("modified_", f"date_modified{gmt}")):
            for limit in ("after", "before"):
                if moment := query.get(name + limit):
                    if not re.fullmatch(r"[-0-9]{10}T[:0-9]{8}", moment):
                        raise Refusal(400, "rest_invalid_param")
                    rows = [
                        row for row in rows if (row[column] > moment if limit == "after" else row[column] < moment)
                    ]
        modified = "date_modified" if shop.zone else "date_modified_gmt"
        columns = {"id": "id", "modified": modified, "date": "date_created_gmt"}
        column = columns[query.get("orderby", "date")]
        rows.sort(key=lambda row: (row[column], row["id"]), reverse=query.get("order", "desc") == "desc")
        size = int(query.get("per_page", 10))
        if not 1 <= size <= 100:
            raise Refusal(400, "rest_invalid_param")
        start = int(query.get("offset", (int(query.get("page", 1)) - 1) * size))
        page = rows[start : start + size]
        shown = [self._shown(row, query) for row in page if row["id"] not in shop.unloadable | shop.unlisted]
        return shown, len(rows) if page else 0

    @classmethod
    def _shown(cls, item: dict, query: dict[str, str]) -> dict:
        wanted = query["_fields"].split(",") if "_fields" in query else list(item)
        shown = json.loads(json.dumps({name: item[name] for name in wanted if name in item}))
        for name in ("date_created_gmt", "date_modified_gmt"):
            if str(shown.get(name)).startswith("0000"):
                shown[name] = None  # a draft that was never published
        cls._round(shown, int(query.get("dp", 2)))
        return shown | {"_links": {"customer": [{"href": "https://shop.example.com/wp-json/wc/v3/customers/77"}]}}

    @classmethod
    def _round(cls, item: dict, decimals: int) -> None:
        """Amounts of an order are text with `dp` decimals. The price of a line stays a number."""
        for name, value in item.items():
            if isinstance(value, list):
                for row in value:
                    if isinstance(row, dict):
                        cls._round(row, decimals)
            elif name in ("total", "subtotal") and not isinstance(value, str):
                item[name] = f"{value:.{decimals}f}"


def _error(status: int, code: str, asked: Asked) -> dict:
    # The message repeats the key, as a talkative plugin could do.
    return {"code": code, "message": f"{MARK} {PERSON} {asked.authorization}", "data": {"status": status}}
