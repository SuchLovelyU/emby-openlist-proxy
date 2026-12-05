"""Read-only smoke check. Never print credentials or signed URLs."""
import asyncio
import getpass
import os
import re
import sys

import httpx

from app.main import Denied, public_target


async def main():
    token = os.getenv("TEST_EMBY_TOKEN") or getpass.getpass("Emby 用户 Token（隐藏输入）: ")
    item = os.environ["TEST_ITEM_ID"]
    source = os.environ["TEST_MEDIA_SOURCE_ID"]
    expect_hls = os.getenv("TEST_EXPECT_HLS", "false").lower() == "true"
    proxy = os.getenv("TEST_PROXY_URL", "http://127.0.0.1:18091").rstrip("/")
    url = proxy + f"/emby/videos/{item}/original.strm"
    params = {"MediaSourceId": source}
    headers = {"X-Emby-Token": token}
    async with httpx.AsyncClient(timeout=30, follow_redirects=False, trust_env=False) as client:
        result = await client.get(url, params=params, headers=headers)
        head = await client.head(url, params=params, headers=headers)
        expected = 200 if expect_hls else 302
        if any(r.status_code != expected or "no-store" not in r.headers.get("cache-control", "")
               for r in (result, head)):
            raise RuntimeError("GET/HEAD 状态或 no-store 与预期不符")
        if head.content:
            raise RuntimeError("HEAD 响应含正文")
        if expect_hls:
            if not result.text.startswith("#EXTM3U") or "#EXT-X-ENDLIST" not in result.text:
                raise RuntimeError("VOD 播放列表格式错误")
            refs = [x for x in result.text.splitlines() if x and not x.startswith("#")]
            refs += re.findall(r'URI="([^"]+)"', result.text)
            if not refs:
                raise RuntimeError("列表未包含媒体引用")
            for reference in refs:
                if token in reference:
                    raise RuntimeError("播放列表反射用户凭证")
                await public_target(reference, ())
        else:
            target = result.headers.get("location", "")
            if token in target:
                raise RuntimeError("Location 反射用户凭证")
            await public_target(target, ())
        missing = await client.get(url, params=params)
        invalid = await client.get(url, params=params, headers={"X-Emby-Token": "accept-invalid-token"})
        if missing.status_code != 401 or invalid.status_code not in (401, 403):
            raise RuntimeError("无凭证或无效凭证未拒绝")
    if not expect_hls:
        async with httpx.AsyncClient(timeout=20, follow_redirects=False, trust_env=False) as cdn:
            for start in (0, 1048576):
                async with cdn.stream("GET", target, headers={"Range": f"bytes={start}-{start}",
                                                            "Accept-Encoding": "identity"}) as response:
                    if response.status_code != 206 or not response.headers.get("content-range", "").startswith(f"bytes {start}-{start}/"):
                        raise RuntimeError("CDN Range 验证失败")
                    size = 0
                    async for chunk in response.aiter_raw():
                        size += len(chunk)
                        if size > 1:
                            raise RuntimeError("CDN 未遵守单字节 Range")
                    if size != 1:
                        raise RuntimeError("CDN Range 响应长度错误")
    print("通过：账号验证、GET/HEAD、no-store；" + ("HLS 绝对引用有效。" if expect_hls else "CDN 两处单字节 Range 有效。"))


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (RuntimeError, KeyError, Denied) as exc:
        print("验收失败：" + (exc.code if isinstance(exc, Denied) else str(exc)), file=sys.stderr)
        sys.exit(1)
    except Exception:
        print("验收失败：网络或响应异常；未输出凭证或链接。", file=sys.stderr)
        sys.exit(1)
