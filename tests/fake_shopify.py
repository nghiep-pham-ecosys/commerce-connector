"""A token endpoint like the one of Shopify, on this machine, over real TLS with a certificate made at run time.

It keeps the documented rules of rotation: an old refresh token gives the same new pair again until the new
refresh token is used or a new token is acquired. All tokens start with a marker, so that a test can search
for them in logs.
https://shopify.dev/docs/apps/build/authentication-authorization/access-tokens#token-refresh
"""

import json
import secrets
import socket
import ssl
import tempfile
import threading
import time
from collections.abc import Callable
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
