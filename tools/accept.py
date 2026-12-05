"""Read-only live smoke check; no tokens or signed URLs printed.

Run with TEST_PROXY_URL, TEST_ITEM_ID, TEST_DEVICE_ID, TEST_MEDIA_SOURCE_ID.
Token is read invisibly if TEST_EMBY_TOKEN is not set. Never send these envs to logs.
"""
import asyncio
import getpass
import os
import sys

import httpx

from app.main import Denied, public_target


async def main():
    token = os.getenv("TEST_EMBY_TOKEN") or getpass.getpass("Emby 用户 Token（隐藏输入）: ")
    item = os.environ["TEST_ITEM_ID"]
    device = os.environ["TEST_DEVICE_ID"]
    source = os.environ["TEST_MEDIA_SOURCE_ID"]
    proxy = os.getenv("TEST_PROXY_URL", "http://127.0.0.1:18091").rstrip("/")
    url = proxy + f"/emby/videos/{item}/original.mp4"
    params = {"DeviceId": device, "MediaSourceId": source}
    headers = {"X-Emby-Token": token}
    async with httpx.AsyncClient(timeout=15, follow_redirects=False, trust_env=False) as client:
        for method in ("GET", "HEAD"):
            result = await client.request(method, url, params=params, headers=headers)
            cache = {x.strip().lower() for x in result.headers.get("cache-control", "").split(",")}
            if result.status_code != 302 or "no-store" not in cache:
                raise RuntimeError(f"代理 {method} 未返回预期跳转：HTTP {result.status_code}")
            if method == "GET": target = result.headers["location"]
            if token in result.headers["location"]:
                raise RuntimeError("Location 反射用户凭证")
        missing = await client.get(url, params=params)
        invalid = await client.get(url, params=params, headers={"X-Emby-Token": "accept-invalid-token"})
        if missing.status_code != 401 or invalid.status_code not in (401, 403):
            raise RuntimeError("无凭证或无效凭证未拒绝")
    await public_target(target, ())
    # Separate client: no Emby authorization, cookies, or application headers.
    async with httpx.AsyncClient(timeout=20, follow_redirects=False, trust_env=False) as cdn:
        for start in (0, 1048576):
            async with cdn.stream("GET", target, headers={"Range": f"bytes={start}-{start}", "Accept-Encoding": "identity"}) as response:
                if response.status_code != 206 or not response.headers.get("content-range", "").startswith(f"bytes {start}-{start}/"):
                    raise RuntimeError(f"CDN Range 验证失败：HTTP {response.status_code}；未自动跟随跳转")
                size = 0
                async for chunk in response.aiter_raw():
                    size += len(chunk)
                    if size > 1: raise RuntimeError("CDN 未遵守单字节 Range")
                if size != 1: raise RuntimeError("CDN Range 响应长度错误")
    print("通过：GET/HEAD 302、no-store、无效凭证拒绝、CDN 两处单字节 Range。未输出 Token 或 Location。")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (RuntimeError, KeyError, Denied) as exc:
        print("验收失败：" + (exc.code if isinstance(exc, Denied) else str(exc)), file=sys.stderr)
        sys.exit(1)
    except Exception:
        print("验收失败：网络或响应异常；为避免泄密，不打印异常 URL。", file=sys.stderr)
        sys.exit(1)
