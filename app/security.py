"""URL validation shared by redirects and the manifest-only HTTP client."""
import asyncio
import ipaddress
import socket
from urllib.parse import urlsplit


class Denied(Exception):
    def __init__(self, code, status=403):
        self.code, self.status = code, status


def web_url(value):
    try:
        u = urlsplit(value)
        if (value != value.strip() or u.scheme not in {"http", "https"} or not u.hostname
                or u.username or u.password or u.fragment or " " in u.netloc or "\\" in value
                or any(ord(c) < 32 or ord(c) == 127 for c in value)):
            raise ValueError()
        _ = u.port
        return u
    except (ValueError, TypeError, AttributeError):
        raise Denied("invalid_url") from None


def origin(u):
    return u.scheme.lower(), u.hostname.lower(), u.port or (443 if u.scheme == "https" else 80)


async def public_addresses(host, port, allowlist):
    host = host.lower()
    if allowlist and not any(host == h or (h.startswith("*.") and host.endswith(h[1:])
                                          and host != h[2:]) for h in allowlist):
        raise Denied("direct_host_not_allowed", 502)
    try:
        addresses = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
        ips = tuple(dict.fromkeys(a[4][0].split("%")[0] for a in addresses))
    except OSError:
        raise Denied("direct_dns_failed", 502) from None
    if not ips or any(not ipaddress.ip_address(ip).is_global for ip in ips):
        raise Denied("direct_address_not_public", 502)
    return ips


async def public_target(value, allowlist):
    u = web_url(value)
    if u.scheme != "https":
        raise Denied("direct_https_required", 502)
    await public_addresses(u.hostname, u.port or 443, allowlist)
    return value
