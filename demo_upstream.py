"""本地自测用的「假上游」网站：覆盖反代需要处理的各类场景。

用法：python demo_upstream.py [port]     （默认 9001，HTTP）
同时会在 port+1 起一个 WebSocket echo 服务。
"""
from __future__ import annotations

import asyncio
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

INDEX = """<!doctype html>
<html><head>
<meta charset="utf-8">
<title>demo upstream</title>
<link rel="stylesheet" href="/assets/style.css">
<link rel="icon" href="./favicon.ico">
<meta http-equiv="refresh" content="5;url=/next.html">
<style>.bg{background:url('/assets/bg.png')} .rel{background:url(../other/tile.png)}</style>
</head>
<body>
  <a href="/">home</a>
  <a href="/docs/intro.html">intro</a>
  <a href="/docs/intro.html#sec2">intro anchor</a>
  <a href="https://example.com/outbound">external</a>
  <a href="//cdn.example.com/x.js">protocol-relative external</a>
  <img src="/assets/logo.png" srcset="/assets/logo.png 1x, /assets/logo@2x.png 2x" alt="logo">
  <img data-src="/assets/lazy.png" alt="lazy">
  <form action="/search" method="post"><input name="q"></form>
  <script src="/app.js"></script>
  <div class="bg">hi</div>
</body></html>"""

JS = """const a = '/api/data';
fetch('/api/data').then(r=>r.json());
"""


def js_with_absolute(port: int) -> str:
    return JS + f"""fetch('http://127.0.0.1:{port}/api/data');
const b = "http://127.0.0.1:{port}/assets/logo.png";
const c = "https://cdn.example.com/keep.js";
"""

CSS = """@font-face{src:url('/assets/f.woff2')}
.i{background:url(/assets/bg.png)}
.rel{background:url(images/x.png)}
.ext{background:url(https://cdn.example.com/y.png)}
"""

NEXT = "<html><body>next page <a href='/'>back</a></body></html>"


def origin(handler) -> str:
    return f"http://127.0.0.1:{handler.server.server_address[1]}"


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "UpstreamLeakTest/9.9"   # 用来验证代理没把上游 Server 头透出去

    def log_message(self, *_a):  # 安静
        pass

    def _send(self, code, body=b"", ctype="text/html; charset=utf-8", extra=None):
        if isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("content-type", ctype)
        self.send_header("content-length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in ("/", "/index.html"):
            self._send(200, INDEX, extra={"set-cookie": "sid=abc; Path=/; Domain=127.0.0.1; HttpOnly"})
        elif path == "/assets/style.css":
            self._send(200, CSS, "text/css; charset=utf-8")
        elif path == "/app.js":
            self._send(200, js_with_absolute(self.server.server_address[1]),
                       "application/javascript; charset=utf-8")
        elif path == "/next.html":
            self._send(200, NEXT)
        elif path == "/api/data":
            self._send(200, json.dumps({"ok": True, "qs": self.path}), "application/json")
        elif path == "/redirect":
            self._send(302, b"", extra={"location": "/docs/intro.html"})
        elif path == "/redir-external":
            # 跨域：上游自报 127.0.0.1:X，跳转却指向 127.0.0.2:X（同一台机器上的另一个主机名）
            p_ = self.server.server_address[1]
            self._send(302, b"", extra={"location": f"http://127.0.0.2:{p_}/next.html?from=ext"})
        elif path == "/refresh-external":
            p_ = self.server.server_address[1]
            self._send(200, "<html><body>refreshing</body></html>",
                       extra={"refresh": f"0; url=http://127.0.0.2:{p_}/next.html?from=ext"})
        elif path == "/big":
            payload = b"x" * (300 * 1024)
            self._send(200, payload, "application/octet-stream")
        elif path == "/charset":
            self._send(200, "<html><body>中文测试 链接 /a.html</body></html>".encode("gbk"),
                       "text/html; charset=gbk")
        elif path == "/echohead":
            self._send(200, json.dumps({k.lower(): v for k, v in self.headers.items()}, ensure_ascii=False),
                       "application/json")
        elif path == "/wsinfo":
            self._send(200, "ws-ok")
        else:
            self._send(404, "<html>not found: %s</html>" % path)

    def do_POST(self):
        length = int(self.headers.get("content-length") or 0)
        raw = self.rfile.read(length) if length else b""
        self._send(200, json.dumps({"echo": raw.decode("utf-8", "replace"),
                                    "ctype": self.headers.get("content-type"),
                                    "ua": self.headers.get("user-agent")}), "application/json")


def http_thread(port):
    srv = ThreadingHTTPServer(("0.0.0.0", port), Handler)   # 0.0.0.0 让 127.0.0.2 这类别名也能连上
    srv.allow_reuse_address = True
    srv.serve_forever()


async def ws_echo(websocket):
    async for message in websocket:
        await websocket.send(f"echo:{message}")


def ws_thread(port):
    asyncio.run(_serve(port))


async def _serve(port):
    import websockets

    async with websockets.serve(ws_echo, "127.0.0.1", port):
        await asyncio.Future()


def main():
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 9001
    threading.Thread(target=http_thread, args=(port,), daemon=True).start()
    threading.Thread(target=ws_thread, args=(port + 1,), daemon=True).start()
    print(f"demo upstream on http://127.0.0.1:{port}  (ws://127.0.0.1:{port + 1})", flush=True)
    threading.Event().wait()


if __name__ == "__main__":
    main()
