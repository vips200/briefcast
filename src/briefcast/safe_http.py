"""HTTP requests that can only reach the public internet.

Once Briefcast is hosted publicly, anyone with an API key can make the server
fetch a URL (a source) or POST to one (a webhook). Without a guard, they
could point it at addresses that only the server can reach: localhost, the
office network, or the cloud's metadata server at 169.254.169.254, which
hands out credentials. This is called SSRF (server-side request forgery).

How we guard against it:
1. Only http:// and https:// URLs are allowed.
2. We look up the host's IP addresses ourselves, and refuse if ANY of them is
   private, local, link-local, or otherwise not on the public internet.
3. We then connect to the exact IP we checked (not the name again). Otherwise
   a tricky DNS server could answer "public IP" for our check and "127.0.0.1"
   a moment later for the real connection (DNS rebinding).
4. We follow redirects ourselves, one hop at a time, so every hop gets the
   same checks. httpx's own follow_redirects would skip them.
"""

import ipaddress
import socket
from urllib.parse import urljoin

import httpx

MAX_REDIRECTS = 5


class BlockedURL(ValueError):
    """The URL is not allowed (bad scheme, or it points at a private address)."""


def _resolve(host: str, port: int) -> list[str]:
    """All IP addresses for host. Kept separate so tests can fake DNS."""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as e:
        raise BlockedURL(f"Couldn't find the address of {host}") from e
    return list(dict.fromkeys(info[4][0] for info in infos))  # unique, in order


def is_public_ip(ip: str) -> bool:
    """True only for addresses on the public internet.

    is_global is False for every range we must block: 127.x and ::1
    (loopback), 10.x, 172.16-31.x, 192.168.x and fc00::/7 (private),
    169.254.x and fe80:: (link-local, including the metadata server),
    0.0.0.0, 100.64.x (carrier-grade NAT) and other reserved ranges.
    """
    addr = ipaddress.ip_address(ip.split("%")[0])  # drop an IPv6 zone like %en0
    # "::ffff:127.0.0.1" is IPv4 dressed up as IPv6; judge the IPv4 part.
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    return addr.is_global and not addr.is_multicast


def check_url(url: str) -> tuple[httpx.URL, str]:
    """Check a URL is allowed. Returns (parsed URL, a public IP to connect to)."""
    try:
        parsed = httpx.URL(url)
    except httpx.InvalidURL as e:
        raise BlockedURL(f"Not a valid URL: {url}") from e
    if parsed.scheme not in ("http", "https"):
        raise BlockedURL(f"Only http and https URLs are allowed, not {parsed.scheme}://")
    if not parsed.host:
        raise BlockedURL(f"URL has no host: {url}")

    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    ips = _resolve(parsed.host, port)
    if not ips or not all(is_public_ip(ip) for ip in ips):
        raise BlockedURL(f"{parsed.host} points to a private or local address, which isn't allowed")
    return parsed, ips[0]


def _send(client: httpx.Client, method: str, url: str, **kwargs) -> httpx.Response:
    """Check url, then send one request to the checked IP (no redirects)."""
    parsed, ip = check_url(url)
    # Connect to the IP, but tell the server (Host header) and TLS (SNI and
    # certificate check) the real name, so https and virtual hosts still work.
    host_header = parsed.netloc.decode("ascii")
    headers = {**kwargs.pop("headers", {}), "Host": host_header}
    extensions = {"sni_hostname": parsed.host} if parsed.scheme == "https" else {}
    pinned = parsed.copy_with(host=ip)
    return client.request(method, pinned, headers=headers, extensions=extensions, **kwargs)


# Tests replace this with an httpx.MockTransport so nothing touches the network.
_transport: httpx.BaseTransport | None = None


def request(method: str, url: str, follow_redirects: bool = False, **kwargs) -> httpx.Response:
    """Like httpx.request, but refuses private addresses, on every redirect too."""
    with httpx.Client(transport=_transport) as client:
        for _ in range(MAX_REDIRECTS + 1):
            response = _send(client, method, url, **kwargs)
            if not (follow_redirects and response.is_redirect):
                # Report the real URL, not the pinned IP, in errors and metadata.
                response.request = httpx.Request(method, url, headers=response.request.headers)
                return response
            # Location can be relative ("/new-page"), so resolve it against
            # the URL we asked for. Then loop: the next hop is checked too.
            url = urljoin(url, response.headers["location"])
            if response.status_code == 303 or (
                response.status_code in (301, 302) and method == "POST"
            ):
                # Like browsers: these redirects turn a POST into a plain GET.
                method = "GET"
                kwargs.pop("json", None)
        raise BlockedURL(f"Too many redirects (more than {MAX_REDIRECTS})")
