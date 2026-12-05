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
