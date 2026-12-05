"""Real HTTP redirect/Range transport test using synthetic bytes.

Only authorization/link resolution is replaced here (covered separately).
The injected localhost HTTP target is a test fixture, never an allowed
production target; production HTTPS/public-IP rejection has separate tests.
"""
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import uvicorn

from app.main import Service, Settings, create_app, credentials


def test_actual_client_keeps_range_across_302_and_seeks(monkeypatch):
    payload = bytes(range(256)) * 512
    received = []

    class Origin(BaseHTTPRequestHandler):
        def log_message(self, *args): pass

        def do_GET(self):
            received.append((self.path, dict(self.headers)))
            assert self.path == "/synthetic.bin"
            start, end = map(int, self.headers["Range"].removeprefix("bytes=").split("-"))
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(payload)}")
            self.send_header("Content-Length", str(end - start + 1))
            self.end_headers()
            self.wfile.write(payload[start:end + 1])

    origin = ThreadingHTTPServer(("127.0.0.1", 0), Origin)
    origin_thread = threading.Thread(target=origin.serve_forever, daemon=True)
    origin_thread.start()

    async def resolve(self, request, item):
        token, device = credentials(request)
        assert token == "range-user-token" and device == "range-device"
        assert request.headers["Range"].startswith("bytes=")
        return f"http://127.0.0.1:{origin.server_port}/synthetic.bin"

    monkeypatch.setattr(Service, "redirect", resolve)
    config = Settings("http://emby", "http://openlist", "test-openlist-secret", ())
    app = create_app(config)
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, log_level="critical", access_log=False))
    proxy_thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    proxy_thread.start()
    try:
        for _ in range(100):
            if server.started: break
            time.sleep(0.01)
        assert server.started
        with httpx.Client(follow_redirects=True, trust_env=False, timeout=3) as client:
            for start in (0, 65536):
                result = client.get(f"http://127.0.0.1:{port}/emby/videos/2777/original.mp4",
                                    params={"DeviceId": "range-device", "api_key": "range-user-token"},
                                    headers={"Range": f"bytes={start}-{start + 3}"})
                assert [x.status_code for x in result.history] == [302]
                assert result.history[0].content == b""
                assert result.status_code == 206
                assert result.headers["Content-Range"] == f"bytes {start}-{start + 3}/{len(payload)}"
                assert result.content == payload[start:start + 4]
        assert len(received) == 2
        assert all("range-user-token" not in path + str(headers) for path, headers in received)
    finally:
        server.should_exit = True
        proxy_thread.join(3)
        sock.close()
        origin.shutdown()
        origin.server_close()
        origin_thread.join(3)


def test_hls_absolute_links_survive_original_base_and_bypass_proxy(monkeypatch):
    """A client retaining original.strm as its base still fetches CDN segments."""
    from urllib.parse import urljoin
    import app.hls as hls
    from dataclasses import replace

    received = []
    sample = b"synthetic-segment-bytes"
    class Origin(BaseHTTPRequestHandler):
        def log_message(self, *args): pass
        def do_GET(self):
            received.append((self.path, dict(self.headers)))
            if self.path == "/vod/main.m3u8":
                data = b"#EXTM3U\n#EXT-X-TARGETDURATION:5\n#EXTINF:5,\nsegment.ts\n#EXT-X-ENDLIST\n"
                self.send_response(200)
                self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers(); self.wfile.write(data)
            elif self.path == "/vod/segment.ts":
                start, end = map(int, self.headers["Range"].removeprefix("bytes=").split("-"))
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{end}/{len(sample)}")
                self.send_header("Content-Length", str(end-start+1))
                self.end_headers(); self.wfile.write(sample[start:end+1])
            else:
                self.send_error(404)
    origin = ThreadingHTTPServer(("127.0.0.1", 0), Origin)
    origin_thread = threading.Thread(target=origin.serve_forever, daemon=True)
    origin_thread.start()
    base = f"http://127.0.0.1:{origin.server_port}"

    async def fixture_only_url(url, _):
        assert url.startswith(base + "/vod/")
        return url
    monkeypatch.setattr(hls, "public_target", fixture_only_url)

    async def source(self, request, item):
        token, _ = credentials(request)
        assert token == "hls-test-user"
        return base + "/vod/main.m3u8"
    monkeypatch.setattr(Service, "redirect", source)
    config = Settings("http://emby", "http://openlist", "test-ol-secret", (), hls_compat=True)
    app = create_app(config, cdn_transport=httpx.AsyncHTTPTransport())
    sock = socket.socket(); sock.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(app, log_level="critical", access_log=False))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    try:
        for _ in range(100):
            if server.started: break
            time.sleep(.01)
        assert server.started
        original = f"http://127.0.0.1:{sock.getsockname()[1]}/emby/videos/2777/original.strm?api_key=hls-test-user"
        with httpx.Client(trust_env=False, timeout=3) as client:
            response = client.get(original, headers={"Range": "bytes=0-1"})
            assert response.status_code == 200
            assert response.headers["content-type"] == "application/vnd.apple.mpegurl"
            assert response.headers["cache-control"] == "no-store"
            link = next(x for x in response.text.splitlines() if x and not x.startswith("#"))
            # Reproduce Hills retaining the Emby URL as the playlist base.
            segment = urljoin(original, link)
            assert segment == base + "/vod/segment.ts"
            assert len(received) == 1  # manifest only; proxy has not fetched video
            for start in (0, 8):
                result = client.get(segment, headers={"Range": f"bytes={start}-{start+1}"})
                assert result.status_code == 206 and result.content == sample[start:start+2]
            head = client.head(original)
            assert head.status_code == 200 and not head.content
        assert len([x for x in received if x[0].endswith(".ts")]) == 2
        assert all("hls-test-user" not in path+str(headers) for path, headers in received)
    finally:
        server.should_exit = True; thread.join(3); sock.close()
        origin.shutdown(); origin.server_close(); origin_thread.join(3)
