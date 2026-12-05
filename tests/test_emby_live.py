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
    name = "proxy-service-" + uuid.uuid4().hex
    api.post("Auth/Keys", params={"App": name}, headers=ah).raise_for_status()
    keys = api.get("Auth/Keys", headers=ah).json()["Items"]
    service_key = next(x["AccessToken"] for x in keys if x.get("AppName") == name)
    yield DisposableFixture((api, ah, accounts, item, service_key))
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
                      (("https", "pan.example.com", 443),), service_token=live[4], direct_verified=True)
    with TestClient(create_app(config, transport), follow_redirects=False) as client:
        yield client, transport


def request_args(live, role="allowed"):
    accounts, item = live[2], live[3]
    return f'/emby/videos/{item["Id"]}/original.strm', {
        "MediaSourceId": item["MediaSources"][0]["Id"],
        "api_key": accounts[role]["AccessToken"]}


@pytest.mark.parametrize("method", ["GET", "HEAD"])
@pytest.mark.parametrize("role", ["allowed", "admin", "denied", "noplayer", "controller"])
def test_real_valid_accounts_without_media_policy(live, proxy, method, role):
    url, params = request_args(live, role)
    result = proxy[0].request(method, url, params=params, headers={"Range": "bytes=1-2"})
    assert result.status_code == 302, result.text
    assert proxy[1].ol_calls == 1


@pytest.mark.parametrize("role", ["allowed", "admin"])
def test_real_invalid_missing_source(live, proxy, role):
    url, params = request_args(live, role)
    assert proxy[0].get(url).status_code == 401
    assert proxy[0].get(url, params=dict(params, api_key="invalid-user-token")).status_code == 403
    assert proxy[0].get(url, params=dict(params, MediaSourceId="unrelated")).status_code in (403, 422)
    assert proxy[1].ol_calls == 0


@pytest.mark.parametrize("role", ["revoked", "admin-revoked"])
def test_real_revocation_no_cache(live, proxy, role):
    api, accounts = live[0], live[2]
    url, params = request_args(live, role)
    assert proxy[0].get(url, params=params).status_code == 302
    api.post("Sessions/Logout", headers={"X-Emby-Token": accounts[role]["AccessToken"]}).raise_for_status()
    assert proxy[0].get(url, params=params).status_code == 403
    assert proxy[1].ol_calls == 1


@pytest.mark.parametrize("variant", ["original", "upper", "hyphenated"])
def test_real_service_key_is_not_account(live, proxy, variant):
    key = live[4]
    if variant == "upper": key = key.upper()
    if variant == "hyphenated": key = str(uuid.UUID(key))
    url, params = request_args(live, "admin")
    result = proxy[0].get(url, params=dict(params, api_key=key))
    assert result.status_code == 401
    assert proxy[1].ol_calls == 0


def test_real_second_admin_supported(live, proxy):
    api, ah = live[:2]
    user = api.post("Users/New", headers=ah, json={"Name": "second-admin-" + uuid.uuid4().hex[:8]}).json()
    api.post(f'Users/{user["Id"]}/Policy', headers=ah, json=dict(user["Policy"], IsAdministrator=True)).raise_for_status()
    try:
        url, params = request_args(live, "admin")
        assert proxy[0].get(url, params=params).status_code == 302
    finally:
        api.post(f'Users/{user["Id"]}/Policy', headers=ah, json=user["Policy"]).raise_for_status()


def test_real_restricted_user_can_resolve_hidden_item(live, proxy):
    api, accounts, item = live[0], live[2], live[3]
    restricted = accounts["denied"]["AccessToken"]
    listing = api.get("Items", headers={"X-Emby-Token": restricted},
                      params={"Ids": item["Id"], "Recursive": "true"}).json()
    assert listing["Items"] == []
    url, params = request_args(live, "denied")
    assert proxy[0].get(url, params=dict(params, UserId="ignored", DeviceId="ignored")).status_code == 302
