"""Bounded VOD manifest rewriting. Never fetch a segment, key or init section."""
import re
from urllib.parse import unquote, urljoin, urlsplit

import httpcore
import httpx

from .security import Denied, origin, public_addresses, public_target, web_url


class PublicBackend(httpcore.AsyncNetworkBackend):
    """Resolve at connect time, then dial the validated IP with original TLS SNI."""
    def __init__(self, allowlist):
        self.allowlist = allowlist
        self.backend = httpcore.AnyIOBackend()

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        ips = await public_addresses(host, port, self.allowlist)
        # httpcore retains the original origin and TLS server_hostname. Its
        # pool is keyed by the original host, rather than the resolved IP.
        return await self.backend.connect_tcp(ips[0], port, timeout, local_address, socket_options)

    async def connect_unix_socket(self, *args, **kwargs):
        raise Denied("hls_unix_socket_forbidden", 502)

    async def sleep(self, seconds):
        await self.backend.sleep(seconds)


def public_transport(settings):
    transport = httpx.AsyncHTTPTransport(
        trust_env=False,
        limits=httpx.Limits(max_connections=settings.concurrency,
                           max_keepalive_connections=settings.concurrency))
    # httpx/httpcore versions are locked. This is the sole private API adapter;
    # its DNS-rebinding and TLS-origin behavior has explicit regression tests.
    transport._pool._network_backend = PublicBackend(settings.target_hosts)
    return transport


async def rewrite_manifest(text, base, settings, secrets):
    if len(text.encode("utf-8")) > settings.hls_max_bytes:
        raise Denied("hls_manifest_too_large", 502)
    lines = text.splitlines()
    if not lines or lines[0] != "#EXTM3U" or "#EXT-X-ENDLIST" not in lines:
        raise Denied("hls_vod_required", 502)
    if any(ord(c) < 32 and c not in "\r\n\t" or ord(c) == 127 for c in text):
        raise Denied("hls_invalid_manifest", 502)
    if any(secret and (secret in text or secret in unquote(text)) for secret in secrets):
        raise Denied("credential_reflection", 502)
    unsupported = (
        "#EXT-X-STREAM-INF:", "#EXT-X-I-FRAME-STREAM-INF:", "#EXT-X-MEDIA:",
        "#EXT-X-SESSION-KEY:", "#EXT-X-DEFINE:", "#EXT-X-PART:",
        "#EXT-X-PRELOAD-HINT:", "#EXT-X-RENDITION-REPORT:", "#EXT-X-CONTENT-STEERING:",
    )
    if any(line.startswith(unsupported) for line in lines):
        raise Denied("hls_playlist_not_supported", 502)
    checked = set()
    count = 0
    media = 0

    async def absolute(value):
        nonlocal count
        count += 1
        if count > settings.hls_max_references or not value or "{$" in value:
            raise Denied("hls_invalid_reference", 502)
        target = urljoin(base, value)
        u = web_url(target)
        if origin(u) in settings.origins:
            raise Denied("hls_openlist_reference_not_allowed", 502)
        if u.path.lower().endswith(".m3u8"):
            raise Denied("hls_nested_playlist_not_supported", 502)
        if any(secret and (secret in target or secret in unquote(target)) for secret in secrets):
            raise Denied("credential_reflection", 502)
        # Validate every emitted host; repeated references share one DNS check
        # within this request only. No video/key/init requests are performed.
        host = (u.scheme, u.hostname, u.port)
        if host not in checked:
            await public_target(target, settings.target_hosts)
            checked.add(host)
        return str(httpx.URL(target))

    output = []
    for line in lines:
        if line.startswith("#EXT-X-KEY:"):
            method = re.search(r"(?:[:,])METHOD=([^,]+)", line)
            if not method or method[1] not in {"AES-128", "NONE"}:
                raise Denied("hls_encryption_not_supported", 502)
            if (method[1] == "AES-128") != ("URI=" in line):
                raise Denied("hls_invalid_reference", 502)
        if not line:
            output.append(line)
        elif not line.startswith("#"):
            media += 1
            output.append(await absolute(line))
        elif "URI=" in line:
            if not line.startswith(("#EXT-X-KEY:", "#EXT-X-MAP:")):
                raise Denied("hls_uri_tag_not_supported", 502)
            if line.startswith("#EXT-X-KEY:") and not re.search(r"(?:[:,])METHOD=(?:AES-128|NONE)(?:,|$)", line):
                raise Denied("hls_encryption_not_supported", 502)
            matches = list(re.finditer(r'(?<=[,:])URI="([^"\r\n]*)"', line))
            if len(matches) != 1 or line.count("URI=") != 1:
                raise Denied("hls_invalid_reference", 502)
            match = matches[0]
            output.append(line[:match.start(1)] + await absolute(match[1]) + line[match.end(1):])
        else:
            output.append(line)
    if not media:
        raise Denied("hls_empty_playlist", 502)
    result = ("\n".join(output) + "\n").encode("utf-8")
    if len(result) > settings.hls_max_bytes:
        raise Denied("hls_manifest_too_large", 502)
    return result


async def fetch_manifest(client, target, settings, secrets):
    """Only explicit .m3u8 targets; bounded redirects, revalidate every hop."""
    for hop in range(settings.hls_max_redirects + 1):
        await public_target(target, settings.target_hosts)
        if any(secret and (secret in target or secret in unquote(target)) for secret in secrets):
            raise Denied("credential_reflection", 502)
        request = client.build_request("GET", target, headers={"Accept-Encoding": "identity"})
        # The pool never sends the caller's headers. Also suppress any cookies
        # acquired on a prior API/manifest response.
        request.headers.pop("cookie", None)
        request.headers.pop("authorization", None)
        try:
            response = await client.send(request, stream=True, follow_redirects=False)
            try:
                if response.status_code in (301, 302, 303, 307, 308):
                    if hop == settings.hls_max_redirects or not response.headers.get("location"):
                        raise Denied("hls_redirect_limit", 502)
                    target = urljoin(target, response.headers["location"])
                    continue
                if response.status_code != 200:
                    raise Denied("hls_upstream_http_error", 502)
                if response.headers.get("content-encoding", "identity").lower() != "identity":
                    raise Denied("hls_encoded_response", 502)
                mime = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                if mime not in {"application/vnd.apple.mpegurl", "application/x-mpegurl", "audio/mpegurl", "audio/x-mpegurl"}:
                    raise Denied("hls_content_type_invalid", 502)
                length = response.headers.get("content-length")
                if length and (not length.isdecimal() or int(length) > settings.hls_max_bytes):
                    raise Denied("hls_manifest_too_large", 502)
                data = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(data) + len(chunk) > settings.hls_max_bytes:
                        raise Denied("hls_manifest_too_large", 502)
                    data.extend(chunk)
                try:
                    text = data.decode("utf-8-sig", errors="strict")
                except UnicodeError:
                    raise Denied("hls_invalid_manifest", 502) from None
                return await rewrite_manifest(text, target, settings, secrets)
            finally:
                await response.aclose()
        except httpx.TimeoutException:
            raise Denied("hls_upstream_timeout", 504) from None
        except httpx.HTTPError:
            raise Denied("hls_upstream_failure", 502) from None
    raise Denied("hls_redirect_limit", 502)
