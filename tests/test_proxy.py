
import asyncio
import ipaddress
import json
import logging
import socket
import ssl
from dataclasses import replace

import httpcore
import httpx
import pytest
from fastapi.testclient import TestClient

import app.main as m
import app.hls as h

USER_TOKEN = "user-secret-123456789"
OL_TOKEN = "openlist-secret-123456789"
SERVICE_TOKEN = "emby-service-secret-123456789"
REMOTE = "https://pan.example.com/d/quark/某剧/Season%2001/片😀%23%3F.mkv?sign=EXPIRED"
DIRECT = "https://cdn.example.net/movie.mkv?sign=new-signature"
MANIFEST = "https://cdn.example.net/vod/main.m3u8?sign=fresh"
S = m.Settings("http://emby/emby", "http://ol", OL_TOKEN,
               (("https", "pan.example.com", 443),), service_token=SERVICE_TOKEN, direct_verified=True)
URL = "/emby/videos/2777/original.strm?MediaSourceId=source&api_key=" + USER_TOKEN
VOD = "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:5\n#EXTINF:5,\nmedia-0.ts\n#EXTINF:5,\nmedia-1.ts\n#EXT-X-ENDLIST\n"


@pytest.fixture
def rig(monkeypatch):
    calls, cdn_calls = [], []
    source = {"Id": "source", "ItemId": "2777", "Path": REMOTE}
    responses = {
        "/emby/Auth/Keys": {"Items": [{"AccessToken": SERVICE_TOKEN}], "TotalRecordCount": 1},
        "/emby/Sessions": [{"UserId": "user", "DeviceId": "device"}],
        "/emby/Items": {"Items": [{"Id": "2777", "IsFolder": False, "MediaSources": [source]}]},
        "/emby/Items/2777/PlaybackInfo": {"MediaSources": [source]},
        "/api/fs/get": {"code": 200, "data": {"is_dir": False, "raw_url": DIRECT, "provider": "QuarkTV", "header": ""}},
        "manifest": VOD,
    }

    async def resolve(self, host, port, **kwargs):
        try: ip = str(ipaddress.ip_address(host))
        except ValueError: ip = "127.0.0.1" if host == "localhost" else "8.8.8.8"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]
    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", resolve)

    def upstream(request):
        calls.append(request)
        if request.url.host == "emby":
            expected = USER_TOKEN if request.url.path.endswith("/Sessions") else SERVICE_TOKEN
            if request.headers.get("X-Emby-Token") != expected:
                return httpx.Response(401)
            assert "authorization" not in request.headers
            assert request.method == "GET"
        else:
            assert request.headers["Authorization"] == OL_TOKEN
        value = responses[request.url.path]
        if callable(value): value = value(request)
        if isinstance(value, Exception): raise value
        return value if isinstance(value, httpx.Response) else httpx.Response(200, json=value)

    def cdn(request):
        cdn_calls.append(request)
        assert not any(k in request.headers for k in ("authorization", "x-emby-token", "cookie", "range"))
        assert request.method == "GET"
        value = responses.get("cdn")
        if callable(value): return value(request)
        if isinstance(value, Exception): raise value
        if isinstance(value, httpx.Response): return value
        assert request.url.path.endswith(".m3u8"), "proxy must not fetch a segment/key/init"
        return httpx.Response(200, text=responses["manifest"],
                              headers={"content-type": "application/vnd.apple.mpegurl"})
    with TestClient(m.create_app(S, httpx.MockTransport(upstream), httpx.MockTransport(cdn)),
                    follow_redirects=False) as client:
        yield client, responses, source, calls, cdn_calls


def enable_hls(rig, **changes):
    client, r, *_ = rig
    r["/api/fs/get"]["data"]["raw_url"] = MANIFEST
    client.app.state.service.s = replace(S, hls_compat=True, **changes)
    return client


@pytest.mark.parametrize("method", ["GET", "HEAD"])
@pytest.mark.parametrize("prefix", ["/emby", ""])
def test_redirect_and_old_sign(rig, method, prefix):
    c, _, _, calls, cdn = rig
    result = c.request(method, URL.replace("/emby/videos", prefix + "/videos"), headers={"Range": "bytes=100-200"})
    assert result.status_code == 302 and result.headers["location"] == DIRECT
    assert result.headers["cache-control"] == "no-store" and result.content == b""
    assert len(calls) == 5 and not cdn
    assert json.loads(calls[-1].content)["path"] == "/quark/某剧/Season 01/片😀#?.mkv"
    assert all(x.url.host != "pan.example.com" for x in calls)
    assert all(x.method == "GET" for x in calls if x.url.host == "emby")


@pytest.mark.parametrize("headers,query", [
    ({"X-Emby-Token": USER_TOKEN}, ""),
    ({"X-MediaBrowser-Token": USER_TOKEN}, "DeviceId=device"),
    ({"Authorization": f'Emby Token="{USER_TOKEN}", DeviceId="device"'}, ""),
    ({"X-Emby-Authorization": f'MediaBrowser Token="{USER_TOKEN}"'}, ""),
    ({}, f"X-Emby-Token={USER_TOKEN}"),
])
def test_credentials_without_required_device(rig, headers, query):
    assert rig[0].get("/videos/2777/original.mkv?" + query, headers=headers).status_code == 302


def test_missing_ambiguous_credentials(rig):
    c, _, _, calls, _ = rig
    assert c.get("/videos/2777/original.mp4").status_code == 401
    assert c.get(URL, headers={"X-Emby-Token": "other"}).status_code == 401
    assert not calls


@pytest.mark.parametrize("status", [401, 403])
def test_invalid_expired_revoked_no_cache(rig, status):
    c, r, _, calls, _ = rig
    assert c.get(URL).status_code == 302
    r["/emby/Sessions"] = httpx.Response(status, text=OL_TOKEN)
    result = c.get(URL)
    assert result.status_code == 403 and "location" not in result.headers
    assert sum(x.url.host == "ol" for x in calls) == 1


def test_permissions_and_multiple_admins_are_not_queried(rig):
    c, r, src, calls, _ = rig
    r["/emby/Sessions"] = [{"UserId": "admin"}, {"UserId": "other", "AdditionalUsers": ["third"]}]
    src.update(SupportsDirectPlay=False, SupportsDirectStream=False)
    assert c.get(URL + "&UserId=anything").status_code == 302
    assert not any("/Users/" in x.url.path for x in calls)


@pytest.mark.parametrize("key", [USER_TOKEN, USER_TOKEN.upper()])
def test_api_key_not_user(rig, key):
    c, r, *_ = rig
    r["/emby/Auth/Keys"] = {"Items": [{"AccessToken": key}], "TotalRecordCount": 1}
    expected = 401 if key == USER_TOKEN else 302
    assert c.get(URL).status_code == expected


@pytest.mark.parametrize("variant", ["hex", "upper", "hyphen"])
def test_api_key_canonical_forms(rig, variant):
    c, r, *_ = rig
    key = "0123456789abcdef0123456789abcdef"
    r["/emby/Auth/Keys"] = {"Items": [{"AccessToken": key}], "TotalRecordCount": 1}
    token = key if variant == "hex" else key.upper() if variant == "upper" else "01234567-89ab-cdef-0123-456789abcdef"
    assert c.get(URL.replace(USER_TOKEN, token)).status_code == 401


@pytest.mark.parametrize("records", [[], {}, {"Items": [], "TotalRecordCount": 1},
    {"Items": [], "TotalRecordCount": True}, {"Items": [], "TotalRecordCount": 257},
    {"Items": [{}], "TotalRecordCount": 1}])
def test_unknown_key_list_fails(rig, records):
    c, r, _, calls, _ = rig
    r["/emby/Auth/Keys"] = records
    assert c.get(URL).status_code in (403, 503)
    assert not any(x.url.host == "ol" for x in calls)


@pytest.mark.parametrize("case", ["absent", "folder", "wrong_source", "duplicate_source", "opening", "headers", "bad_owner", "wrong_path"])
def test_source_structure(rig, case):
    c, r, src, _, _ = rig
    if case == "absent": r["/emby/Items"]["Items"] = []
    if case == "folder": r["/emby/Items"]["Items"][0]["IsFolder"] = True
    if case == "wrong_source": r["/emby/Items/2777/PlaybackInfo"]["MediaSources"] = [{"Id": "different"}]
    if case == "duplicate_source": r["/emby/Items/2777/PlaybackInfo"]["MediaSources"].append(dict(src))
    if case == "opening": src["RequiresOpening"] = True
    if case == "headers": src["RequiredHttpHeaders"] = {"Cookie": "secret"}
    if case == "bad_owner": src["ItemId"] = "../other"
    if case == "wrong_path": r["/emby/Items/2777/PlaybackInfo"]["MediaSources"] = [dict(src, Path=REMOTE + "wrong")]
    assert c.get(URL).status_code in (403, 404, 422)


def test_linked_source_and_default_selection(rig):
    c, r, src, calls, _ = rig
    linked = dict(src, Id="linked", ItemId="other", Path=REMOTE.replace("某剧", "其他版本"))
    r["/emby/Items/2777/PlaybackInfo"]["MediaSources"].append(linked)
    original = r["/emby/Items"]
    r["/emby/Items"] = lambda request: (
        {"Items": [{"Id": "other", "IsFolder": False, "MediaSources": [linked]}]}
        if request.url.params["Ids"] == "other" else original)
    assert c.get(URL.replace("MediaSourceId=source", "MediaSourceId=linked")).status_code == 302
    assert c.get(URL.replace("MediaSourceId=source&", "")).status_code == 302
    assert any(x.url.params.get("Ids") == "other" for x in calls)


@pytest.mark.parametrize("value,status", [
    (httpx.ReadTimeout("secret upstream body"), 504), (httpx.Response(200, text="not json"), 502),
    (httpx.Response(302, headers={"Location": "http://127.0.0.1/secret"}), 502),
    ({"code": 403, "message": OL_TOKEN}, 502),
    ({"code": 200, "data": {"is_dir": True, "raw_url": DIRECT}}, 502),
    ({"code": 200, "data": {"is_dir": False, "provider": "QuarkTV"}}, 502),
    ({"code": 200, "data": {"is_dir": False, "raw_url": DIRECT, "provider": "other"}}, 502),
    ({"code": 200, "data": {"is_dir": False, "raw_url": DIRECT, "provider": "QuarkTV", "header": {}}}, 502),
    ([], 502),
])
def test_upstream_failures(rig, value, status, caplog):
    c, r, *_ = rig
    r["/api/fs/get"] = value
    result = c.get(URL)
    assert result.status_code == status
    assert all(x not in result.text + str(result.headers) + caplog.text
               for x in (USER_TOKEN, SERVICE_TOKEN, OL_TOKEN, "EXPIRED", "secret upstream body"))


@pytest.mark.parametrize("path,expected", [
    ("/d/中文/Season 01/😀.mkv", "/中文/Season 01/😀.mkv"),
    ("/d/a%20b/%E4%B8%AD.mkv", "/a b/中.mkv"),
    ("/d/a%2520b/100%25.mkv", "/a%20b/100%.mkv"),
    ("/d/a/d/d.mkv", "/a/d/d.mkv"),
    ("/d/a%23b%3Fc.mkv?sign=old", "/a#b?c.mkv"),
])
def test_path_exact_once(path, expected):
    assert m.openlist_path("https://pan.example.com" + path, S.origins) == expected


@pytest.mark.parametrize("url", [
    "https://pan.example.com.evil/d/a", "https://pan.example.com@evil/d/a",
    "http://pan.example.com/d/a", "https://pan.example.com:444/d/a",
    "https://pan.example.com/x/d/a", "https://pan.example.com/d/../a",
    "https://pan.example.com/d/%2e%2e/a", "https://pan.example.com/d/a%2f..%2fb",
    "https://pan.example.com/d/%00a", "https://pan.example.com/d/a%5cb",
    "https://pan.example.com/d/%FF", "https://pan.example.com/d/a%2",
])
def test_bad_paths(url):
    with pytest.raises(m.Denied): m.openlist_path(url, S.origins)


@pytest.mark.parametrize("url", ["http://cdn.example.net/a", "https://127.0.0.1/a",
    "https://10.0.0.1/a", "https://169.254.169.254/a", "https://[::1]/a",
    "https://pan.example.com/d/a", "https://x:pass@cdn.example.net/a"])
def test_dangerous_targets(rig, url):
    c, r, *_ = rig
    r["/api/fs/get"]["data"]["raw_url"] = url
    assert c.get(URL).status_code in (403, 502)


def test_strm_mapping(tmp_path):
    root = tmp_path / "strm"; root.mkdir()
    (root / "a.strm").write_text(REMOTE, encoding="utf-8")
    mapping = ({"emby": "/media", "local": str(root)},)
    assert m.read_strm("/media/a.strm", mapping) == REMOTE
    for path in ("/media/../a.strm", "/media-other/a.strm", "/media/a.mkv"):
        with pytest.raises(m.Denied): m.read_strm(path, mapping)
    if __import__("os").name == "nt": return
    (root / "link.strm").symlink_to(root / "a.strm")
    with pytest.raises(m.Denied): m.read_strm("/media/link.strm", mapping)


@pytest.mark.parametrize("method", ["GET", "HEAD"])
def test_hls_full_manifest_and_head(rig, method):
    c = enable_hls(rig)
    result = c.request(method, URL, headers={"Range": "bytes=0-1", "Cookie": "client-secret"})
    assert result.status_code == 200 and result.headers["cache-control"] == "no-store"
    assert result.headers["content-type"] == "application/vnd.apple.mpegurl"
    assert "location" not in result.headers
    if method == "GET":
        assert "https://cdn.example.net/vod/media-0.ts" in result.text
        assert result.text.endswith("#EXT-X-ENDLIST\n")
        assert int(result.headers["content-length"]) == len(result.content)
    else:
        assert not result.content and int(result.headers["content-length"]) > 0
    assert len(rig[4]) == 1


def test_hls_mode_off_and_mp4_still_redirect(rig):
    c, r, *_ = rig
    r["/api/fs/get"]["data"]["raw_url"] = MANIFEST
    assert c.get(URL).status_code == 302 and not rig[4]
    c.app.state.service.s = replace(S, hls_compat=True)
    r["/api/fs/get"]["data"]["raw_url"] = DIRECT
    assert c.get(URL).status_code == 302 and not rig[4]


def test_hls_keys_init_and_encoded_names(rig):
    c = enable_hls(rig)
    rig[1]["manifest"] = ('#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="../keys/key.bin?sign=fresh"\n'
        '#EXT-X-MAP:URI="init.mp4"\n#EXTINF:5,\n子目录/片😀%20.ts?sign=cdn\n#EXT-X-ENDLIST\n')
    result = c.get(URL)
    assert result.status_code == 200
    assert 'URI="https://cdn.example.net/keys/key.bin?sign=fresh"' in result.text
    assert 'URI="https://cdn.example.net/vod/init.mp4"' in result.text
    assert "%E5%AD%90%E7%9B%AE%E5%BD%95" in result.text and "%2520" not in result.text
    assert len(rig[4]) == 1


@pytest.mark.parametrize("reference", ["http://example.net/a.ts", "https://127.0.0.1/a.ts",
    "//169.254.169.254/a.ts", "https://localhost/a.ts", "file:///etc/passwd",
    "data:text/plain,test", "https://user:password@cdn.example.net/a.ts", "nested.m3u8"])
def test_hls_unsafe_references(rig, reference):
    c = enable_hls(rig);rig[1]["manifest"] = VOD.replace("media-0.ts", reference)
    assert c.get(URL).status_code in (403, 502)


@pytest.mark.parametrize("manifest", [
    "not a playlist", VOD.replace("#EXT-X-ENDLIST\n", ""), "#EXTM3U\n#EXT-X-ENDLIST\n",
    '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\nchild.m3u8\n#EXT-X-ENDLIST\n',
    VOD.replace("#EXT-X-VERSION:3", '#EXT-X-PART:URI="part.ts"'),
    VOD.replace("media-0.ts", USER_TOKEN + ".ts"),
    VOD.replace("media-0.ts", SERVICE_TOKEN + ".ts"),
    VOD.replace("media-0.ts", OL_TOKEN + ".ts"),
    VOD.replace("#EXT-X-VERSION:3", '#EXT-X-KEY:METHOD=SAMPLE-AES,URI="key"'),
])
def test_hls_bad_or_unsupported_manifest(rig, manifest, caplog):
    c = enable_hls(rig);rig[1]["manifest"] = manifest
    result = c.get(URL)
    assert result.status_code in (403, 502)
    visible = result.text + str(result.headers) + caplog.text
    assert all(t not in visible for t in (USER_TOKEN, SERVICE_TOKEN, OL_TOKEN, "sign=fresh"))


@pytest.mark.parametrize("response", [
    httpx.Response(401, text="private error"),
    httpx.Response(200, text=VOD, headers={"content-type": "video/mp2t"}),
    httpx.Response(200, text=VOD, headers={"content-type": "application/vnd.apple.mpegurl", "content-length": "99999999"}),
    httpx.Response(200, content=b"\xff", headers={"content-type": "application/vnd.apple.mpegurl"}),
    httpx.ReadTimeout("signed URL omitted"),
])
def test_hls_upstream_errors(rig, response):
    c = enable_hls(rig);rig[1]["cdn"] = response
    assert c.get(URL).status_code in (502, 504)


def test_hls_final_redirect_base_and_no_cookies(rig):
    c = enable_hls(rig)
    def cdn(request):
        if request.url.path == "/vod/main.m3u8":
            return httpx.Response(302, headers={"Location": "/new/location.m3u8", "Set-Cookie": "secret=do-not-forward"})
        return httpx.Response(200, text=VOD, headers={"content-type": "application/vnd.apple.mpegurl"})
    rig[1]["cdn"] = cdn
    result = c.get(URL)
    assert result.status_code == 200 and "https://cdn.example.net/new/media-0.ts" in result.text
    assert len(rig[4]) == 2


@pytest.mark.parametrize("location", ["https://127.0.0.1/a", "http://cdn.example.net/a", MANIFEST])
def test_hls_redirect_ssrf_and_loop(rig, location):
    c = enable_hls(rig, hls_max_redirects=1)
    rig[1]["cdn"] = lambda _: httpx.Response(302, headers={"Location": location})
    assert c.get(URL).status_code == 502
    assert len(rig[4]) <= 2


def test_hls_size_and_reference_caps(rig):
    c = enable_hls(rig, hls_max_references=1)
    assert c.get(URL).status_code == 502
    c.app.state.service.s = replace(S, hls_compat=True, hls_max_bytes=50)
    assert c.get(URL).status_code == 502


def test_hls_auth_checked_every_request(rig):
    c = enable_hls(rig)
    assert c.get(URL).status_code == 200
    rig[1]["/emby/Sessions"] = httpx.Response(401)
    assert c.get(URL).status_code == 403
    assert len(rig[4]) == 1


def test_health_routes_and_gate(rig):
    c, r, _, calls, _ = rig
    assert c.get("/healthz").status_code == 200 and not calls
    for route in ("/Items/2777/PlaybackInfo", "/emby/videos/2777/master.m3u8", "/api/fs/get", "/Auth/Keys"):
        assert c.get(route).status_code == 404
    c.app.state.service.s = replace(S, direct_verified=False)
    assert c.get(URL).status_code == 503


def test_configuration(monkeypatch):
    for key,value in {"EMBY_URL": S.emby, "OPENLIST_URL": S.openlist, "OPENLIST_TOKEN": OL_TOKEN,
                      "OPENLIST_ORIGINS": "https://pan.example.com", "EMBY_SERVICE_TOKEN": SERVICE_TOKEN}.items():
        monkeypatch.setenv(key,value)
    assert m.Settings.env().hls_compat is False
    monkeypatch.setenv("HLS_COMPAT_MODE","true")
    assert m.Settings.env().hls_compat is True
    for value in ("wrong", "99999999", "-1"):
        monkeypatch.setenv("HLS_MAX_BYTES",value)
        with pytest.raises(RuntimeError):m.Settings.env()
    monkeypatch.delenv("HLS_MAX_BYTES")
    monkeypatch.delenv("EMBY_SERVICE_TOKEN")
    with pytest.raises(RuntimeError) as e:m.Settings.env()
    assert SERVICE_TOKEN not in str(e.value)


def test_backend_pins_ip_and_preserves_tls_sni(monkeypatch):
    dials, tls, writes = [], [], []
    class Stream:
        def __init__(self):self.data=b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n"
        async def read(self,max_bytes,timeout=None):
            data,self.data=self.data,b"";return data
        async def write(self,buffer,timeout=None):writes.append(buffer)
        async def aclose(self):pass
        def get_extra_info(self,info):return None
        async def start_tls(self,ssl_context,server_hostname=None,timeout=None):
            assert ssl_context.verify_mode == ssl.CERT_REQUIRED
            tls.append(server_hostname);return self
    class Backend:
        async def connect_tcp(self,host,port,timeout=None,local_address=None,socket_options=None):
            dials.append(host);return Stream()
    async def ips(host,port,allowlist):return ("8.8.8.8",)
    monkeypatch.setattr(h,"public_addresses",ips)
    monkeypatch.setattr(httpcore,"AnyIOBackend",Backend)
    async def run():
        async with httpx.AsyncClient(transport=h.public_transport(S)) as c:
            assert (await c.get("https://cdn.example.net/main.m3u8")).status_code == 200
    asyncio.run(run())
    assert dials == ["8.8.8.8"] and tls == ["cdn.example.net"]
    assert b"Host: cdn.example.net" in b"".join(writes)


def test_backend_rebinding_blocks_before_dial(monkeypatch):
    async def denied(*args):raise m.Denied("direct_address_not_public",502)
    monkeypatch.setattr(h,"public_addresses",denied)
    async def run():
        backend=h.PublicBackend(())
        with pytest.raises(m.Denied):await backend.connect_tcp("cdn.example.net",443)
    asyncio.run(run())
