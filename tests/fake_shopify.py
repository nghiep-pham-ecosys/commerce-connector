"""The token endpoint and the GraphQL endpoint of a Shopify, on this machine, over real TLS with a certificate made
at run time.

It keeps the documented rules of rotation: an old refresh token gives the same new pair again until the new
refresh token is used or a new token is acquired. All tokens start with a marker, so that a test can search
for them in logs.
https://shopify.dev/docs/apps/build/authentication-authorization/access-tokens#token-refresh

The GraphQL endpoint has one bucket of points per shop, on its own clock. It reserves the requested cost, runs the
query, and gives the unused part back.
https://shopify.dev/docs/apps/build/apis/graphql-admin/rate-limits

A list is filtered and sorted anew for each page, and a cursor is a position in that order. So an object that moves in
front of the cursor is not received.
https://shopify.dev/docs/api/usage/pagination-graphql#read-every-node-in-a-list
"""

import json
import re
import secrets
import socket
import ssl
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from commerce_connector.platform_http import PlatformHttp
from commerce_connector.secret_box import Secret
from commerce_connector.shopify_oauth import ShopifyApp
from graphql_text import highest_cost, parse, select
from leaks import MARK

SCOPES = "read_orders,read_products,read_inventory"


def http_client(port: int, authority: str) -> PlatformHttp:
    """The real client. Only the address behind every name is replaced."""

    def dial(host: str, _port: int, deadline: float) -> socket.socket:
        return socket.create_connection(("127.0.0.1", port), max(0.01, deadline - time.monotonic()))

    return PlatformHttp(ssl.create_default_context(cafile=authority), dial)


def _write_certificates(folder: Path) -> None:
    def name(text: str) -> x509.Name:
        return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, text)])

    now = datetime.now(UTC)
    keys = {}
    for part in ("authority", "server"):
        keys[part] = ec.generate_private_key(ec.SECP256R1())
        builder = (
            x509.CertificateBuilder()
            .subject_name(name(part))
            .issuer_name(name("authority"))
            .public_key(keys[part].public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(days=1))
            .not_valid_after(now + timedelta(days=1))
            .add_extension(x509.BasicConstraints(ca=part == "authority", path_length=None), critical=True)
        )
        if part == "authority":
            identifier = x509.SubjectKeyIdentifier.from_public_key(keys[part].public_key())
            builder = builder.add_extension(identifier, critical=False)
        else:
            names = x509.SubjectAlternativeName([x509.DNSName("*.myshopify.com")])
            builder = builder.add_extension(names, critical=False)
        certificate = builder.sign(keys["authority"], hashes.SHA256())
        (folder / f"{part}.pem").write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    # The name must not end in .pem or .key: it is no key of anybody.
    (folder / "server.private").write_bytes(
        keys["server"].private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
    )


class _Store:
    """What Shopify knows about one shop."""

    def __init__(self) -> None:
        self.codes: set[str] = set()
        self.pairs: list[dict] = []  # the newest one last
        self.used: dict[str, dict] = {}  # refresh token -> the pair that it gave
        self.installed = True
        self.bucket = Bucket()
        self.currency = "USD"
        # The objects by the name of the list that shows them. Children are plain lists.
        self.objects: dict[str, list[dict]] = {"orders": [], "products": [], "inventoryItems": []}
        self.refused: set[str] = set()  # access tokens that get a 401
        self.denied: set[str] = set()  # root fields that the app may not read
        self.paging = ""  # "same cursor", "same page" or "endless": lists that would never end


class Bucket:
    """The points of one shop. `lowest` and `throttled` say afterwards if the client kept to its budget."""

    def __init__(self, maximum: float = 2000, restore: float = 100) -> None:
        self.maximum, self.restore, self.level = maximum, restore, maximum
        self.at = time.monotonic()
        self.throttled = 0
        self.used = 0.0
        self.silent = False  # an answer says nothing about cost

    def now(self) -> float:
        now = time.monotonic()
        self.level = min(self.maximum, self.level + self.restore * (now - self.at))
        self.at = now
        return self.level

    def take(self, cost: float) -> bool:
        if self.now() < cost:
            self.throttled += 1
            return False
        self.level -= cost
        self.used += cost
        return True

    def give_back(self, cost: float) -> None:
        self.level = min(self.maximum, self.now() + cost)
        self.used -= cost

    def shown(self, requested: float, actual: float | None) -> dict:
        if self.silent:
            return {}
        status = {
            "maximumAvailable": float(self.maximum),
            "currentlyAvailable": int(self.now()),
            "restoreRate": float(self.restore),
        }
        return {"cost": {"requestedQueryCost": requested, "actualQueryCost": actual, "throttleStatus": status}}


@dataclass
class Asked:
    """One GraphQL request, as it came in."""

    shop: str
    name: str
    variables: dict
    token: str
    path: str


CHILDREN = {"order": "lineItems", "product": "variants", "inventoryItem": "inventoryLevels"}
LISTS = {"order": "orders", "product": "products", "inventoryItem": "inventoryItems"}


class FakeShopify:
    def __init__(self) -> None:
        self.app = ShopifyApp(f"client-{secrets.token_hex(8)}", (Secret(f"{MARK}-app-{secrets.token_hex(16)}"),))
        self.scopes = SCOPES
        self.life = 3600
        self.delay = 0.0
        self.hold: Callable[[], object] = lambda: None  # called in every request; the answer waits for it
        # One entry per request, first in first out: a status, (status, body), "lost" (done, but no answer),
        # "cut" (nothing done, no answer), or a function that gets the handler.
        self.faults: list[int | tuple[int, bytes] | str | Callable] = []
        self.requests: list[tuple[str, dict]] = []  # name of the shop, form
        self.stores: dict[str, _Store] = {}
        self.queries: list[Asked] = []
        self.hold_query: Callable[[str], object] = lambda shop: None  # called while a query runs
        # One entry per query, first in first out: None, a status, "lost" (it ran, but no answer), "cut" (it did not
        # run), "throttle", or a function that changes the content and the headers of the answer.
        self.query_faults: list[int | str | Callable[[dict, dict], None] | None] = []
        self.costs: dict[str, tuple[float, float]] = {}  # name of a query -> requested and actual cost
        self.active: dict[str, int] = {}
        self.overlaps = 0  # two requests of one shop at the same time
        self.lock = threading.Lock()
        self._folder = tempfile.TemporaryDirectory()
        folder = Path(self._folder.name)
        _write_certificates(folder)
        self.authority = str(folder / "authority.pem")
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(folder / "server.pem", folder / "server.private")
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def setup(self) -> None:
                # In the thread of the request: a slow handshake must not stop the others.
                self.request.settimeout(10)
                self.request = context.wrap_socket(self.request, server_side=True)
                super().setup()

            def finish(self) -> None:
                super().finish()
                self.request.close()

            def do_POST(self) -> None:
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

    def store(self, shop: str) -> _Store:
        return self.stores.setdefault(shop, _Store())

    def new_code(self, shop: str) -> Secret:
        code = f"{MARK}-code-{secrets.token_hex(8)}"
        self.store(shop).codes.add(code)
        return Secret(code)

    def newest(self, shop: str) -> dict:
        return self.store(shop).pairs[-1]

    def grants(self) -> list[str]:
        return [form.get("grant_type", "authorization_code") for _, form in self.requests]

    def handle(self, handler: BaseHTTPRequestHandler) -> None:
        shop = handler.headers["Host"]
        body = handler.rfile.read(int(handler.headers.get("Content-Length", 0))).decode()
        if handler.path.endswith("/graphql.json"):
            return self.graphql(handler, shop, body)
        form = {name: values[0] for name, values in parse_qs(body).items()}
        with self.lock:
            self.requests.append((shop, form))
            self.active[shop] = self.active.get(shop, 0) + 1
            self.overlaps += self.active[shop] > 1
            fault = self.faults.pop(0) if self.faults else None
        try:
            time.sleep(self.delay)
            self.hold()
            if callable(fault):
                return fault(handler)
            if fault == "cut":
                return None
            if isinstance(fault, int):
                fault = (fault, f"{MARK} echo {body}".encode())
            with self.lock:
                status, content = fault if isinstance(fault, tuple) else self.answer(shop, handler.path, form)
        finally:
            with self.lock:
                self.active[shop] -= 1
        if fault != "lost":
            send(handler, status, content)
        return None

    # --- GraphQL ---

    def asked(self, shop: str = "acme.myshopify.com") -> list[str]:
        return [query.name for query in self.queries if query.shop == shop]

    def graphql(self, handler: BaseHTTPRequestHandler, shop: str, body: str) -> None:
        store, request = self.store(shop), json.loads(body)
        token = handler.headers["X-Shopify-Access-Token"]
        with self.lock:
            self.queries.append(Asked(shop, request["operationName"], request["variables"], token, handler.path))
            fault = self.query_faults.pop(0) if self.query_faults else None
        if fault == "cut":
            return
        if handler.headers["Content-Type"] != "application/json":
            return send(handler, 400, b"")
        if isinstance(fault, int):
            return send(handler, fault, f"{MARK} echo {body}".encode())
        if token in store.refused or not any(token == pair["access_token"] for pair in store.pairs):
            return send(handler, 401, json.dumps({"errors": f"{MARK} Invalid access token"}).encode())
        version = re.fullmatch(r"/admin/api/([^/]+)/graphql\.json", handler.path).group(1)
        headers = {"X_Shopify_API_Version": version, "Content_Type": "application/json"}
        content = self._run(store, shop, request, fault)
        if callable(fault):
            fault(content, headers)
        if fault != "lost":
            send(handler, 200, json.dumps(content).encode(), **headers)

    def _run(self, store: _Store, shop: str, request: dict, fault: object) -> dict:
        name, selection = parse(request["query"])
        requested, actual = self.costs.get(name, (highest_cost(selection), None))
        if requested > 1000:
            error = {"code": "MAX_COST_EXCEEDED", "cost": requested, "maxCost": 1000}
            return {"errors": [{"message": f"{MARK} too expensive", "extensions": error}]}
        with self.lock:
            if fault == "throttle" or not store.bucket.take(requested):
                error = {"message": f"{MARK} Throttled", "extensions": {"code": "THROTTLED"}}
                return {"errors": [error], "extensions": store.bucket.shown(requested, None)}
        self.hold_query(shop)
        errors, data = [], {}
        for root, wanted in selection.fields.items():
            if root in store.denied:
                data[root] = None  # next to an error this looks like "it does not exist"
                error = {"message": f"{MARK} denied", "path": [root], "extensions": {"code": "ACCESS_DENIED"}}
                errors.append(error)
            else:
                data[root] = self._resolve(store, root, wanted, request["variables"])
        if actual is None:
            actual = min(requested, json.dumps(data).count("{"))
        with self.lock:
            store.bucket.give_back(requested - actual)
            content = {"data": data, "extensions": store.bucket.shown(requested, actual)}
        return content | ({"errors": errors} if errors else {})

    def _resolve(self, store: _Store, root: str, wanted, variables: dict) -> object:
        if root == "shop":
            return select({"currencyCode": store.currency}, wanted)
        after = variables.get("after")
        if root in LISTS.values():
            nodes = []
            for item in store.objects[root]:
                child = next((name for name in CHILDREN.values() if name in item), None)
                nodes.append(item | ({child: self._page(store, item[child], 10, None)} if child else {}))
            shown = self._page(store, nodes, wanted.first, after) if store.paging else self._list(nodes, wanted, variables)
            return select(shown, wanted)
        found = next((item for item in store.objects[LISTS[root]] if item["id"] == variables["id"]), None)
        if found is None:
            return None
        child = CHILDREN[root]
        return select(found | {child: self._page(store, found[child], wanted.fields[child].first, after)}, wanted)

    @staticmethod
    def _list(nodes: list[dict], wanted, variables: dict) -> dict:
        """All lists of the client ask for `reverse`. The default sort key is the id."""
        found = re.search(r"sortKey : (\w+)", wanted.arguments)
        column = {"CREATED_AT": "createdAt", "UPDATED_AT": "updatedAt"}.get(found[1] if found else "")

        def place(node: dict) -> tuple[str, int]:
            return node[column] if column else "", int(node["id"].rpartition("/")[2])

        for field, limit, moment in re.findall(r"(\w+_at):(>=|<)'([^']+)'", variables.get("filter") or ""):
            name = {"created_at": "createdAt", "updated_at": "updatedAt"}[field]
            nodes = [node for node in nodes if (node[name] >= moment if limit == ">=" else node[name] < moment)]
        if after := variables.get("after"):
            value, _, number = after.partition("|")
            nodes = [node for node in nodes if place(node) < (value, int(number))]
        nodes = sorted(nodes, key=place, reverse=True)
        page = nodes[: wanted.first]
        more = len(nodes) > len(page)
        cursor = "|".join(map(str, place(page[-1]))) if more else None
        return {"nodes": page, "pageInfo": {"hasNextPage": more, "endCursor": cursor}}

    @staticmethod
    def _page(store: _Store, items: list[dict], first: int, after: str | None) -> dict:
        start = int(after.partition("-")[0]) if after else 0
        end = start + first
        more = end < len(items)
        cursor = f"{end}-{secrets.token_hex(4)}"
        if store.paging == "same page":
            more, start, end = True, 0, first
        elif store.paging == "same cursor":
            more, cursor = True, "0-always"
            items = [items[0] | {"id": f"{items[0]['id']}{secrets.randbelow(10**9)}"}]
            start, end = 0, 1
        elif store.paging == "endless":
            more = True
            items = [items[0] | {"id": f"gid://shopify/Any/{number}"} for number in range(start, end)]
            start, end = 0, first
        return {"nodes": items[start:end], "pageInfo": {"hasNextPage": more, "endCursor": cursor if more else None}}

    # --- tokens ---

    def answer(self, shop: str, path: str, form: dict) -> tuple[int, bytes]:
        store = self.store(shop)
        if path != "/admin/oauth/access_token":
            return 404, b"not found"
        if (form.get("client_id"), form.get("client_secret")) != (self.app.client_id, self.app.secrets[0].reveal()):
            return 403, f"{MARK} invalid client".encode()
        grant = form.get("grant_type")
        if grant == "client_credentials":
            if not store.installed:
                return 400, b"Oauth error app_not_installed: The application is not installed on this shop."
            return self._give(store, refresh=False)
        if grant == "refresh_token":
            token = form.get("refresh_token", "")
            if store.installed and token in store.used:
                return 200, json.dumps(store.used[token]).encode()
            if store.installed and store.pairs and store.pairs[-1].get("refresh_token") == token:
                store.used.clear()  # the predecessor of this token is retired now
                answer = self._give(store)
                store.used[token] = store.pairs[-1]
                return answer
            return 401, json.dumps({"error": "invalid_grant", "error_description": f"{MARK} text"}).encode()
        if grant is None and form.get("code") in store.codes and form.get("expiring") == "1":
            store.codes.remove(form["code"])
            store.used.clear()
            store.installed = True
            return self._give(store)
        return 400, json.dumps({"error": "invalid_request", "error_description": f"{MARK} text"}).encode()

    def _give(self, store: _Store, refresh: bool = True) -> tuple[int, bytes]:
        pair = {
            "access_token": f"{MARK}-access-{secrets.token_hex(8)}",
            "scope": self.scopes,
            "expires_in": self.life,
        }
        if refresh:
            pair |= {
                "refresh_token": f"{MARK}-refresh-{secrets.token_hex(8)}",
                "refresh_token_expires_in": 7776000,
            }
        store.pairs.append(pair)
        return 200, json.dumps(pair).encode()


def send(handler: BaseHTTPRequestHandler, status: int, content: bytes, **headers: str) -> None:
    handler.send_response(status)
    for name, value in ({"Content-Length": str(len(content))} | headers).items():
        handler.send_header(name.replace("_", "-"), value)
    handler.end_headers()
    handler.wfile.write(content)
