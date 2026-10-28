"""Offline tests for safe_http, the guard against requests to private addresses.

DNS is faked by replacing safe_http._resolve, and HTTP by an httpx.MockTransport,
so nothing here touches the network.
"""

import httpx
import pytest

from briefcast import jobs, safe_http
from briefcast.safe_http import BlockedURL

PUBLIC_IP = "93.184.215.14"


@pytest.fixture
def dns(monkeypatch):
    """Fake DNS. Tests add names to the returned dict; unknown names fail."""
    table = {"example.com": [PUBLIC_IP], "www.example.com": [PUBLIC_IP]}

    def fake_resolve(host, port):
        if host in table:
            return table[host]
        try:  # an IP address "resolves" to itself, like the real lookup
            safe_http.is_public_ip(host)
            return [host]
        except ValueError:
            raise BlockedURL(f"Couldn't find the address of {host}") from None

    monkeypatch.setattr(safe_http, "_resolve", fake_resolve)
    return table


@pytest.fixture
def server(monkeypatch):
    """Fake web server. Set server["routes"][path] to a response; requests are recorded."""
    state = {"routes": {}, "seen": []}

    def handler(request):
        state["seen"].append(request)
        return state["routes"].get(request.url.path, httpx.Response(200, text="ok"))

    monkeypatch.setattr(safe_http, "_transport", httpx.MockTransport(handler))
    return state


# --- Which addresses are blocked ---------------------------------------------


@pytest.mark.parametrize(
    "ip",
    [
        "127.0.0.1", "127.8.9.10", "10.0.0.1", "172.16.0.1", "172.31.255.255",
        "192.168.1.1", "169.254.169.254", "0.0.0.0", "100.64.0.1", "224.0.0.1",
        "::1", "fc00::1", "fd12:3456::1", "fe80::1", "::ffff:127.0.0.1", "::ffff:10.0.0.1", "::",
    ],
)  # fmt: skip
def test_private_and_local_addresses_are_not_public(ip):
    assert not safe_http.is_public_ip(ip)


@pytest.mark.parametrize("ip", ["8.8.8.8", "172.32.0.1", "2606:4700:4700::1111"])
def test_public_addresses_are_allowed(ip):
    assert safe_http.is_public_ip(ip)


@pytest.mark.parametrize("url", ["ftp://example.com/x", "file:///etc/passwd", "gopher://x"])
def test_only_http_and_https_are_allowed(dns, url):
    with pytest.raises(BlockedURL, match="Only http and https"):
        safe_http.check_url(url)


@pytest.mark.parametrize(
    "url",
    ["http://localhost/", "http://127.0.0.1:8000/", "http://[::1]/", "http://10.1.2.3/"],
)
def test_private_hosts_are_blocked(dns, url):
    dns["localhost"] = ["127.0.0.1", "::1"]
    with pytest.raises(BlockedURL, match="private or local"):
        safe_http.check_url(url)


def test_name_that_resolves_to_a_private_ip_is_blocked(dns):
    # The name looks harmless; only the DNS answer gives it away.
    dns["innocent.example.org"] = ["192.168.0.10"]
    with pytest.raises(BlockedURL):
        safe_http.check_url("https://innocent.example.org/page")


def test_one_private_ip_among_several_is_enough_to_block(dns):
    dns["mixed.example.org"] = [PUBLIC_IP, "10.0.0.7"]
    with pytest.raises(BlockedURL):
        safe_http.check_url("https://mixed.example.org/")


# --- Requests ----------------------------------------------------------------


def test_request_connects_to_the_checked_ip_with_the_real_host_name(dns, server):
    response = safe_http.request("GET", "https://example.com/news?id=1")

    [sent] = server["seen"]
    assert sent.url.host == PUBLIC_IP  # pinned: DNS isn't asked a second time
    assert sent.url.path == "/news" and sent.url.query == b"id=1"
    assert sent.headers["Host"] == "example.com"
    assert sent.extensions["sni_hostname"] == "example.com"  # TLS checks the real name
    assert str(response.request.url) == "https://example.com/news?id=1"


def test_redirects_are_followed_and_each_hop_is_checked(dns, server):
    server["routes"]["/old"] = httpx.Response(
        301, headers={"location": "https://www.example.com/new"}
    )
    response = safe_http.request("GET", "http://example.com/old", follow_redirects=True)

    assert [r.url.path for r in server["seen"]] == ["/old", "/new"]
    assert server["seen"][1].headers["Host"] == "www.example.com"
    assert str(response.request.url) == "https://www.example.com/new"


def test_relative_redirect_is_resolved_against_the_page(dns, server):
    server["routes"]["/a/b"] = httpx.Response(302, headers={"location": "../c"})
    safe_http.request("GET", "https://example.com/a/b", follow_redirects=True)
    assert server["seen"][1].url.path == "/c"


@pytest.mark.parametrize(
    "location", ["http://127.0.0.1/admin", "http://internal.example.org/", "file:///etc/passwd"]
)
def test_redirect_to_a_private_address_or_other_scheme_is_blocked(dns, server, location):
    dns["internal.example.org"] = ["10.0.0.2"]
    server["routes"]["/go"] = httpx.Response(302, headers={"location": location})

    with pytest.raises(BlockedURL):
        safe_http.request("GET", "https://example.com/go", follow_redirects=True)
    assert len(server["seen"]) == 1  # the private address was never contacted


def test_redirect_loops_give_up(dns, server):
    server["routes"]["/loop"] = httpx.Response(302, headers={"location": "/loop"})
    with pytest.raises(BlockedURL, match="Too many redirects"):
        safe_http.request("GET", "https://example.com/loop", follow_redirects=True)


def test_webhooks_go_through_the_guard(dns, server):
    dns["hooks.internal"] = ["172.20.0.5"]
    with pytest.raises(BlockedURL):
        jobs._post("http://hooks.internal/notify", {"id": "x"})
    assert server["seen"] == []

    jobs._post("https://example.com/hook", {"id": "x"})
    [sent] = server["seen"]
    assert sent.method == "POST" and sent.content == b'{"id":"x"}'


def test_webhooks_do_not_follow_redirects(dns, server):
    server["routes"]["/hook"] = httpx.Response(307, headers={"location": "http://127.0.0.1/"})
    response = jobs._post("https://example.com/hook", {"id": "x"})
    assert response.status_code == 307 and len(server["seen"]) == 1
