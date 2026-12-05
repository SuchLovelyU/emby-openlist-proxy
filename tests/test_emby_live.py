"""Opt-in: mutates ONLY a disposable Emby. OpenList/CDN remain mocked.

Run using tests/compose.emby.yml. This is not an acceptance test of Quark.
"""
import os
import time
import uuid

import httpx
import pytest
from fastapi.testclient import TestClient

from app.main import Settings, create_app

BASE = os.getenv("LIVE_EMBY_URL", "")
EXPECTED_VERSION = os.getenv("LIVE_EMBY_VERSION", "4.9.1.80")
pytestmark = pytest.mark.skipif(not BASE or os.getenv("LIVE_EMBY_DISPOSABLE") != "YES", reason="requires explicitly disposable Emby")


class DisposableFixture(tuple):
    def __repr__(self):
        return "<disposable Emby fixture; credentials redacted>"


@pytest.fixture(scope="module")
def live():
    api = httpx.Client(base_url=BASE + "/", timeout=15, follow_redirects=False, trust_env=False)
    for attempt in range(40):
        try:
            info = api.get("System/Info/Public").json()
            if info.get("Version"): break
        except (httpx.HTTPError, ValueError): pass
        time.sleep(0.5)
    else: pytest.fail("disposable Emby did not start")
    assert info["Version"] == EXPECTED_VERSION
    # This flag intentionally does not support existing production setups.
    # New isolated fixture only. Password is a disposable local-test value.
    api.post("Startup/User", json={"Name": "audit-admin", "Password": "audit-local-only-72!"}).raise_for_status()
    api.post("Startup/Complete").raise_for_status()

    def login(name, device, password=""):
        res = api.post("Users/AuthenticateByName", json={"Username": name, "Pw": password},
                       headers={"X-Emby-Authorization": f'Emby Client="Audit", Device="Audit", DeviceId="{device}", Version="1"'})
        res.raise_for_status()
        return res.json()

    admin = login("audit-admin", "admin-device", "audit-local-only-72!")
    ah = {"X-Emby-Token": admin["AccessToken"]}
    existing = api.get("Library/VirtualFolders", headers=ah).json()
    for name in ("audit", "hidden"):
        if not any(x["Name"] == name for x in existing):
            api.post("Library/VirtualFolders", params={"name": name, "collectionType": "movies", "refreshLibrary": "true"},
                     headers=ah, json={"LibraryOptions": {"PathInfos": [{"Path": "/media/" + name}],
                                    "EnableRealtimeMonitor": False, "EnableInternetProviders": False}}).raise_for_status()
    api.post("Library/Refresh", headers=ah).raise_for_status()
    for attempt in range(40):
        items = api.get("Items", params={"Recursive": "true", "IncludeItemTypes": "Movie", "Fields": "MediaSources,Path"}, headers=ah).json()["Items"]
        if any(x.get("Path") == "/media/audit/Audit.strm" for x in items): break
        time.sleep(0.5)
    else: pytest.fail("fixture STRM not scanned")
    item = next(x for x in items if x.get("Path") == "/media/audit/Audit.strm")
    assert item["MediaSources"][0]["Path"].startswith("https://pan.example.com/d/")
    assert item["Path"].endswith(".strm")
    folders = api.get("Library/VirtualFolders", headers=ah).json()
    hidden_id = next(x["ItemId"] for x in folders if x["Name"] == "hidden")
    accounts = {}
    for role in ("allowed", "denied", "noplayer", "controller", "revoked"):
        name = "audit-" + role + "-" + uuid.uuid4().hex[:8]
        user = api.post("Users/New", headers=ah, json={"Name": name}).json()
        policy = user["Policy"]
        if role == "denied": policy.update(EnableAllFolders=False, EnabledFolders=[hidden_id])
        if role == "noplayer": policy["EnableMediaPlayback"] = False
        if role == "controller": policy["EnableRemoteControlOfOtherUsers"] = True
        api.post(f'Users/{user["Id"]}/Policy', headers=ah, json=policy).raise_for_status()
        accounts[role] = login(name, role + "-device")
    accounts["admin"] = admin
    accounts["admin-revoked"] = login("audit-admin", "admin-revoked-device", "audit-local-only-72!")
    yield DisposableFixture((api, ah, accounts, item))
    api.close()


class SplitTransport(httpx.AsyncBaseTransport):
    def __init__(self):
        self.real = httpx.AsyncHTTPTransport()
        self.ol_calls = 0

    async def handle_async_request(self, request):
        if request.url.host == "openlist.test":
            self.ol_calls += 1
            assert b"EXPIRED" not in request.content
            return httpx.Response(200, json={"code": 200, "data": {"is_dir": False,
                                  "raw_url": "https://8.8.8.8/video.mkv?sign=fresh", "provider": "QuarkTV", "header": ""}})
        return await self.real.handle_async_request(request)

    async def aclose(self):
        await self.real.aclose()


@pytest.fixture
def proxy(live):
    transport = SplitTransport()
    config = Settings(BASE, "http://openlist.test", "openlist-test-secret-long",
                      (("https", "pan.example.com", 443),), EXPECTED_VERSION, direct_verified=True)
    with TestClient(create_app(config, transport), follow_redirects=False) as client:
        yield client, transport


def request_args(live, role="allowed"):
    _, _, accounts, item = live
    return f'/emby/videos/{item["Id"]}/original.mp4', {
        "DeviceId": role + "-device", "MediaSourceId": item["MediaSources"][0]["Id"],
        "api_key": accounts[role]["AccessToken"]}


@pytest.mark.parametrize("method", ["GET", "HEAD"])
@pytest.mark.parametrize("role", ["allowed", "admin"])
def test_real_allowed(live, proxy, method, role):
    url, params = request_args(live, role)
    result = proxy[0].request(method, url, params=params, headers={"Range": "bytes=1-2"})
    assert result.status_code == 302, result.text
    assert result.headers["Location"] == "https://8.8.8.8/video.mkv?sign=fresh"
    assert proxy[1].ol_calls == 1


@pytest.mark.parametrize("role", ["denied", "noplayer", "controller"])
def test_real_restricted(live, proxy, role):
    url, params = request_args(live, role)
    result = proxy[0].get(url, params=params)
    assert result.status_code == 403, result.text
    assert proxy[1].ol_calls == 0


def test_real_spoof_device(live, proxy):
    url, params = request_args(live, "controller")
    params["DeviceId"] = "admin-device"
    result = proxy[0].get(url, params=params)
    assert result.status_code == 403
    assert proxy[1].ol_calls == 0


@pytest.mark.parametrize("role", ["allowed", "admin"])
def test_real_invalid_missing_source_mismatch(live, proxy, role):
    url, params = request_args(live, role)
    assert proxy[0].get(url).status_code == 401
    assert proxy[0].get(url, params=dict(params, api_key="not-a-valid-token")).status_code == 403
    assert proxy[0].get(url, params=dict(params, MediaSourceId="unrelated")).status_code in (403, 422, 502)
    assert proxy[1].ol_calls == 0


@pytest.mark.parametrize("role", ["revoked", "admin-revoked"])
def test_real_revocation_no_cache(live, proxy, role):
    api, _, accounts, _ = live
    url, params = request_args(live, role)
    assert proxy[0].get(url, params=params).status_code == 302
    api.post("Sessions/Logout", headers={"X-Emby-Token": accounts[role]["AccessToken"]}).raise_for_status()
    assert proxy[0].get(url, params=params).status_code == 403
    assert proxy[1].ol_calls == 1


@pytest.mark.parametrize("field", ["EnableMediaPlayback", "EnableRemoteAccess"])
def test_real_admin_policy_still_enforced(live, proxy, field):
    api, ah, accounts, _ = live
    uid = accounts["admin"]["User"]["Id"]
    saved = api.get(f"Users/{uid}", headers=ah).json()["Policy"]
    changed = dict(saved, **{field: False})
    api.post(f"Users/{uid}/Policy", headers=ah, json=changed).raise_for_status()
    try:
        url, params = request_args(live, "admin")
        params["UserId"] = accounts["allowed"]["User"]["Id"]
        result = proxy[0].get(url, params=params)
        assert result.status_code == 403
        assert "location" not in result.headers and proxy[1].ol_calls == 0
    finally:
        api.post(f"Users/{uid}/Policy", headers=ah, json=saved).raise_for_status()


@pytest.mark.parametrize("hidden,disabled", [(False, False), (True, False), (True, True)])
def test_real_multiple_admins_are_ambiguous(live, proxy, hidden, disabled):
    api, ah, _, _ = live
    user = api.post("Users/New", headers=ah, json={"Name": "extra-admin-" + uuid.uuid4().hex[:8]}).json()
    policy = dict(user["Policy"], IsAdministrator=True, IsHidden=hidden, IsDisabled=disabled)
    api.post(f'Users/{user["Id"]}/Policy', headers=ah, json=policy).raise_for_status()
    try:
        url, params = request_args(live, "admin")
        result = proxy[0].get(url, params=params)
        assert result.status_code == 403
        assert result.json()["error"] == "administrator_identity_ambiguous"
        assert proxy[1].ol_calls == 0
    finally:
        api.post(f'Users/{user["Id"]}/Policy', headers=ah, json=user["Policy"]).raise_for_status()


@pytest.mark.parametrize("variant", ["original", "uppercase", "hyphenated"])
def test_real_server_key_cannot_impersonate_user(live, proxy, caplog, variant):
    api, ah, _, _ = live
    name = "service-key-" + uuid.uuid4().hex
    api.post("Auth/Keys", params={"App": name}, headers=ah).raise_for_status()
    keys = api.get("Auth/Keys", headers=ah).json()["Items"]
    key = next(x["AccessToken"] for x in keys if x.get("AppName") == name)
    original_key = key
    if variant == "uppercase": key = key.upper()
    if variant == "hyphenated": key = str(uuid.UUID(key))
    url, params = request_args(live, "admin")
    result = proxy[0].get(url, params=dict(params, api_key=key, UserId="forged-admin"))
    assert result.status_code == 403
    if variant == "original": assert result.json()["error"] == "service_key_not_user_token"
    assert proxy[1].ol_calls == 0
    assert all(value not in result.text + str(result.headers) + caplog.text for value in (key, original_key))


def test_real_forged_admin_claim_cannot_expand_library_access(live, proxy):
    _, _, accounts, _ = live
    url, params = request_args(live, "denied")
    params["UserId"] = accounts["admin"]["User"]["Id"]
    result = proxy[0].get(url, params=params)
    assert result.status_code == 403 and proxy[1].ol_calls == 0


def test_prove_playbackinfo_is_not_authorization(live):
    api, _, accounts, item = live
    token = accounts["denied"]["AccessToken"]
    headers = {"X-Emby-Token": token}
    result = api.get("Items", headers=headers, params={"Ids": item["Id"], "Recursive": "true"}).json()
    assert result["Items"] == []
    playback = api.post(f'Items/{item["Id"]}/PlaybackInfo', headers=headers,
                        json={"EnableDirectPlay": True, "EnableTranscoding": False, "IsPlayback": True}).json()
    assert len(playback["MediaSources"]) > 0
