"""SSRF resolve-validate-pin transport tests (task 3.1, design §5; F-03).

The §10 test hooks: metadata address rejected with **no** network request
(a mock fails the test if a socket is opened), public→private
re-resolution rejected, unregistered host rejected, ``http://`` rejected,
6to4 ``2002::/16`` rejected, userinfo/port rejected.
"""

from __future__ import annotations

import socket
from typing import Any, cast

import pytest

from integration_hub import ssrf
from integration_hub.ssrf import (
    PinnedHttpClient,
    SsrfBlockedError,
    normalize_host,
    parse_url,
    resolve_and_validate,
    validate_ip,
    validate_url,
)

PUBLIC_IP = "93.184.216.34"  # example.com — public
METADATA_IP = "169.254.169.254"


def _resolver_for(ips: list[str]):
    """A getaddrinfo-shaped resolver stub returning the given IPs."""

    def resolver(host: str, port: int) -> list[tuple[Any, ...]]:
        family = socket.AF_INET6 if ":" in ips[0] else socket.AF_INET
        return [(family, socket.SOCK_STREAM, 6, "", (ip, port)) for ip in ips]

    return resolver


def _no_network(*args: Any, **kwargs: Any) -> Any:
    raise AssertionError("a network request was made — the guard must reject first")


# ---------------------------------------------------------------------------
# Step 1 — parse + scheme hardening (F-03)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com/api",
        "ftp://example.com/api",
    ],
)
def test_plain_http_is_rejected(url: str) -> None:
    with pytest.raises(SsrfBlockedError):
        parse_url(url)


@pytest.mark.parametrize(
    "url",
    [
        "https://user:pass@example.com/api",  # userinfo
        "https://user@example.com/api",
    ],
)
def test_userinfo_is_rejected(url: str) -> None:
    with pytest.raises(SsrfBlockedError):
        parse_url(url)


@pytest.mark.parametrize(
    "url", ["https://example.com:8443/api", "https://example.com:80/"]
)
def test_non_443_port_is_rejected(url: str) -> None:
    with pytest.raises(SsrfBlockedError):
        parse_url(url)


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com:abc",  # SR-01: non-integer port
        "https://example.com:99999999999999999999",  # out of range
        "https://example.com:-1",  # negative
    ],
)
def test_malformed_port_is_blocked_not_a_raw_value_error(url: str) -> None:
    """SR-01: ``urlsplit`` does not validate the port — ``parts.port`` raises
    a raw ``ValueError`` for a malformed one. The guard must contain it as
    ``SsrfBlockedError`` so the registry boundary answers 400, never 500."""
    with pytest.raises(SsrfBlockedError):
        parse_url(url)


def test_default_port_and_normalization() -> None:
    target = parse_url("https://EXAMPLE.com/Path?x=1")
    assert target.host == "example.com"
    assert target.port == 443
    assert target.path == "/Path?x=1"
    assert normalize_host("Example.COM") == "example.com"


# ---------------------------------------------------------------------------
# Step 4 — IP validation (F-03: 6to4, mapped, NAT64)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "ip",
    [
        "10.0.0.1",
        "172.16.0.1",
        "192.168.1.1",
        "127.0.0.1",
        METADATA_IP,
        "169.254.1.1",
        "0.0.0.0",
        "224.0.0.1",
        "240.0.0.1",
        "::1",
        "fc00::1",
        "fe80::1",
        "::",
        "2002:a9fe:a9fe::1",  # 6to4 carrying the metadata address
        "2002::1",  # any 6to4
        "::ffff:169.254.169.254",  # IPv4-mapped metadata (is_private)
        "64:ff9b::169.254.169.254",  # NAT64 (is_reserved)
    ],
)
def test_blocked_ips_are_rejected(ip: str) -> None:
    with pytest.raises(SsrfBlockedError):
        validate_ip(ip)


@pytest.mark.parametrize("ip", [PUBLIC_IP, "2606:2800:220:1:248:1893:25c8:1946"])
def test_public_ips_pass(ip: str) -> None:
    validate_ip(ip)


# ---------------------------------------------------------------------------
# Steps 2–4 — the guard hooks (design §10)
# ---------------------------------------------------------------------------


def test_metadata_address_rejected_with_no_network_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The metadata address is rejected before any socket is opened."""
    monkeypatch.setattr(ssrf.socket, "socket", _no_network)
    with pytest.raises(SsrfBlockedError):
        validate_url(
            f"https://metadata.test/{METADATA_IP}",
            registered_host="metadata.test",
            resolver=_resolver_for([METADATA_IP]),
        )


def test_public_to_private_re_resolution_is_rejected() -> None:
    """A hostname that flips to a private address is rejected on the next
    call (the guard re-runs per call — no DNS cache)."""
    resolver = _resolver_for([PUBLIC_IP])
    validate_url(
        "https://flip.test/api", registered_host="flip.test", resolver=resolver
    )
    # Re-resolution now returns a private address (rebinding attempt).
    resolver = _resolver_for(["10.0.0.7"])
    with pytest.raises(SsrfBlockedError):
        validate_url(
            "https://flip.test/api", registered_host="flip.test", resolver=resolver
        )


def test_one_bad_ip_rejects_the_whole_call() -> None:
    """All resolved IPs are validated — one private address rejects the call."""
    with pytest.raises(SsrfBlockedError):
        resolve_and_validate(
            "mixed.test", resolver=_resolver_for([PUBLIC_IP, "127.0.0.1"])
        )


def test_unregistered_host_is_rejected() -> None:
    """Registered-host pinning applies in both modes (design §5 step 2)."""
    with pytest.raises(SsrfBlockedError):
        validate_url(
            "https://evil.test/api",
            registered_host="cosmos-sim.test",
            resolver=_resolver_for([PUBLIC_IP]),
        )


def test_registered_host_matches() -> None:
    validated = validate_url(
        "https://cosmos-sim.test/api",
        registered_host="cosmos-sim.test",
        resolver=_resolver_for([PUBLIC_IP]),
    )
    assert validated.ips == (PUBLIC_IP,)


# ---------------------------------------------------------------------------
# Steps 5–6 — the pinning transport
# ---------------------------------------------------------------------------


def test_connection_retries_at_most_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """Connect-phase failure → at most one immediate retry, then stop."""
    attempts = {"count": 0}

    class _RefusedSocket:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            attempts["count"] += 1

        def settimeout(self, _t: float) -> None:
            pass

        def connect(self, _addr: Any) -> None:
            raise ConnectionRefusedError("refused")

        def close(self) -> None:
            pass

    monkeypatch.setattr(ssrf.socket, "socket", _RefusedSocket)
    client = PinnedHttpClient(resolver=_resolver_for([PUBLIC_IP]))
    with pytest.raises(ConnectionError):
        client.request("GET", "https://cosmos-sim.test/api")
    assert attempts["count"] == 2  # one attempt + one immediate retry


def test_read_timeout_is_not_retried_and_propagates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """test-1 regression: a **read-phase** timeout is never retried — it
    propagates as ``TimeoutError`` so the transport classifies it as
    ``target-timeout``. Retrying it doubled the wall time and blew the
    caller's Lambda budget before it could clear its idempotency record
    (test-report §10.14). The connect phase is attempted exactly once."""
    opens = {"count": 0}

    class _FakeSocket:
        def settimeout(self, _t: float) -> None:
            pass

        def close(self) -> None:
            pass

    def _fake_open(_target: Any, _ip: str, *, connect_timeout_s: float) -> _FakeSocket:
        opens["count"] += 1
        return _FakeSocket()

    monkeypatch.setattr(ssrf, "_open_pinned_socket", _fake_open)

    class _TimeoutConnection:
        """A connection whose response read times out (socket.timeout is
        TimeoutError on Python 3.10+)."""

        def __init__(self, host: str, sock: Any, timeout: float) -> None:
            pass

        def putrequest(self, method: str, path: str, **kwargs: Any) -> None:
            pass

        def putheader(self, key: str, value: str) -> None:
            pass

        def endheaders(self, body: bytes | None = None) -> None:
            pass

        def getresponse(self) -> Any:
            raise TimeoutError("the read operation timed out")

        def close(self) -> None:
            pass

    monkeypatch.setattr(ssrf, "_PinnedHTTPSConnection", _TimeoutConnection)

    client = PinnedHttpClient(resolver=_resolver_for([PUBLIC_IP]))
    with pytest.raises(TimeoutError):
        client.request("POST", "https://cosmos-sim.test/charges", body=b"{}")
    assert opens["count"] == 1  # read timeout: no retry, no second connect


def test_connect_timeout_is_retried_once_then_connection_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A **connect-phase** timeout keeps the one-immediate-retry rule: two
    attempts, then the connect failure surfaces as ``ConnectionError``
    (classified connection-error, retryable) — never as a read timeout."""
    opens = {"count": 0}

    def _fake_open(_target: Any, _ip: str, *, connect_timeout_s: float) -> Any:
        opens["count"] += 1
        raise TimeoutError("connection timed out")

    monkeypatch.setattr(ssrf, "_open_pinned_socket", _fake_open)
    client = PinnedHttpClient(resolver=_resolver_for([PUBLIC_IP]))
    with pytest.raises(ConnectionError):
        client.request("GET", "https://cosmos-sim.test/api")
    assert opens["count"] == 2  # one attempt + one immediate retry


def test_request_rejects_http_before_any_socket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ssrf.socket, "socket", _no_network)
    client = PinnedHttpClient(resolver=_resolver_for([PUBLIC_IP]))
    with pytest.raises(SsrfBlockedError):
        client.request("GET", "http://cosmos-sim.test/api")


class _RecordingConnection:
    """A stand-in for _PinnedHTTPSConnection that records the framed headers."""

    def __init__(self, host: str, sock: Any, timeout: float) -> None:
        self.headers: list[tuple[str, str]] = []
        self.body: bytes | None = None

    def putrequest(self, method: str, path: str, **kwargs: Any) -> None:
        pass

    def putheader(self, key: str, value: str) -> None:
        self.headers.append((key, value))

    def endheaders(self, body: bytes | None = None) -> None:
        self.body = body

    def getresponse(self) -> Any:
        class _Resp:
            status = 200

            def getheaders(self) -> list[tuple[str, str]]:
                return []

            def read(self) -> bytes:
                return b"{}"

        return _Resp()

    def close(self) -> None:
        pass


def test_send_sets_content_length_for_a_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression (dispatch-400): _send must frame the body with an explicit
    Content-Length — http.client does not add one on the putrequest/
    putheader/endheaders path, so API Gateway would deliver an empty body
    and the target simulator would reject the call with a 400."""
    recorded: list[_RecordingConnection] = []

    def _factory(host: str, sock: Any, timeout: float) -> _RecordingConnection:
        conn = _RecordingConnection(host, sock, timeout)
        recorded.append(conn)
        return conn

    monkeypatch.setattr(ssrf, "_PinnedHTTPSConnection", _factory)
    client = PinnedHttpClient(resolver=_resolver_for([PUBLIC_IP]))
    target = parse_url("https://cosmos-sim.test/api")
    body = b'{"hello": "world"}'
    client._send(
        target, cast(Any, None), "POST", {"Content-Type": "application/json"}, body
    )

    assert len(recorded) == 1
    sent = dict(recorded[0].headers)
    assert sent["Content-Length"] == str(len(body))
    assert recorded[0].body == body


def test_send_does_not_duplicate_a_caller_content_length(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An explicit caller-supplied Content-Length is respected, not doubled."""
    recorded: list[_RecordingConnection] = []

    def _factory(host: str, sock: Any, timeout: float) -> _RecordingConnection:
        conn = _RecordingConnection(host, sock, timeout)
        recorded.append(conn)
        return conn

    monkeypatch.setattr(ssrf, "_PinnedHTTPSConnection", _factory)
    client = PinnedHttpClient(resolver=_resolver_for([PUBLIC_IP]))
    target = parse_url("https://cosmos-sim.test/api")
    body = b"{}"
    client._send(
        target,
        cast(Any, None),
        "POST",
        {"Content-Length": "2"},
        body,
    )

    assert len(recorded) == 1
    assert recorded[0].headers.count(("Content-Length", "2")) == 1


def test_send_without_a_body_sends_no_content_length(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A bodyless request (GET/health) must not gain a Content-Length."""
    recorded: list[_RecordingConnection] = []

    def _factory(host: str, sock: Any, timeout: float) -> _RecordingConnection:
        conn = _RecordingConnection(host, sock, timeout)
        recorded.append(conn)
        return conn

    monkeypatch.setattr(ssrf, "_PinnedHTTPSConnection", _factory)
    client = PinnedHttpClient(resolver=_resolver_for([PUBLIC_IP]))
    target = parse_url("https://cosmos-sim.test/health")
    client._send(target, cast(Any, None), "GET", None, None)

    assert len(recorded) == 1
    assert not any(key.lower() == "content-length" for key, _ in recorded[0].headers)
