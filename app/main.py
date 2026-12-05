"""Fail-closed redirect service. Never forwards video or caches authorization."""
import asyncio
import hmac
import ipaddress
import json
import logging
import os
import re
import socket
import stat
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlsplit

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

LOG = logging.getLogger("redirect")
ID = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
PLAY = re.compile(r"/(?:emby/)?videos/([A-Za-z0-9_-]{1,128})/original\.([A-Za-z0-9]{1,12})\Z", re.I)
AUDITED_VERSIONS = {"4.9.1.80", "4.10.3.0"}


class Denied(Exception):
    def __init__(self, code, status=403):
        self.code, self.status = code, status


def web_url(value):
    try:
        u = urlsplit(value)
        if (value != value.strip() or u.scheme not in {"http", "https"} or not u.hostname or u.username or u.password
                or u.fragment or " " in u.netloc or "\\" in value or any(ord(c) < 32 or ord(c) == 127 for c in value)):
            raise ValueError()
        _ = u.port
        return u
    except (ValueError, TypeError):
        raise Denied("invalid_url") from None


def origin(u):
    return u.scheme.lower(), u.hostname.lower(), u.port or (443 if u.scheme == "https" else 80)


@dataclass
class Settings:
    emby: str
    openlist: str
    token: str
    origins: tuple
    verified_version: str = ""
    timeout: float = 8
    concurrency: int = 16
    queue_timeout: float = 0.2
    target_hosts: tuple = ()
    mappings: tuple = ()
    max_json: int = 1048576
    direct_verified: bool = False

    @classmethod
    def env(cls):
        try:
            values = [os.environ[k].strip() for k in ("EMBY_URL", "OPENLIST_URL", "OPENLIST_TOKEN", "OPENLIST_ORIGINS")]
            if not all(values):
                raise ValueError()
            emby, ol, token, origins = values
            for base in (emby, ol):
                if web_url(base).query:
                    raise ValueError()
            allowed = []
            for value in origins.split(","):
                u = web_url(value.strip())
                if u.path not in ("", "/") or u.query:
                    raise ValueError()
                allowed.append(origin(u))
            mappings = json.loads(os.getenv("STRM_PATH_MAPPINGS", "[]"))
            if not isinstance(mappings, list):
                raise ValueError()
            for m in mappings:
                if set(m) != {"emby", "local"} or not m["emby"] or not Path(m["local"]).is_absolute():
                    raise ValueError()
            s = cls(emby.rstrip("/"), ol.rstrip("/"), token, tuple(allowed),
                    os.getenv("EMBY_AUTH_VERIFIED_VERSION", ""), float(os.getenv("UPSTREAM_TIMEOUT", "8")),
                    int(os.getenv("MAX_CONCURRENCY", "16")), float(os.getenv("QUEUE_TIMEOUT", "0.2")),
                    tuple(h.strip().lower() for h in os.getenv("DIRECT_HOST_ALLOWLIST", "").split(",") if h.strip()), tuple(mappings))
            if not (0 < s.timeout <= 120 and 1 <= s.concurrency <= 256 and 0 < s.queue_timeout <= 5):
                raise ValueError()
            flag = os.getenv("OPENLIST_DIRECT_VERIFIED", "false").lower()
            if flag not in {"true", "false"}:
                raise ValueError()
            s.direct_verified = flag == "true"
            return s
        except (KeyError, ValueError, TypeError, Denied):
            raise RuntimeError("配置无效：检查必填项、URL、数值范围、STRM_PATH_MAPPINGS；不输出配置值") from None


def credentials(request):
    tokens, devices = [], []
    for key, value in request.query_params.multi_items():
        if key.lower() in {"api_key", "x-emby-token"}:
            tokens.append(value)
        if key.lower() == "deviceid":
            devices.append(value)
    for name in ("x-emby-token", "x-mediabrowser-token"):
        tokens.extend(request.headers.getlist(name))
    for name in ("authorization", "x-emby-authorization"):
        for header in request.headers.getlist(name):
            if not re.match(r"^(Emby|MediaBrowser)\s+", header, re.I):
                raise Denied("unsupported_authorization", 401)
            pairs = re.findall(r'(\w+)="([^"\r\n]*)"', header)
            tokens.extend(v for k, v in pairs if k.lower() == "token")
            devices.extend(v for k, v in pairs if k.lower() == "deviceid")
    if not tokens or any(not t or len(t) > 1024 or not re.fullmatch(r"[A-Za-z0-9._~-]+", t) for t in tokens):
        raise Denied("credentials_required", 401)
    if len(set(tokens)) != 1 or len(set(devices)) > 1:
        raise Denied("ambiguous_credentials", 401)
    device = devices[0] if devices else ""
    if not ID.fullmatch(device):
        raise Denied("device_id_required", 401)
    return tokens[0], device


def openlist_path(value, allowed):
    u = web_url(value)
    if origin(u) not in allowed or not u.path.startswith("/d/"):
        raise Denied("strm_origin_not_allowed")
    encoded = u.path[2:]
    if re.search(r"%(?![0-9a-fA-F]{2})", encoded):
        raise Denied("malformed_path")
    try:
        path = unquote(encoded, encoding="utf-8", errors="strict")
    except UnicodeError:
        raise Denied("malformed_path") from None
    if (any(ord(c) < 32 or ord(c) == 127 for c in path) or "\\" in path
            or any(p in {"", ".", ".."} for p in path[1:].split("/"))):
        raise Denied("unsafe_path")
    return path


def read_strm(path, mappings):
    for m in sorted(mappings, key=lambda x: len(x["emby"]), reverse=True):
        prefix = m["emby"].rstrip("/\\")
        if not path.startswith(prefix + "/"):
            continue
        parts = path[len(prefix) + 1:].split("/")
        if any(p in {"", ".", ".."} or "\\" in p for p in parts):
            raise Denied("unsafe_strm_path")
        try:
            root = Path(m["local"]).resolve(strict=True)
            cursor = root
            for part in parts:
                cursor = cursor / part
                if cursor.is_symlink():
                    raise Denied("strm_symlink")
            real = cursor.resolve(strict=True)
            if not real.is_relative_to(root) or real.suffix.lower() != ".strm":
                raise Denied("unsafe_strm_path")
            # Walk directory descriptors with O_NOFOLLOW. A host-side symlink
            # swap between resolve() and open() cannot escape the mounted tree.
            if not hasattr(os, "O_NOFOLLOW") or os.open not in os.supports_dir_fd:
                raise Denied("strm_platform_not_supported", 422)
            directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                for part in parts[:-1]:
                    child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
                    os.close(directory)
                    directory = child
                fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            finally:
                os.close(directory)
            with os.fdopen(fd, "rb") as f:
                info = os.fstat(f.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_size > 16384:
                    raise Denied("invalid_strm")
                data = f.read(16385).decode("utf-8-sig").strip()
            if len(data.splitlines()) != 1:
                raise Denied("invalid_strm")
            return data
        except (OSError, UnicodeError):
            raise Denied("strm_unavailable", 422) from None
    raise Denied("strm_mapping_required", 422)


async def public_target(value, allowlist):
    u = web_url(value)
    if u.scheme != "https":
        raise Denied("direct_https_required", 502)
    host = u.hostname.lower()
    if allowlist and not any(host == h or (h.startswith("*.") and host.endswith(h[1:]) and host != h[2:]) for h in allowlist):
        raise Denied("direct_host_not_allowed", 502)
    try:
        addresses = await asyncio.get_running_loop().getaddrinfo(host, u.port or 443, type=socket.SOCK_STREAM)
    except OSError:
        raise Denied("direct_dns_failed", 502) from None
    if not addresses or any(not ipaddress.ip_address(a[4][0].split("%")[0]).is_global for a in addresses):
        raise Denied("direct_address_not_public", 502)
    return value


class Service:
    def __init__(self, settings, client):
        self.s, self.client = settings, client

    async def api(self, method, base, endpoint, token, *, params=None, body=None, forbidden_is_none=False):
        try:
            headers = {"X-Emby-Token": token} if base == self.s.emby else {"Authorization": token}
            async with self.client.stream(method, base + endpoint, params=params, json=body, headers=headers) as response:
                if response.status_code == 403 and forbidden_is_none:
                    return None
                if response.status_code in (401, 403):
                    raise Denied("upstream_denied", 403)
                if response.status_code != 200:
                    raise Denied("upstream_http_error", 502)
                data = bytearray()
                async for chunk in response.aiter_bytes():
                    data.extend(chunk)
                    if len(data) > self.s.max_json:
                        raise Denied("upstream_response_too_large", 502)
                result = json.loads(data)
                if not isinstance(result, (dict, list)):
                    raise ValueError()
                return result
        except httpx.TimeoutException:
            raise Denied("upstream_timeout", 504) from None
        except (httpx.HTTPError, ValueError, UnicodeError):
            raise Denied("upstream_invalid_response", 502) from None

    @staticmethod
    def complete_records(result):
        # Both identity endpoints are bounded. Never infer uniqueness from a
        # truncated page or from an undocumented/malformed response shape.
        if not isinstance(result, dict):
            raise Denied("administrator_identity_unavailable")
        rows, total = result.get("Items"), result.get("TotalRecordCount")
        if (not isinstance(rows, list) or type(total) is not int or not 0 <= total <= 256
                or len(rows) != total or any(not isinstance(x, dict) for x in rows)):
            raise Denied("administrator_identity_unavailable")
        return rows

    async def identity(self, token, device):
        # This is the CALLER's token, never a configured administrator key.
        # Emby's Auth/Keys endpoint requires administrator authentication.
        keys = await self.api("GET", self.s.emby, "/Auth/Keys", token,
                              params={"StartIndex": 0, "Limit": 256}, forbidden_is_none=True)
        if keys is not None:
            records = self.complete_records(keys)
            for record in records:
                access = record.get("AccessToken")
                if not isinstance(access, str) or not access or not access.isascii():
                    raise Denied("administrator_identity_unavailable")
                if hmac.compare_digest(access, token):
                    raise Denied("service_key_not_user_token")
            # Auth/Keys is an administrator-only capability proof, but service
            # API keys have that capability too. The complete key list above
            # excludes those. A complete user list with EXACTLY ONE admin then
            # identifies the native admin user without trusting Session/UserId.
            # A second authenticated request also rejects a key revoked during
            # the first capability/list request. No identity result is cached.
            result = await self.api("GET", self.s.emby, "/Users/Query", token,
                                    params={"StartIndex": 0, "Limit": 256})
            users = self.complete_records(result)
            if not users or any(not isinstance(x.get("Policy"), dict)
                                or type(x["Policy"].get("IsAdministrator")) is not bool
                                or not isinstance(x.get("Id"), str) or not ID.fullmatch(x["Id"])
                                for x in users):
                raise Denied("administrator_identity_unavailable")
            admins = [x["Id"] for x in users if x["Policy"]["IsAdministrator"]]
            if len(admins) != 1:
                raise Denied("administrator_identity_ambiguous")
            return admins[0], True

        # An explicit 403 from the admin-only endpoint takes the ordinary-user
        # path. Invalid tokens (401), redirects and malformed responses never do.
        sessions = await self.api("GET", self.s.emby, "/Sessions", token)
        if (not isinstance(sessions, list) or not sessions
                or any(not isinstance(x, dict) or not x.get("UserId") or x.get("AdditionalUsers") for x in sessions)):
            raise Denied("identity_unavailable")
        users = {x["UserId"] for x in sessions}
        if (len(users) != 1 or not ID.fullmatch(next(iter(users)) or "")
                or not any(x.get("DeviceId") == device for x in sessions)):
            raise Denied("identity_unavailable")
        return next(iter(users)), False

    async def redirect(self, request, item):
        token, device = credentials(request)
        s = self.s
        if s.verified_version not in AUDITED_VERSIONS:
            raise Denied("emby_authorization_not_verified", 503)
        if not s.direct_verified:
            raise Denied("openlist_direct_not_verified", 503)
        info = await self.api("GET", s.emby, "/System/Info/Public", token)
        if not isinstance(info, dict) or info.get("Version") != s.verified_version:
            raise Denied("emby_version_not_verified", 503)
        user, administrator = await self.identity(token, device)
        profile = await self.api("GET", s.emby, f"/Users/{user}", token)
        if not isinstance(profile, dict):
            raise Denied("identity_unavailable")
        policy = profile.get("Policy", {})
        if profile.get("Id") != user or not isinstance(policy, dict):
            raise Denied("identity_unavailable")
        if policy.get("IsDisabled") is not False:
            raise Denied("user_disabled_or_policy_unknown")
        if policy.get("EnableMediaPlayback") is not True:
            raise Denied("media_playback_not_allowed")
        if policy.get("EnableRemoteAccess") is not True:
            raise Denied("remote_access_not_allowed")
        if (policy.get("IsAdministrator") is not administrator
                or (not administrator and policy.get("EnableRemoteControlOfOtherUsers") is not False)):
            raise Denied("identity_unavailable")
        # These policies cannot be faithfully enforced after issuing a CDN URL.
        # Do not reconstruct schedules, concurrency rules, plugin authentication,
        # or untested parental/tag/subfolder access rules locally.
        for field in ("AccessSchedules", "RestrictedFeatures", "BlockedTags", "IncludeTags", "BlockUnratedItems", "ExcludedSubFolders"):
            if policy.get(field) != []:
                raise Denied("unsupported_user_policy")
        for field in ("SimultaneousStreamLimit", "RemoteClientBitrateLimit"):
            if policy.get(field) != 0:
                raise Denied("unsupported_user_policy")
        if (policy.get("MaxParentalRating") is not None or
                policy.get("AuthenticationProviderId") != "Emby.Server.Implementations.Library.DefaultAuthenticationProvider"):
            raise Denied("unsupported_user_policy")
        listing = await self.api("GET", s.emby, "/Items", token,
                                 params={"Ids": item, "Recursive": "true", "Fields": "MediaSources,Path", "Limit": "2"})
        rows = listing.get("Items") if isinstance(listing, dict) else None
        if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict) or rows[0].get("Id") != item:
            raise Denied("item_not_accessible")
        if rows[0].get("IsFolder") is not False:
            raise Denied("item_not_playable")
        values = [v for k, v in request.query_params.multi_items() if k.lower() == "mediasourceid"]
        if len(values) > 1 or (values and not ID.fullmatch(values[0])):
            raise Denied("invalid_media_source", 400)
        selected = values[0] if values else None
        # Omit UserId: playback context must be derived from the caller's token.
        playback = await self.api("POST", s.emby, f"/Items/{item}/PlaybackInfo", token,
                                  body={"MediaSourceId": selected, "EnableDirectPlay": True, "EnableDirectStream": True,
                                        "EnableTranscoding": False, "IsPlayback": True, "AutoOpenLiveStream": False})
        if not isinstance(playback, dict) or playback.get("ErrorCode"):
            raise Denied("emby_playback_denied")
        sources = playback.get("MediaSources")
        if not isinstance(sources, list) or not sources or any(not isinstance(x, dict) for x in sources):
            raise Denied("media_sources_unavailable", 422)
        matches = [x for x in sources if x.get("Id") == selected] if selected else sources
        if len(matches) != 1:
            raise Denied("media_source_mismatch")
        source = matches[0]
        if not isinstance(source.get("Id"), str) or not ID.fullmatch(source["Id"]) or source.get("ItemId", item) != item:
            raise Denied("media_source_mismatch")
        members = rows[0].get("MediaSources", [])
        if not isinstance(members, list) or not any(isinstance(x, dict) and x.get("Id") == source.get("Id") for x in members):
            raise Denied("media_source_mismatch")
        if ((source.get("SupportsDirectPlay") is not True and source.get("SupportsDirectStream") is not True)
                or source.get("RequiresOpening") is True or source.get("RequiredHttpHeaders")):
            raise Denied("source_not_directly_playable", 422)
        path = source.get("Path")
        if not isinstance(path, str) or not path:
            raise Denied("source_path_unavailable", 422)
        remote = path if path.startswith(("https://", "http://")) else await asyncio.to_thread(read_strm, path, s.mappings)
        file_path = openlist_path(remote, s.origins)
        result = await self.api("POST", s.openlist, "/api/fs/get", s.token,
                                body={"path": file_path, "password": ""})
        if not isinstance(result, dict):
            raise Denied("openlist_business_error", 502)
        data = result.get("data")
        if result.get("code") != 200 or not isinstance(data, dict) or data.get("is_dir") is not False:
            raise Denied("openlist_business_error", 502)
        # fs/get's `header` is HTML metadata, NOT model.Link.Header. The API
        # does not expose required download headers. Support only the audited
        # headerless QuarkTV driver, plus explicit deployment acceptance.
        if data.get("provider") != "QuarkTV":
            raise Denied("openlist_provider_not_supported", 502)
        if not isinstance(data.get("header", ""), str) or data.get("headers") or data.get("required_headers"):
            raise Denied("direct_requires_headers", 502)
        raw = data.get("raw_url")
        if not isinstance(raw, str) or not raw:
            raise Denied("direct_url_missing", 502)
        if origin(web_url(raw)) in s.origins:
            raise Denied("openlist_returned_download_url", 502)
        if any(secret in raw or secret in unquote(raw) for secret in (token, s.token)):
            raise Denied("credential_reflection", 502)
        return await asyncio.wait_for(public_target(raw, s.target_hosts), timeout=s.timeout)


def create_app(settings=None, transport=None):
    @asynccontextmanager
    async def lifespan(app):
        config = settings or Settings.env()
        LOG.setLevel(os.getenv("LOG_LEVEL", "INFO").upper())
        for name in ("httpx", "httpcore", "uvicorn.access"):
            logging.getLogger(name).disabled = True
        async with httpx.AsyncClient(timeout=config.timeout, follow_redirects=False, trust_env=False,
                                     limits=httpx.Limits(max_connections=config.concurrency, max_keepalive_connections=config.concurrency),
                                     transport=transport) as client:
            app.state.service = Service(config, client)
            app.state.slots = asyncio.Semaphore(config.concurrency)
            yield
    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/healthz")
    async def health():
        return {"status": "ok"}

    @app.api_route("/{path:path}", methods=["GET", "HEAD"])
    async def play(request: Request, path: str):
        match = PLAY.fullmatch(request.url.path)
        if not match:
            return JSONResponse({"error": "route_not_supported"}, status_code=404)
        service = request.app.state.service
        acquired = False
        try:
            try:
                await asyncio.wait_for(request.app.state.slots.acquire(), service.s.queue_timeout)
                acquired = True
            except TimeoutError:
                raise Denied("busy", 503) from None
            async with asyncio.timeout(service.s.timeout * 8):
                target = await service.redirect(request, match[1])
            return Response(status_code=302, headers={"Location": str(httpx.URL(target)), "Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})
        except (Denied, TimeoutError) as exc:
            code, status = (exc.code, exc.status) if isinstance(exc, Denied) else ("upstream_timeout", 504)
            LOG.warning("request_denied reason=%s status=%d", code, status)
            body = b"" if request.method == "HEAD" else json.dumps({"error": code}).encode()
            return Response(body, status_code=status, headers={"Cache-Control": "no-store"}, media_type="application/json")
        except Exception:
            LOG.error("request_failed reason=internal_error")
            return Response(status_code=500, headers={"Cache-Control": "no-store"})
        finally:
            if acquired:
                request.app.state.slots.release()
    return app


app = create_app()
