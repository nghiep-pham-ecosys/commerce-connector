"""The HTTPS client: one deadline for everything, no redirect, no other host, nothing secret in an error."""

import os
import socket
import ssl
import threading
import time
import unittest
from unittest import mock

from commerce_connector import platform_http
from commerce_connector.platform_http import NoAnswer, PlatformHttp
from commerce_connector.secret_box import Secret
from fake_shopify import MARK, FakeShopify, http_client, send

URL = "https://acme.myshopify.com/admin/oauth/access_token"


def soon(seconds: float = 5) -> float:
    return time.monotonic() + seconds


class PlatformHttpTest(unittest.TestCase):
    def setUp(self) -> None:
        self.fake = FakeShopify()
        self.addCleanup(self.fake.close)
        self.http = self.fake.http()

    def test_answer_and_masked_values(self) -> None:
        seen = {}

        def answer(handler) -> None:
            seen.update(handler.headers)
            send(handler, 418, b"body", X_Name="value")

        self.fake.faults = [answer]
        found = self.http.request(
            "POST", URL, soon(), headers={"X-Token": Secret(f"{MARK}1")}, form={"a": Secret(f"{MARK}2"), "b": "ü&="}
        )
        self.assertEqual((found.status, found.headers["x-name"], found.body), (418, "value", b"body"))
        self.assertEqual((seen["X-Token"], seen["Host"]), (f"{MARK}1", "acme.myshopify.com"))
        self.assertEqual(self.fake.requests, [("acme.myshopify.com", {"a": f"{MARK}2", "b": "ü&="})])
        self.assertNotIn("body", repr(found))

    def test_redirect_is_not_followed(self) -> None:
        self.fake.faults = [lambda handler: send(handler, 307, b"", Location="https://other.myshopify.com/steal")]
        self.assertEqual(self.http.request("POST", URL, soon(), form={"a": "b"}).status, 307)
        self.assertEqual(len(self.fake.requests), 1)

    def test_https_only(self) -> None:
        for url in (URL.replace("https", "http"), "HTTP://acme.myshopify.com", "ftp://acme.myshopify.com", ""):
            with self.subTest(url=url), self.assertRaisesRegex(ValueError, "HTTPS only"):
                self.http.request("GET", url, soon())
        self.assertEqual(self.fake.requests, [])

    def test_certificate_must_fit_and_be_known(self) -> None:
        for http, url in (
            (self.http, "https://shop.example.com/"),
            (PlatformHttp(dial=http_client(self.fake.port, self.fake.authority)._dial), URL),
        ):
            with self.assertRaisesRegex(NoAnswer, "SSLCertVerificationError|ConnectError"):
                http.request("POST", url, soon(), form={"a": f"{MARK}"})
        self.assertEqual(self.fake.requests, [])

    def test_proxy_variables_are_not_read(self) -> None:
        names = ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy")
        with mock.patch.dict(os.environ, dict.fromkeys(names, "http://127.0.0.1:9")):
            self.assertEqual(self.fake.http().request("POST", URL, soon(), form={}).status, 403)

    def test_too_large_answer(self) -> None:
        self.fake.faults = [lambda handler: send(handler, 200, b"x" * (platform_http.MAX_ANSWER_BYTES + 1))]
        with self.assertRaisesRegex(NoAnswer, "AnswerTooLarge"):
            self.http.request("POST", URL, soon())


class DeadlineTest(unittest.TestCase):
    """Each server here is slow in another step, and each sends something often enough for a socket timeout."""

    def stops(self, http: PlatformHttp, url: str = URL) -> None:
        started = time.monotonic()
        with self.assertRaises(NoAnswer) as caught:
            http.request("POST", url, soon(0.6), form={"secret": Secret(f"{MARK}")})
        seconds = time.monotonic() - started
        self.assertGreater(seconds, 0.5)
        self.assertLess(seconds, 2.5)
        self.assertNotIn(MARK, str(caught.exception))

    def drips(self, start: bytes) -> None:
        fake = FakeShopify()
        self.addCleanup(fake.close)

        def drip(handler) -> None:
            handler.wfile.write(start)
            for _ in range(60):
                handler.wfile.write(b"x")
                time.sleep(0.05)

        fake.faults = [drip]
        self.stops(fake.http())

    def test_headers_byte_by_byte(self) -> None:
        self.drips(b"HTTP/1.1 200 OK\r\nX-Long: ")

    def test_body_byte_by_byte(self) -> None:
        self.drips(b"HTTP/1.1 200 OK\r\nContent-Length: 1000\r\n\r\n")

    def silent_server(self) -> int:
        server = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(server.close)
        return server.getsockname()[1]

    def test_silent_during_tls(self) -> None:
        port = self.silent_server()

        def dial(host: str, _: int, deadline: float) -> socket.socket:
            return socket.create_connection(("127.0.0.1", port))

        self.stops(PlatformHttp(ssl.create_default_context(), dial))

    def test_silent_name_lookup(self) -> None:
        release = threading.Event()
        self.addCleanup(release.set)
        with mock.patch.object(platform_http.socket, "getaddrinfo", side_effect=lambda *_, **__: release.wait(10)):
            self.stops(PlatformHttp())

    def test_silent_addresses_share_the_time(self) -> None:
        asked = []

        def connect(address, timeout):
            asked.append((address, timeout))
            if len(asked) < 3:
                time.sleep(timeout)
                raise TimeoutError
            return mock.sentinel.socket

        found = [(0, 0, 0, "", (f"192.0.2.{number}", 443)) for number in range(3)]
        with (
            mock.patch.object(platform_http.socket, "getaddrinfo", return_value=found),
            mock.patch.object(platform_http.socket, "create_connection", connect),
        ):
            self.assertIs(platform_http.dial("acme.myshopify.com", 443, soon(1.5)), mock.sentinel.socket)
        for _, timeout in asked:
            self.assertAlmostEqual(timeout, 0.5, delta=0.15)

    def test_no_time_left(self) -> None:
        with self.assertRaisesRegex(NoAnswer, "TimeoutError"):
            PlatformHttp().request("POST", URL, soon(-1))

    def test_name_that_does_not_exist(self) -> None:
        with mock.patch.object(platform_http.socket, "getaddrinfo", side_effect=socket.gaierror(f"{MARK}")):
            with self.assertRaisesRegex(NoAnswer, "^gaierror$"):
                PlatformHttp().request("POST", URL, soon())


if __name__ == "__main__":
    unittest.main()
