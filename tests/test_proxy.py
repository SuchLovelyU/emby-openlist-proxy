import asyncio
import json
import logging
import socket
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import httpx
import pytest
from fastapi.testclient import TestClient

import app.main as m

USER_TOKEN = "user-secret-123456789"
OL_TOKEN = "openlist-secret-123456789"
REMOTE = "https://pan.example.com/d/quark/某剧/Season%2001/片😀%23%3F.mkv?sign=EXPIRED"
DIRECT = "https://cdn.example.net/movie.mkv?sign=new-signature"
S = m.Settings("http://emby/emby", "http://ol", OL_TOKEN,
               (("https", "pan.example.com", 443),), "4.9.1.80", direct_verified=True)
URL = "/emby/videos/2777/original.mp4?DeviceId=device&MediaSourceId=source&api_key=" + USER_TOKEN


@pytest.fixture
def rig(monkeypatch):
    calls = []
    source = {"Id": "source", "Path": REMOTE, "SupportsDirectPlay": True}
    responses = {
        "/emby/System/Info/Public": {"Version": "4.9.1.80"},
        "/emby/Auth/Keys": httpx.Response(403),
        "/emby/Sessions": [{"UserId": "user", "DeviceId": "device"}],
        "/emby/Users/user": {"Id": "user", "Policy": {"IsDisabled": False, "EnableMediaPlayback": True, "EnableRemoteAccess": True, "IsAdministrator": False, "EnableRemoteControlOfOtherUsers": False}},
        "/emby/Items": {"Items": [{"Id": "2777", "IsFolder": False, "PlayAccess": "Full", "MediaSources": [source]}]},
        "/emby/Items/2777/PlaybackInfo": {"MediaSources": [source]},
        "/api/fs/get": {"code": 200, "data": {"is_dir": False, "raw_url": DIRECT, "provider": "QuarkTV", "header": ""}},
    }
    policy = responses["/emby/Users/user"]["Policy"]
    policy.update({k: [] for k in ("AccessSchedules", "RestrictedFeatures", "BlockedTags", "IncludeTags", "BlockUnratedItems", "ExcludedSubFolders")})
    policy.update(SimultaneousStreamLimit=0, RemoteClientBitrateLimit=0,
                  AuthenticationProviderId="Emby.Server.Implementations.Library.DefaultAuthenticationProvider")

    async def public(value, allowed):
        # Only DNS is mocked; run the actual URL/IP validation.
        loop = asyncio.get_running_loop()
        async def resolve(host, port, **kw):
            addr = host if host in {"127.0.0.1", "169.254.169.254", "10.0.0.1", "::1"} else "8.8.8.8"
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (addr, port))]
        monkeypatch.setattr(loop, "getaddrinfo", resolve)
        return await original_public(value, allowed)
    original_public = m.public_target
    monkeypatch.setattr(m, "public_target", public)

    def upstream(request):
        calls.append(request)
        value = responses[request.url.path]
        if request.url.host == "emby":
            assert request.headers["X-Emby-Token"] == USER_TOKEN
            assert "authorization" not in request.headers
        else:
            assert request.headers["Authorization"] == OL_TOKEN
            assert USER_TOKEN not in str(request.url)
        if isinstance(value, Exception):
            raise value
        return value if isinstance(value, httpx.Response) else httpx.Response(200, json=value)
    with TestClient(m.create_app(S, httpx.MockTransport(upstream)), follow_redirects=False) as client:
        yield client, responses, source, calls


@pytest.mark.parametrize("method", ["GET", "HEAD"])
@pytest.mark.parametrize("prefix", ["/emby", ""])
def test_success_and_range(rig, method, prefix):
    c, responses, source, calls = rig
    result = c.request(method, URL.replace("/emby/videos", prefix + "/videos"), headers={"Range": "bytes=100-200"})
    assert result.status_code == 302
    assert result.headers["location"] == DIRECT
    assert result.headers["cache-control"] == "no-store"
    assert result.content == b""
    assert len(calls) == 7
    assert not any("pan.example.com" in str(x.url) for x in calls)
    assert json.loads(calls[-1].content)["path"] == "/quark/某剧/Season 01/片😀#?.mkv"
    playback = json.loads(calls[-2].content)
    assert "UserId" not in playback and playback["EnableTranscoding"] is False


@pytest.mark.parametrize("headers,query", [
    ({"X-Emby-Token": USER_TOKEN}, "DeviceId=device"),
    ({"X-MediaBrowser-Token": USER_TOKEN}, "DeviceId=device"),
    ({"Authorization": f'Emby Token="{USER_TOKEN}", DeviceId="device"'}, ""),
    ({"X-Emby-Authorization": f'MediaBrowser Token="{USER_TOKEN}", DeviceId="device"'}, ""),
    ({}, f"DeviceId=device&X-Emby-Token={USER_TOKEN}"),
])
def test_credentials(rig, headers, query):
    assert rig[0].get("/videos/2777/original.mkv?" + query, headers=headers).status_code == 302


def test_missing_conflicting_credentials(rig):
    c, _, _, calls = rig
    assert c.get("/videos/2777/original.mp4").status_code == 401
    assert c.get(URL, headers={"X-Emby-Token": "other"}).status_code == 401
    assert calls == []


@pytest.mark.parametrize("status", [401, 403])
def test_invalid_expired_revoked(rig, status):
    c, r, _, calls = rig
    r["/emby/Sessions"] = httpx.Response(status, text=OL_TOKEN)
    out = c.get(URL)
    assert out.status_code == 403 and "location" not in out.headers
    assert len(calls) == 3


@pytest.mark.parametrize("case", ["invisible", "folder", "policy-denied", "disabled", "remote-denied", "identity", "ambiguous-identity", "admin", "remote-control", "mismatch", "multiple", "requires-open", "headers"])
def test_authorization_and_sources(rig, case):
    c, r, src, calls = rig
    if case == "invisible": r["/emby/Items"]["Items"] = []
    if case == "folder": r["/emby/Items"]["Items"][0]["IsFolder"] = True
    if case == "policy-denied": r["/emby/Users/user"]["Policy"]["EnableMediaPlayback"] = False
    if case == "disabled": r["/emby/Users/user"]["Policy"]["IsDisabled"] = True
    if case == "remote-denied": r["/emby/Users/user"]["Policy"]["EnableRemoteAccess"] = False
    if case == "identity": r["/emby/Sessions"] = []
    if case == "ambiguous-identity": r["/emby/Sessions"].append({"UserId": "other", "DeviceId": "other-device"})
    if case == "admin": r["/emby/Users/user"]["Policy"]["IsAdministrator"] = True
    if case == "remote-control": r["/emby/Users/user"]["Policy"]["EnableRemoteControlOfOtherUsers"] = True
    if case == "mismatch": r["/emby/Items/2777/PlaybackInfo"]["MediaSources"] = [{"Id": "different"}]
    if case == "multiple": r["/emby/Items/2777/PlaybackInfo"]["MediaSources"].append(dict(src))
    if case == "requires-open": src["RequiresOpening"] = True
    if case == "headers": src["RequiredHttpHeaders"] = {"Cookie": "secret"}
    out = c.get(URL)
    assert out.status_code in (403, 422)
    assert not any(x.url.host == "ol" for x in calls)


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


@pytest.mark.parametrize("value,status", [
    (httpx.ReadTimeout("secret upstream body"), 504),
    (httpx.Response(200, text="not json secret"), 502),
    (httpx.Response(302, headers={"Location": "http://127.0.0.1/secret"}), 502),
    ({"code": 403, "message": OL_TOKEN}, 502),
    ({"code": 200, "data": {"is_dir": True, "raw_url": DIRECT}}, 502),
    ({"code": 200, "data": {"is_dir": False, "provider": "QuarkTV"}}, 502),
    ({"code": 200, "data": {"is_dir": False, "raw_url": DIRECT, "provider": "QuarkTV", "header": {"Cookie": "a"}}}, 502),
    ({"code": 200, "data": {"is_dir": False, "raw_url": DIRECT, "provider": "Quark"}}, 502),
    ([], 502),
])
def test_upstream_failures(rig, value, status, caplog):
    c, r, _, _ = rig
    r["/api/fs/get"] = value
    caplog.set_level(logging.DEBUG)
    out = c.get(URL)
    assert out.status_code == status
    visible = out.text + str(out.headers) + caplog.text
    assert all(secret not in visible for secret in (USER_TOKEN, OL_TOKEN, "EXPIRED", "new-signature", "secret upstream body"))


@pytest.mark.parametrize("url", ["http://cdn.example.net/a", "https://127.0.0.1/a", "https://10.0.0.1/a", "https://169.254.169.254/a", "https://[::1]/a", "https://pan.example.com/d/a", "https://x:pass@cdn.example.net/a"])
def test_dangerous_targets(rig, url):
    c, r, _, _ = rig
    r["/api/fs/get"]["data"]["raw_url"] = url
    assert c.get(URL).status_code in (403, 502)


def test_strm_mapping(tmp_path):
    root = tmp_path / "strm"
    root.mkdir()
    (root / "a.strm").write_text(REMOTE, encoding="utf-8")
    mapping = ({"emby": "/media", "local": str(root)},)
    assert m.read_strm("/media/a.strm", mapping) == REMOTE
    for path in ("/media/../a.strm", "/media-other/a.strm", "/media/a.mkv"):
        with pytest.raises(m.Denied): m.read_strm(path, mapping)
    (root / "link.strm").symlink_to(root / "a.strm")
    with pytest.raises(m.Denied): m.read_strm("/media/link.strm", mapping)


def test_no_gate_and_health():
    with TestClient(m.create_app(replace(S, verified_version=""))) as c:
        assert c.get("/healthz").status_code == 200
        assert c.get(URL).status_code == 503
        assert c.get("/emby/videos/2777/master.m3u8").status_code == 404
        assert c.post("/Items/2777/PlaybackInfo").status_code == 405


def test_version_changed(rig):
    c, r, _, calls = rig
    r["/emby/System/Info/Public"]["Version"] = "changed"
    assert c.get(URL).status_code == 503 and len(calls) == 1


def make_admin(rig):
    _, responses, _, _ = rig
    profile = responses["/emby/Users/user"]
    profile["Policy"].update(IsAdministrator=True, EnableRemoteControlOfOtherUsers=True)
    responses["/emby/Auth/Keys"] = {"Items": [], "TotalRecordCount": 0}
    responses["/emby/Users/Query"] = {"Items": [profile], "TotalRecordCount": 1}


def test_admin_identity_does_not_depend_on_visible_sessions(rig):
    make_admin(rig)
    c, r, _, calls = rig
    r["/emby/Sessions"] = [{"UserId": "other", "DeviceId": "device"}]
    assert c.get(URL + "&UserId=forged").status_code == 302
    assert all(x.url.path != "/emby/Sessions" for x in calls)


@pytest.mark.parametrize("field,value", [("EnableMediaPlayback", False), ("EnableRemoteAccess", False), ("IsDisabled", True)])
def test_admin_role_does_not_override_own_policy(rig, field, value):
    make_admin(rig)
    c, r, _, calls = rig
    r["/emby/Users/user"]["Policy"][field] = value
    assert c.get(URL).status_code == 403
    assert not any(x.url.host == "ol" for x in calls)


def test_server_api_key_is_not_a_user_token(rig, caplog):
    make_admin(rig)
    c, r, _, calls = rig
    r["/emby/Auth/Keys"] = {"Items": [{"AccessToken": USER_TOKEN}], "TotalRecordCount": 1}
    result = c.get(URL)
    assert result.status_code == 403 and result.json()["error"] == "service_key_not_user_token"
    assert not any(x.url.path == "/emby/Users/Query" for x in calls)
    assert USER_TOKEN not in result.text + str(result.headers) + caplog.text


@pytest.mark.parametrize("result", [[], {}, {"Items": [], "TotalRecordCount": 1},
    {"Items": [], "TotalRecordCount": True}, {"Items": [], "TotalRecordCount": 257},
    {"Items": [{}], "TotalRecordCount": 1}])
def test_incomplete_or_unknown_key_records_rejected(rig, result):
    make_admin(rig)
    c, r, _, calls = rig
    r["/emby/Auth/Keys"] = result
    assert c.get(URL).status_code == 403
    assert not any(x.url.host == "ol" for x in calls)


@pytest.mark.parametrize("result", [
    {"Items": [], "TotalRecordCount": 0},
    {"Items": [{"Id": "one", "Policy": {"IsAdministrator": True}}, {"Id": "two", "Policy": {"IsAdministrator": True}}], "TotalRecordCount": 2},
    {"Items": [{"Id": "one", "Policy": {"IsAdministrator": True}}], "TotalRecordCount": 2},
    {"Items": [{"Id": "one", "Policy": {}}], "TotalRecordCount": 1},
])
def test_admin_identity_requires_complete_unique_admin(rig, result):
    make_admin(rig)
    c, r, _, calls = rig
    r["/emby/Users/Query"] = result
    assert c.get(URL).status_code == 403
    assert not any(x.url.host == "ol" for x in calls)


def test_invalid_admin_probe_does_not_fall_back_to_session_guess(rig):
    c, r, _, calls = rig
    r["/emby/Auth/Keys"] = httpx.Response(401)
    assert c.get(URL).status_code == 403
    assert len(calls) == 2


def test_admin_role_change_after_identity_proof_is_rejected(rig):
    make_admin(rig)
    c, r, _, calls = rig
    r["/emby/Users/Query"] = {"Items": [{"Id": "user", "Policy": {"IsAdministrator": True}}], "TotalRecordCount": 1}
    r["/emby/Users/user"]["Policy"]["IsAdministrator"] = False
    assert c.get(URL).status_code == 403
    assert not any(x.url.host == "ol" for x in calls)


def test_internal_admin_endpoints_are_not_exposed(rig):
    c, _, _, calls = rig
    for path in ("/Auth/Keys", "/Users/Query"):
        result = c.get(path, headers={"X-Emby-Token": USER_TOKEN})
        assert result.status_code == 404 and "AccessToken" not in result.text
    assert calls == []


@pytest.mark.parametrize("version", ["4.9.1.80", "4.10.3.0"])
def test_audited_server_version_matches_configuration(rig, version):
    c, r, _, _ = rig
    c.app.state.service.s = replace(S, verified_version=version)
    r["/emby/System/Info/Public"]["Version"] = version
    assert c.get(URL).status_code == 302


def test_unknown_version_is_still_rejected(rig):
    c, r, _, calls = rig
    c.app.state.service.s = replace(S, verified_version="4.11.0.0")
    r["/emby/System/Info/Public"]["Version"] = "4.11.0.0"
    assert c.get(URL).status_code == 503
    assert calls == []


@pytest.mark.parametrize("field,value", [
    ("AccessSchedules", [{"DayOfWeek": "Monday"}]), ("SimultaneousStreamLimit", 1),
    ("RemoteClientBitrateLimit", 1000), ("BlockedTags", ["blocked"]),
    ("IncludeTags", ["only"]), ("BlockUnratedItems", ["Movie"]),
    ("ExcludedSubFolders", ["private"]), ("RestrictedFeatures", ["feature"]),
    ("MaxParentalRating", 10), ("AuthenticationProviderId", "custom-plugin"),
])
def test_unknown_policies_fail_closed(rig, field, value):
    c, r, _, calls = rig
    r["/emby/Users/user"]["Policy"][field] = value
    assert c.get(URL).status_code == 403
    assert not any(x.url.host == "ol" for x in calls)


def test_head_denied_has_no_body(rig):
    result = rig[0].head("/videos/2777/original.mp4")
    assert result.status_code == 401 and result.content == b""
    assert result.headers["cache-control"] == "no-store"


def test_credential_reflection(rig):
    c, r, _, _ = rig
    r["/api/fs/get"]["data"]["raw_url"] = "https://cdn.example.net/a?leak=" + USER_TOKEN
    result = c.get(URL)
    assert result.status_code == 502 and USER_TOKEN not in result.text


def test_html_header_is_not_http_header(rig):
    c, r, _, _ = rig
    r["/api/fs/get"]["data"]["header"] = "<p>目录说明</p>"
    assert c.get(URL).status_code == 302


def test_uppercase_source_key_and_ambiguous_source(rig):
    c = rig[0]
    assert c.get(URL.replace("MediaSourceId=source", "mediasourceid=wrong")).status_code == 403
    assert c.get(URL + "&mediasourceid=source").status_code == 400


def test_direct_verification_gate():
    with TestClient(m.create_app(replace(S, direct_verified=False))) as c:
        assert c.get(URL).status_code == 503


def test_bounded_concurrency(monkeypatch):
    started = threading.Event()
    async def slow(self, request, item):
        started.set()
        await asyncio.sleep(0.2)
        return DIRECT
    monkeypatch.setattr(m.Service, "redirect", slow)
    with TestClient(m.create_app(replace(S, concurrency=1, queue_timeout=0.01)), follow_redirects=False) as c:
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(c.get, URL)
            assert started.wait(2)
            second = c.get(URL)
            assert second.status_code == 503
            assert first.result().status_code == 302


def test_configuration_does_not_disclose_secrets(monkeypatch):
    monkeypatch.setenv("EMBY_URL", "not-a-url-super-secret")
    monkeypatch.setenv("OPENLIST_URL", "http://ol")
    monkeypatch.setenv("OPENLIST_TOKEN", OL_TOKEN)
    monkeypatch.setenv("OPENLIST_ORIGINS", "https://pan.example.com")
    with pytest.raises(RuntimeError) as err:
        m.Settings.env()
    assert "super-secret" not in str(err.value) and OL_TOKEN not in str(err.value)
