"""HTTPS requests to a platform, with one deadline for the whole call (ADR 0001, section 4).

The timeouts of httpx are for single steps, so a server that sends one byte at a time could hold a call
for ever. Here one point in time covers the name lookup, connecting, TLS, sending and the whole answer.

Nothing of a request or an answer reaches a log or the text of an error. Values that must stay hidden come
in as `Secret`, and their plain text lives only in functions that raise no error.
"""

import logging
import queue
import socket
import ssl
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass

import httpcore
import httpx

from commerce_connector.secret_box import Secret

MAX_ANSWER_BYTES = 1024 * 1024

Dial = Callable[[str, int, float], socket.socket]


class NoAnswer(Exception):
    """There is no complete answer. The platform may still have done what was asked."""


# No repr: the default one would show the body, which can hold a token.
@dataclass(frozen=True, repr=False)
class Answer:
    status: int
    headers: httpx.Headers
    body: bytes


def _left(deadline: float) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError
    return left


def _look_up(host: str, port: int, deadline: float) -> list[tuple]:
    """The system call has no timeout, so it runs in a thread that is left alone when the time is up."""
    results: queue.SimpleQueue = queue.SimpleQueue()

    def work() -> None:
        try:
            results.put(socket.getaddrinfo(host, port, type=socket.SOCK_STREAM))
        except Exception as error:
            results.put(error)

    threading.Thread(target=work, daemon=True).start()
    try:
        found = results.get(timeout=_left(deadline))
    except queue.Empty:
        raise TimeoutError from None
    if isinstance(found, Exception):
        raise found
    return found


def dial(host: str, port: int, deadline: float) -> socket.socket:
    """Connect to the first address that answers."""
    failure: OSError = OSError("no address")
    addresses = _look_up(host, port, deadline)
    for position, (*_, address) in enumerate(addresses):
        try:
            # A share of the time for each, so that one silent address does not use up all of it.
            return socket.create_connection(address[:2], _left(deadline) / (len(addresses) - position))
        except OSError as error:
            failure = error
    raise failure


class _Stream(httpcore.NetworkStream):
    """A socket whose every step gets only the time that is left. The step timeouts of httpx are not used."""

    def __init__(self, sock: socket.socket, deadline: float) -> None:
        self._sock, self._deadline = sock, deadline

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        self._sock.settimeout(_left(self._deadline))
        return self._sock.recv(max_bytes)

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        self._sock.settimeout(_left(self._deadline))
        self._sock.sendall(buffer)

    def close(self) -> None:
        self._sock.close()

    def start_tls(
        self, ssl_context: ssl.SSLContext, server_hostname: str | None = None, timeout: float | None = None
    ) -> httpcore.NetworkStream:
        self._sock.settimeout(_left(self._deadline))
        try:
            return _Stream(ssl_context.wrap_socket(self._sock, server_hostname=server_hostname), self._deadline)
        except BaseException:
            self.close()
            raise

    def get_extra_info(self, info: str) -> object:
        return self._sock if info == "ssl_object" and isinstance(self._sock, ssl.SSLSocket) else None


class _Backend(httpcore.NetworkBackend):
    def __init__(self, dial: Dial, deadline: float) -> None:
        self._dial, self._deadline = dial, deadline

    def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None) -> _Stream:
        return _Stream(self._dial(host, port, self._deadline), self._deadline)


class _Body(httpx.SyncByteStream):
    def __init__(self, response: httpcore.Response) -> None:
        self._response = response

    def __iter__(self) -> Iterator[bytes]:
        yield from self._response.stream

    def close(self) -> None:
        self._response.close()


class _Transport(httpx.BaseTransport):
    """httpx offers no public way to set the network backend, so this passes the request on to httpcore."""

    def __init__(self, context: ssl.SSLContext, backend: _Backend) -> None:
        self._pool = httpcore.ConnectionPool(ssl_context=context, network_backend=backend)

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        answer = self._pool.handle_request(
            httpcore.Request(
                request.method,
                httpcore.URL(scheme=url.raw_scheme, host=url.raw_host, port=url.port, target=url.raw_path),
                headers=request.headers.raw,
                content=request.stream,
            )
        )
        return httpx.Response(answer.status, headers=answer.headers, stream=_Body(answer))

    def close(self) -> None:
        self._pool.close()


class PlatformHttp:
    """Certificates are always checked and redirects are never followed. Proxy variables are not read."""

    def __init__(self, ssl_context: ssl.SSLContext | None = None, dial: Dial = dial) -> None:
        self._context = ssl_context or httpx.create_ssl_context(trust_env=False)
        self._dial = dial
        # At INFO, httpx logs every address, and an address can carry an id of the shop's data.
        for name in ("httpx", "httpcore"):
            logging.getLogger(name).setLevel(logging.WARNING)

    def request(
        self,
        method: str,
        url: str,
        deadline: float,
        *,
        headers: Mapping[str, str | Secret] | None = None,
        form: Mapping[str, str | Secret] | None = None,
        json: Mapping[str, object] | None = None,
    ) -> Answer:
        """`deadline` is on the clock of time.monotonic(). Raises NoAnswer, with the class of the failure.

        The body is a `form` or `json`. Secrets belong into headers or the form, never into `json`.
        """
        if not url.startswith("https://"):
            raise ValueError("a platform is asked over HTTPS only")
        result = self._send(method, url, deadline, headers or {}, form, json)
        if isinstance(result, str):
            raise NoAnswer(result)
        return result

    def _send(
        self, method: str, url: str, deadline: float, headers: Mapping, form: Mapping | None, json: Mapping | None
    ) -> Answer | str:
        # Returns a failure instead of raising it: a traceback from here could show the plain values to a
        # tool that prints local variables.
        def plain(values: Mapping) -> dict[str, str]:
            return {name: value.reveal() if isinstance(value, Secret) else value for name, value in values.items()}

        try:
            transport = _Transport(self._context, _Backend(self._dial, deadline))
            with (
                httpx.Client(transport=transport, trust_env=False, follow_redirects=False) as client,
                client.stream(
                    method,
                    url,
                    # Without compression a small answer cannot grow in memory.
                    headers={"Accept": "application/json", "Accept-Encoding": "identity"} | plain(headers),
                    data=None if form is None else plain(form),
                    json=json,
                ) as response,
            ):
                body = bytearray()
                for part in response.iter_raw():
                    body += part
                    if len(body) > MAX_ANSWER_BYTES:
                        return "AnswerTooLarge"
                return Answer(response.status_code, response.headers, bytes(body))
        except Exception as error:
            return type(error).__name__
