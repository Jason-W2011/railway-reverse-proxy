"""Python 网站反向代理服务（可直接部署到 Railway）

技术栈：FastAPI + httpx，全异步、流式转发。

功能
  * 多站点挂载：环境变量 ROUTE_DEMO=https://example.com 即加一条路由
  * 动态模式：  /proxy/<目标URL> 或 /proxy/?u=<目标URL>，临时反代任意站点
  * 链接改写：  HTML 属性、srcset、CSS url()、form action、meta refresh
  * 前端 shim： 拦截 fetch / XMLHttpRequest，让 SPA 动态请求也走代理路径
  * Cookie / 302 Location 改写（不自动跟随重定向，交回浏览器，保持会话连贯）
  * 流式转发： 视频、大文件、SSE 不进内存；仅文本内容缓冲改写
  * WebSocket 双向透传
  * 访问密钥、SSRF 私网拦截、并发闸、超时、健康检查
"""
from __future__ import annotations

import asyncio
import hmac
import ipaddress
import logging
import os
import re
import socket
import sys
import time
from html import escape as html_escape
from collections import deque
from contextlib import asynccontextmanager
from typing import Optional
from urllib.parse import unquote, urlencode, urlsplit, urlunsplit

import anyio
import httpx
from fastapi import FastAPI, Request, Response, WebSocket
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse

import admin
from config import Settings, load_settings
from rewriter import URLMapper, build_shim, rewrite_css, rewrite_html, rewrite_js_text, rewrite_xml
from runtime import RuntimeState

try:  # websockets 为可选依赖，缺失时自动关闭 WS 透传
    from ws_proxy import HAS_WEBSOCKETS, tunnel
except Exception:  # pragma: no cover
    HAS_WEBSOCKETS = False

    async def tunnel(*_a, **_kw):  # type: ignore
        return None


VERSION = "1.3.0"
START_TS = time.time()
settings: Settings = load_settings()

logging.basicConfig(
    level=getattr(logging, settings.log_level, logging.INFO),
    format="%(asctime)s %(levelname)-5s [rp] %(message)s",
)
LOG = logging.getLogger("rp")

# 运行时状态：控制台改的东西都落在这里，环境变量只是基线
runtime = RuntimeState(settings)
if os.environ.get("AUTO_LOAD_STATE", "true").lower() != "false":
    try:
        if runtime.load():
            LOG.info("已从 %s 读回上次的控制台配置", settings.state_path)
    except Exception as exc:  # pragma: no cover
        LOG.warning("读取状态文件失败: %r", exc)


def R(key: str):
    # 读取当前生效的配置值：控制台覆盖优先，环境变量兜底
    return runtime.get(key)


class Gate:
    # 可调上限的异步并发闸：控制台改 MAX_CONCURRENT 立刻生效

    def __init__(self, limit: int) -> None:
        self.limit = max(1, int(limit))
        self.running = 0
        self.waiters = deque()

    async def acquire(self) -> None:
        if self.running < self.limit:
            self.running += 1
            return
        fut = asyncio.get_running_loop().create_future()
        self.waiters.append(fut)
        try:
            await fut
        except asyncio.CancelledError:
            if fut in self.waiters:
                self.waiters.remove(fut)
            raise

    def release(self) -> None:
        while self.waiters:
            fut = self.waiters.popleft()
            if not fut.done():
                fut.set_result(True)
                return
        self.running = max(0, self.running - 1)

    def set_limit(self, n: int) -> None:
        self.limit = max(1, int(n))
        while self.waiters and self.running < self.limit:
            self.running += 1
            fut = self.waiters.popleft()
            if not fut.done():
                fut.set_result(True)


def selfcheck() -> list:
    # 启动自检项，控制台顶部横幅用
    out = []
    if not runtime.active_routes():
        out.append({'lvl': 'warn', 'msg': '还没有挂载点：加 ROUTE_xxx / DEFAULT_TARGET，或用动态模式 /proxy/<url>'})
    if not settings.access_key:
        out.append({'lvl': 'warn', 'msg': '未设 ACCESS_KEY：任何知道域名的人都能借这个实例访问外站，流量费算你的'})
    if not settings.console_key:
        out.append({'lvl': 'warn', 'msg': '未设 CONSOLE_KEY：控制台只读，不能在线改配置'})
    if not HAS_WEBSOCKETS:
        out.append({'lvl': 'info', 'msg': 'websockets 未安装，WebSocket 透传已关闭'})
    if not settings.block_private_network:
        out.append({'lvl': 'warn', 'msg': 'BLOCK_PRIVATE_NETWORK=false：允许回源内网地址，务必确保有鉴权'})
    if not out:
        out.append({'lvl': 'ok', 'msg': '配置检查通过'})
    return out

# ---------------------------------------------------------------- 常量

HOP_BY_HOP = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade",
}
STRIP_REQUEST = HOP_BY_HOP | {
    "host", "content-length", "forwarded", "x-real-ip", "x-forwarded-for",
    "x-forwarded-host", "x-forwarded-proto", "x-forwarded-port", "x-cluster-client-ip",
}
STRIP_RESPONSE = HOP_BY_HOP | {"proxy-authenticate", "proxy-authorization"}
STRIP_WHEN_REWRITTEN = {"content-length", "content-encoding", "etag", "last-modified", "accept-ranges"}
STRIP_SECURITY = {"x-frame-options", "content-security-policy", "cross-origin-opener-policy",
                  "cross-origin-embedder-policy"}
RESERVED = {"/healthz", "/__rp", "/robots.txt"}
# 这些由 WebSocket 客户端库自己生成，透传会造成重复头（handshake 直接失败）
WS_HANDSHAKE_HEADERS = {
    "host", "origin", "content-length", "sec-websocket-key", "sec-websocket-version",
    "sec-websocket-extensions", "sec-websocket-accept",
}

TEXT_TYPES = {
    "text/html": "html",
    "application/xhtml+xml": "html",
    "text/css": "css",
    "application/javascript": "js",
    "text/javascript": "js",
    "application/x-javascript": "js",
    "application/ecmascript": "js",
    "application/xml": "xml",
    "text/xml": "xml",
    "application/rss+xml": "xml",
    "application/atom+xml": "xml",
    "image/svg+xml": "xml",
}

BLOCKED_HOST = re.compile(r"^(localhost|.*\.local|.*\.internal|.*\.lan|metadata\.|\[?::1\]?|0\.0\.0\.0)$", re.I)
CHARSET_RE = re.compile(rb"""charset\s*=\s*["']?\s*([\w\-]+)""", re.I)


# ---------------------------------------------------------------- 生命周期

@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.client = httpx.AsyncClient(
        limits=httpx.Limits(
            max_connections=settings.max_connections,
            max_keepalive_connections=40,
            keepalive_expiry=30,
        ),
        timeout=httpx.Timeout(
            connect=settings.connect_timeout,
            read=settings.read_timeout,
            write=settings.read_timeout,
            pool=10,
        ),
        follow_redirects=False,
        verify=settings.ssl_verify,
        http2=settings.http2,
        headers={"user-agent": settings.user_agent_override} if settings.user_agent_override else None,
    )
    app.state.gate = Gate(settings.max_concurrent)
    app.state.settings = settings
    app.state.runtime = runtime
    app.state.version = VERSION
    app.state.started = START_TS
    app.state.python = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    app.state.fastapi_version = getattr(__import__("fastapi"), "__version__", "?")
    app.state.has_ws = bool(HAS_WEBSOCKETS)
    app.state.target_allowed = target_allowed
    app.state.selfcheck = selfcheck()
    runtime.logs.attach()
    LOG.info(
        "reverse-proxy v%s | mounts=%s | dynamic=%s | ws=%s | access_key=%s",
        VERSION,
        [f"{r.mount or '(root)'}->{r.upstream}" for r in settings.routes] or "-",
        settings.allow_dynamic,
        bool(settings.websocket_enabled and HAS_WEBSOCKETS),
        bool(settings.access_key),
    )
    try:
        yield
    finally:
        await app.state.client.aclose()


app = FastAPI(title="Python Reverse Proxy", version=VERSION, lifespan=lifespan,
              docs_url=None, redoc_url=None, openapi_url=None)


# ---------------------------------------------------------------- 小工具

def client_ip(request) -> str:
    xf = request.headers.get("x-forwarded-for", "")
    return xf.split(",")[0].strip() if xf else (request.client.host if request.client else "unknown")


def proxy_host(request) -> str:
    return request.headers.get("host", "") or request.url.netloc


def proxy_scheme(request) -> str:
    fwd = request.headers.get("x-forwarded-proto", "")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.url.scheme or "https"


def is_private(ip: str) -> bool:
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return True
    return bool(a.is_private or a.is_loopback or a.is_link_local or a.is_reserved
                or a.is_multicast or a.is_unspecified)


async def target_allowed(url: str) -> tuple[bool, str]:
    """SSRF 防护：拒绝指向内网/环回/云元数据的动态目标。"""
    host = urlsplit(url).hostname or ""
    if not host:
        return False, "目标地址缺少主机名"
    if BLOCKED_HOST.match(host):
        return False, f"目标主机被禁止访问: {host}"
    if not R("block_private_network"):
        return True, ""
    try:
        infos = await anyio.to_thread.run_sync(lambda: socket.getaddrinfo(host, None))
    except socket.gaierror:
        return False, f"无法解析目标主机: {host}"
    for info in infos:
        if is_private(info[4][0]):
            return False, f"目标解析到内网地址 {info[4][0]}，已拦截"
    return True, ""


def content_kind(headers: httpx.Headers) -> Optional[str]:
    ctype = (headers.get("content-type") or "").split(";")[0].strip().lower()
    kind = TEXT_TYPES.get(ctype)
    if kind == "js" and not R("rewrite_js_text"):
        return None
    if kind == "css" and not R("rewrite_css"):
        return None
    if kind == "xml" and not R("rewrite_xml"):
        return None
    if kind == "html" and not R("rewrite_html"):
        return None
    return kind


def decode_body(raw: bytes, content_type: str) -> tuple[str, str]:
    for blob in (content_type.encode("latin-1", "ignore"), raw[:4096]):
        m = CHARSET_RE.search(blob)
        if m:
            enc = m.group(1).decode("ascii", "ignore").strip()
            try:
                return raw.decode(enc), enc
            except (LookupError, UnicodeDecodeError):
                continue
    try:
        return raw.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        return raw.decode("latin-1", "replace"), "utf-8"


def compose_target(upstream: str, path: str, query: str) -> str:
    """mount 相对 path + upstream 自身子路径 -> 上游绝对 URL。

    与 rewriter.URLMapper.to_proxy 严格互逆（挂载点剥掉子路径，回源再补回来）。
    """
    s = urlsplit(upstream.rstrip("/"))
    base = s.path.rstrip("/")
    p = "/" + (path or "").lstrip("/")
    if not p.strip("/"):
        p = (base + "/") if base else "/"
    else:
        p = base + p
    return urlunsplit((s.scheme, s.netloc, p, query or "", ""))


def build_upstream_headers(request, upstream: str = "", mount: str = "") -> dict:
    out: dict[str, str] = {}
    for key, value in request.headers.items():
        low = key.lower()
        if low in STRIP_REQUEST:
            continue
        if low == "authorization" and not R("forward_authorization"):
            continue
        out[low] = value
    if "accept-encoding" not in out:
        out["accept-encoding"] = "gzip, deflate, br, zstd"

    if R("rewrite_origin_headers") and upstream:
        # 把 Origin / Referer 换回上游口径，否则站点会认为「跨站请求」
        s = urlsplit(upstream)
        origin = f"{s.scheme}://{s.netloc}"
        base = s.path.rstrip("/")
        if out.get("origin") not in (None, "", "null"):
            out["origin"] = origin
        ref = out.get("referer")
        if ref:
            r = urlsplit(ref)
            path = r.path or "/"
            if mount and path.startswith(mount):
                path = path[len(mount):] or "/"
            if not path.startswith("/"):
                path = "/" + path
            out["referer"] = origin + base + path + (f"?{r.query}" if r.query else "")
    ua = R("user_agent_override")
    if ua:
        out["user-agent"] = ua
    out["x-forwarded-host"] = proxy_host(request) or "unknown"
    out["x-forwarded-proto"] = proxy_scheme(request)
    out["x-forwarded-for"] = client_ip(request)
    out["via"] = f"1.1 rp-{VERSION}"
    out.update(settings.extra_headers)
    return out


def rewrite_set_cookie(raw: str, mount: str) -> str:
    out = raw
    if R("strip_cookie_domain"):
        out = re.sub(r";\s*Domain\s*=\s*[^;\s]+", "", out, flags=re.I)
    base = mount or "/"
    if R("cookie_force_path"):
        if re.search(r";\s*Path\s*=", out, re.I):
            def repl(m: re.Match) -> str:
                p = m.group(2) or "/"
                if base == "/" or p.startswith(base + "/") or p == base:
                    return m.group(0)
                return f"{m.group(1)}{base}{p}"
            out = re.sub(r"(;\s*Path\s*=\s*)([^;\s]*)", repl, out, flags=re.I)
        else:
            out += f"; Path={base}"
    if R("strip_cookie_secure"):
        out = re.sub(r";\s*Secure", "", out, flags=re.I)
    if not re.search(r";\s*SameSite\s*=", out, re.I):
        out += "; SameSite=Lax"
    return out


def encode_headers(pairs: list) -> list:
    """自行接管 raw_headers，才能保留多个 Set-Cookie / Link 等同名头。"""
    return [
        (k.lower().encode("latin-1", "ignore"), str(v).encode("latin-1", "ignore"))
        for k, v in pairs
        if v is not None
    ]


def apply_headers(resp: Response, pairs: list) -> Response:
    resp.raw_headers = encode_headers(pairs)
    resp.__dict__.pop("headers", None)  # 清掉 Starlette 的 cached_property
    return resp


REFRESH_HEADER_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*;\s*url\s*=\s*(.+?)\s*$", re.I)


def map_refresh_header(mapper: URLMapper, value: str) -> Optional[str]:
    """`Refresh: 0; url=...` -> 改写 url 部分（同源走挂载前缀，跨域走动态入口）。"""
    m = REFRESH_HEADER_RE.match(value or "")
    if not m:
        return None
    new = mapper.map_redirect(m.group(2).strip().strip("\"'"))
    return f"{m.group(1)}; url={new}" if new else None


def collect_response_headers(up: httpx.Response, mapper: URLMapper, rewritten: bool) -> list:
    drop = set(STRIP_RESPONSE)
    if rewritten:
        drop |= STRIP_WHEN_REWRITTEN
    headers = []
    for key, value in up.headers.multi_items():
        low = key.lower()
        if low in drop or low in STRIP_SECURITY or low == "server":
            continue
        if low == "set-cookie":
            headers.append((key, rewrite_set_cookie(value, mapper.mount)))
        elif low == "location":
            # 302 不自动跟随，改写成代理地址后交回浏览器，会话才连贯；
            # 开了 proxy_all_redirects 时，跳到别的域名也收进动态入口，不把浏览器放出去
            headers.append((key, mapper.map_redirect(value) or value))
        elif low == "refresh":
            headers.append((key, map_refresh_header(mapper, value) or value))
        else:
            headers.append((key, value))
    headers.append(("x-reverse-proxy", f"python-rp/{VERSION}"))
    return headers


# ---------------------------------------------------------------- 核心转发

async def forward(request: Request, upstream: str, mount: str, path: str, query: str | None = None) -> Response:
    t0 = time.time()
    target = compose_target(upstream, path, request.url.query if query is None else query)
    s = urlsplit(target)
    limit = int(R("html_buffer_limit"))
    rt, ct = float(R("read_timeout")), float(R("connect_timeout"))
    metrics = request.app.state.runtime.metrics

    def mark(status: int, size: int = 0, kind: str = "", err: str = "") -> None:
        metrics.record(mount=mount, method=request.method, path="/" + (path or ""),
                       status=status, ms=(time.time() - t0) * 1000, size=size,
                       kind=kind, host=s.netloc, err=err)

    ok, reason = await target_allowed(target)
    if not ok:
        mark(403, err=reason)
        return JSONResponse({"error": "target_blocked", "detail": reason}, status_code=403)

    # 跨域改写都落到动态入口 /proxy/<绝对URL>，前提是动态入口可用
    dyn_ready = bool(R("allow_dynamic"))
    redirect_mount = settings.dynamic_mount if (R("proxy_all_redirects") and dyn_ready) else ""
    external_mount = settings.dynamic_mount if (R("proxy_all_links") and dyn_ready) else ""
    mapper = URLMapper(
        mount=mount,
        target_url=target,
        upstream_base=urlsplit(upstream).path.rstrip("/"),
        proxy_origin=proxy_host(request),
        proxy_scheme=proxy_scheme(request),
        redirect_mount=redirect_mount,
        external_mount=external_mount,
    )

    body: object | None = None
    if request.method not in ("GET", "HEAD", "DELETE", "OPTIONS", "TRACE"):
        declared = request.headers.get("content-length")
        try:
            small = declared and int(declared) <= 2 * 1024 * 1024
        except ValueError:
            small = False
        body = await request.body() if small else request.stream()

    client: httpx.AsyncClient = request.app.state.client
    try:
        req = client.build_request(
            request.method, target,
            headers=build_upstream_headers(request, upstream, mount), content=body,
            timeout=httpx.Timeout(connect=ct, read=rt, write=rt, pool=10),
        )
    except Exception as exc:  # 极端畸形请求
        mark(400, err=repr(exc))
        return JSONResponse({"error": "bad_request", "detail": repr(exc)}, status_code=400)

    gate = request.app.state.gate
    gate.set_limit(int(R("max_concurrent")))
    await gate.acquire()
    try:
        up = await client.send(req, stream=True)
    except httpx.TimeoutException:
        gate.release()
        mark(504, err="timeout")
        return JSONResponse({"error": "upstream_timeout",
                             "detail": f"上游 {s.netloc} 超过 {rt:.0f}s 未响应"}, status_code=504)
    except httpx.RequestError as exc:
        gate.release()
        LOG.warning("upstream error %s: %r", target, exc)
        mark(502, err=exc.__class__.__name__)
        return JSONResponse({"error": "bad_gateway",
                             "detail": f"无法连接上游 {s.netloc}: {exc.__class__.__name__}"}, status_code=502)
    except Exception as exc:
        gate.release()
        mark(500, err=repr(exc))
        return JSONResponse({"error": "proxy_error", "detail": repr(exc)}, status_code=500)

    kind = content_kind(up.headers)
    declared = up.headers.get("content-length")
    if kind and declared and declared.isdigit() and int(declared) > limit:
        kind = None  # 明显太大，放弃改写，直接流式透传

    if kind:
        buf = bytearray()
        oversize = False
        try:
            async for chunk in up.aiter_bytes():  # 已自动解压
                buf.extend(chunk)
                if len(buf) > limit:
                    oversize = True
                    break
        finally:
            await up.aclose()
            gate.release()
        if oversize:
            mark(413, err="oversize")
            return JSONResponse({"error": "payload_too_large",
                                 "detail": f"可改写文本超过 {limit // 1024 // 1024}MB 上限，"
                                           f"可调 MAX_BUFFER_BYTES 或对该挂载关闭改写"},
                                status_code=413)
        try:
            text, enc = decode_body(bytes(buf), up.headers.get("content-type", ""))
            if kind == "html":
                text = rewrite_html(text, mapper,
                                    build_shim(mapper.mount, mapper.external_mount) if R("inject_shim") else "")
            elif kind == "css":
                text = rewrite_css(text, mapper)
            elif kind == "js":
                text = rewrite_js_text(text, mapper)
            else:
                text = rewrite_xml(text, mapper)
        except Exception as exc:  # 改写失败不影响响应，原样吐出
            LOG.warning("rewrite failed %s: %r", target, exc)
            text = bytes(buf).decode("utf-8", "replace")
        payload = text.encode(enc, "xmlcharrefreplace")
        mark(up.status_code, size=len(payload), kind=kind)
        LOG.info("%s %s -> %s %s %.0fms (rewrite:%s %dB)",
                 request.method, "/" + (path or ""), up.status_code, s.netloc,
                 (time.time() - t0) * 1000, kind, len(payload))
        return apply_headers(
            Response(content=payload, status_code=up.status_code),
            collect_response_headers(up, mapper, rewritten=True),
        )

    sent = 0

    async def streamer():
        nonlocal sent
        try:
            async for chunk in up.aiter_raw():
                sent += len(chunk)
                yield chunk
        finally:
            await up.aclose()
            gate.release()
            mark(up.status_code, size=sent, kind="")

    LOG.info("%s %s -> %s %s %.0fms (stream)", request.method, "/" + (path or ""),
             up.status_code, s.netloc, (time.time() - t0) * 1000)
    return apply_headers(
        StreamingResponse(streamer(), status_code=up.status_code),
        collect_response_headers(up, mapper, rewritten=False),
    )


# ---------------------------------------------------------------- 中间件

INTERNAL_PATHS = ("/healthz", "/__rp/health", "/robots.txt", "/__rp", "/favicon.ico")


def want_html(request: Request) -> bool:
    return "text/html" in (request.headers.get("accept") or "")


@app.middleware("http")
async def access_guard(request: Request, call_next):
    # 面向普通访客的代理密码（ACCESS_KEY，环境变量注入，控制台不可改）
    path = request.url.path
    key = runtime.base.access_key
    if not key:
        return await call_next(request)
    if any(path == k or path.startswith(k + "/") for k in ("/healthz", "/__rp", "/robots.txt", "/favicon.ico")):
        return await call_next(request)

    supplied = request.query_params.get("ak") or request.headers.get("x-access-key") or request.cookies.get("rp_ak") or ""
    if supplied and hmac.compare_digest(str(supplied), key):
        if request.query_params.get("ak"):
            # 解锁后清掉 URL 里的明文密钥，再回原路径
            left = [(k, v) for k, v in request.query_params.multi_items() if k != "ak"]
            clean = request.url.replace(query=urlencode(left)) if left else request.url.replace(query="")
            resp = RedirectResponse(str(clean), status_code=302)
            resp.set_cookie("rp_ak", key, path="/", samesite="lax",
                            secure=proxy_scheme(request) == "https", max_age=30 * 86400)
            return resp
        return await call_next(request)

    runtime.metrics.record(mount="-", method=request.method, path=path, status=401,
                           ms=0, size=0, kind="", host="-", err="no_access_key")
    if want_html(request) and runtime.base.show_gate_page and request.method == "GET":
        return HTMLResponse(page("gate.html"), status_code=401)
    return JSONResponse(
        {"error": "unauthorized",
         "detail": "该代理服务需要密码：浏览器首次访问请加 ?ak=密码（会自动写入 Cookie），"
                   "程序调用请带请求头 X-Access-Key"},
        status_code=401,
        headers={"www-authenticate": 'Basic realm="reverse-proxy"'},
    )


# ---------------------------------------------------------------- 静态页

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
_PAGE_CACHE: dict = {}


def page(name: str) -> str:
    # 读静态页并按 mtime 缓存，改样式不用重启
    path = os.path.join(STATIC_DIR, name)
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return "<!doctype html><meta charset=utf-8><title>缺少页面</title>" \
               "<p style='font:14px system-ui;padding:40px'>缺少 static/%s，请确认部署时带上 static 目录。</p>" % name
    cached = _PAGE_CACHE.get(name)
    if not cached or cached[0] != mtime:
        with open(path, encoding="utf-8") as fh:
            _PAGE_CACHE[name] = (mtime, fh.read())
    return _PAGE_CACHE[name][1]


# ---------------------------------------------------------------- 内置路由

@app.get("/healthz")
@app.get("/__rp/health")
async def healthz():
    return {
        "ok": True,
        "version": VERSION,
        "uptime_s": int(time.time() - START_TS),
        "mounts": [{"mount": r.mount or "/", "name": r.name, "upstream": r.upstream}
                   for r in runtime.active_routes()],
        "dynamic": R("allow_dynamic"),
        "websocket": bool(R("websocket_enabled") and HAS_WEBSOCKETS),
    }


@app.get("/robots.txt", include_in_schema=False)
async def robots():
    return Response("User-agent: *\nDisallow: /\n", media_type="text/plain")


ALL_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"]


@app.get("/__rp", include_in_schema=False)
@app.get("/__rp/", include_in_schema=False)
async def console():
    # 控制台：登录、看指标、改配置、增删挂载点、探风控，全在这一个单页里
    return HTMLResponse(page("console.html"))


@app.get("/__rp/gate", include_in_schema=False)
async def gate_page():
    return HTMLResponse(page("gate.html"))


# 访客门户上的搜索引擎首页（点一下 = 经 /proxy/<绝对URL> 打开，不用再手输域名）
PORTAL_ENGINES = (
    ("Google", "https://www.google.com/"),
    ("Bing", "https://www.bing.com/"),
    ("百度", "https://www.baidu.com/"),
    ("搜狗", "https://www.sogou.com/"),
    ("360 搜索", "https://www.so.com/"),
    ("神马搜索", "https://m.sm.cn/"),
    ("头条搜索", "https://so.toutiao.com/"),
    ("DuckDuckGo", "https://duckduckgo.com/"),
    ("Yandex", "https://yandex.com/"),
    ("Yahoo", "https://search.yahoo.com/"),
    ("Naver", "https://search.naver.com/"),
    ("Ecosia", "https://www.ecosia.org/"),
    ("Brave", "https://search.brave.com/"),
    ("Startpage", "https://www.startpage.com/"),
    ("Qwant", "https://www.qwant.com/"),
    ("Mojeek", "https://www.mojeek.com/"),
    ("Ask", "https://www.ask.com/"),
    ("AOL", "https://search.aol.com/"),
)


def unlocked(request: Request) -> bool:
    """访客是否已通过 ACCESS_KEY（无密码模式下恒为 True）。"""
    key = runtime.base.access_key
    if not key:
        return True
    supplied = request.headers.get("x-access-key") or request.cookies.get("rp_ak") or ""
    return bool(supplied) and hmac.compare_digest(str(supplied), key)


def render_portal() -> str:
    """访客首页：一个「输入域名直接代理」的输入框 + 已配置站点的快捷入口。"""
    tpl = page("portal.html")
    dyn_on = bool(R("allow_dynamic"))
    mounts = [r for r in runtime.public_view()["routes"] if r.get("mount") not in ("", "/")]
    if mounts:
        items = "".join(
            f'<a class="site" href="{html_escape(r["mount"])}/">'
            f'<b>{html_escape(r["name"] or r["mount"].lstrip("/"))}</b>'
            f'<span class="path">{html_escape(r["mount"])}/</span>'
            f'<span class="up">{html_escape(r["upstream"])}</span>'
            f'<span class="go"><svg viewBox="0 0 256 256" fill="currentColor" aria-hidden="true">'
            f'<path d="M184.49,136,100.34,220.14a12,12,0,0,1-17-17L159,128,83.31,52.81a12,12,0,1,1,17-17l84.15,84.16a12,12,0,0,1,.03,16.93Z"/></svg></span></a>'
            for r in mounts)
    else:
        items = '<p class="none">还没有配置固定站点 —— 直接在上面输入域名就行。</p>'
    hint = ("输入域名、回车，立刻经本站打开；整页链接、表单、302 都会留在代理里"
            if dyn_on else
            "动态反代已被管理员关闭（ALLOW_DYNAMIC=false 或在控制台切掉）。固定站点仍可用。")
    engines = []
    for name, url in PORTAL_ENGINES:
        host = urlsplit(url).netloc
        icon = ('<span class="go"><svg viewBox="0 0 256 256" fill="currentColor" aria-hidden="true">'
                '<path d="M184.49,136,100.34,220.14a12,12,0,0,1-17-17L159,128,83.31,52.81a12,12,0,1,1,17-17'
                'l84.15,84.16a12,12,0,0,1,.03,16.93Z"/></svg></span>')
        if dyn_on:
            href = f'{settings.dynamic_mount}/{url}'
            engines.append(f'<a class="engine" href="{html_escape(href)}" title="经代理打开 {html_escape(url)}">'
                           f'<b>{html_escape(name)}</b><span class="host">{html_escape(host)}</span>{icon}</a>')
        else:
            engines.append(f'<span class="engine off" title="动态模式已关闭">'
                           f'<b>{html_escape(name)}</b><span class="host">{html_escape(host)}</span></span>')
    repl = {
        "{{ENGINES}}": "".join(engines),
        "{{DYN_MOUNT}}": html_escape(settings.dynamic_mount),
        "{{DYN_SCHEME}}": html_escape(settings.dynamic_default_scheme),
        "{{DYNAMIC_STATE}}": "on" if dyn_on else "off",
        "{{DYN_DISABLED}}": "" if dyn_on else " disabled",
        "{{DYN_OFF_CLASS}}": "" if dyn_on else " off",
        "{{DYN_HINT}}": hint,
        "{{MOUNTS}}": items,
        "{{PILL}}": "已解锁" if runtime.base.access_key else "免密模式",
    }
    for k, v in repl.items():
        tpl = tpl.replace(k, v)
    return tpl


@app.get("/", include_in_schema=False)
async def root(request: Request):
    # 有根挂载 -> 直接反代目标站首页；没有则给访客门户（输入域名直接代理）
    hit = runtime.resolve("/")
    if hit:
        route, rest = hit
        return await forward(request, route.upstream, route.mount, rest)
    return HTMLResponse(render_portal())


@app.get("/__rp/home", include_in_schema=False)
async def portal(request: Request):
    # 访客门户的固定地址：配了根挂载（DEFAULT_TARGET）时 "/" 被那个站占走，就从这里进
    if not unlocked(request):
        if want_html(request) and runtime.base.show_gate_page and request.method == "GET":
            return HTMLResponse(page("gate.html"), status_code=401)
        return JSONResponse({"error": "unauthorized", "detail": "缺少访问密钥，请先解锁"}, status_code=401)
    return HTMLResponse(render_portal())


async def resolve_and_forward(request: Request, path: str) -> Response:
    """按当前挂载表解析路径 -> 转发。挂载表可被控制台实时增删。"""
    full = "/" + (path or "").lstrip("/")
    hit = runtime.resolve(full)
    if not hit:
        runtime.metrics.record(mount="(none)", method=request.method, path=full, status=404,
                               ms=0, size=0, kind="",
                               host="-", err="no_mount")
        return JSONResponse(
            {"error": "no_mount", "path": full,
             "mounts": [r.mount or "/" for r in runtime.active_routes()],
             "hint": f"到 /__rp 控制台添加挂载点，或用动态模式 {settings.dynamic_mount}/<url>"},
            status_code=404,
        )
    route, rest = hit
    return await forward(request, route.upstream, route.mount, rest)


async def ws_tunnel_request(ws: WebSocket, upstream: str, path: str) -> None:
    """一条 WebSocket 隧道的完整流程。"""
    if not (R("websocket_enabled") and HAS_WEBSOCKETS):
        await ws.close(code=1013)
        return
    target = compose_target(upstream, path, str(ws.query_params))
    ok, reason = await target_allowed(target)
    if not ok:
        await ws.close(code=1008)
        return
    t = urlsplit(target)
    ws_url = urlunsplit(("wss" if t.scheme == "https" else "ws", t.netloc, t.path or "/", t.query, ""))
    headers = {
        k: v for k, v in ws.headers.items()
        if k.lower() not in HOP_BY_HOP | WS_HANDSHAKE_HEADERS
        and (R("forward_authorization") or k.lower() != "authorization")
    }
    headers["x-forwarded-host"] = ws.headers.get("host", "")
    subs = [x.strip() for x in ws.headers.get("sec-websocket-protocol", "").split(",") if x.strip()]
    try:
        await ws.accept(subprotocol=subs[0] if subs else None)
    except Exception as exc:
        LOG.warning("ws accept failed: %r", exc)
        return
    app.state.runtime.metrics.record_ws(True)
    await tunnel(ws, ws_url, headers=headers, subprotocols=subs or None)


@app.websocket("/{path:path}")
async def ws_any(ws: WebSocket, path: str = "") -> None:
    if path.startswith("proxy/") and R("allow_dynamic"):
        # 动态模式的 WS：/proxy/https://host/socket
        raw = (ws.scope.get("raw_path") or b"").decode("latin-1", "ignore")
        tail = unquote(raw[len(settings.dynamic_mount):]).lstrip("/") if raw.startswith(settings.dynamic_mount) else path[len("proxy/"):]
        url = tail or (ws.query_params.get("u") or "")
        if "://" not in url:
            url = settings.dynamic_default_scheme + "://" + url
        t = urlsplit(url)
        if t.scheme not in ("http", "https") or not t.netloc:
            await ws.close(code=1008)
            return
        origin = f"{t.scheme}://{t.netloc}"
        await ws_tunnel_request(ws, origin, (t.path or "").lstrip("/"))
        return
    hit = runtime.resolve("/" + (path or "").lstrip("/"))
    if not hit:
        await ws.close(code=1004)
        return
    route, rest = hit
    await ws_tunnel_request(ws, route.upstream, rest)


# ---------------------------------------------------------------- 动态反代 /proxy/<url>


@app.api_route("/proxy", methods=ALL_METHODS, include_in_schema=False)
@app.api_route("/proxy/{rest:path}", methods=ALL_METHODS, include_in_schema=False)
async def dynamic(request: Request, rest: str = "") -> Response:
    if not R("allow_dynamic"):
        return JSONResponse(
            {"error": "dynamic_disabled",
             "detail": "动态反代已关闭；需要固定站点请配置 ROUTE_<名字>=https://... 或 DEFAULT_TARGET"},
            status_code=403,
        )

    # raw_path 未被 Starlette 解码，能保住目标 URL 里的 %2F 等转义
    raw = (request.scope.get("raw_path") or b"").decode("latin-1", "ignore")
    from_query_param = False
    if raw.startswith(settings.dynamic_mount):
        rest = unquote(raw[len(settings.dynamic_mount):]).lstrip("/")
    if not rest:
        rest = request.query_params.get("u") or request.query_params.get("url") or ""
        from_query_param = bool(rest)
    rest = rest.strip()
    if not rest:
        return JSONResponse(
            {"error": "target_required",
             "usage": [f"{settings.dynamic_mount}/<url>", f"{settings.dynamic_mount}?u=<url>"]},
            status_code=400,
        )
    if "://" not in rest:
        rest = settings.dynamic_default_scheme + "://" + rest

    s = urlsplit(rest)
    if s.scheme not in ("http", "https") or not s.netloc:
        return JSONResponse({"error": "bad_url", "detail": "仅支持 http/https 地址"}, status_code=400)

    origin = f"{s.scheme}://{s.netloc}"
    mount = f"{settings.dynamic_mount}/{origin}"
    # ?u= 形式时目标查询串已在 u 内部；路径形式时查询串就是本次请求的 query
    query = s.query if from_query_param else (request.url.query or s.query)
    return await forward(request, origin, mount, (s.path or "").lstrip("/"), query)


app.include_router(admin.router)

# 兜底路由：最后注册，所有未被内置路径命中的请求都按当前挂载表解析
app.add_api_route("/{path:path}", resolve_and_forward, methods=ALL_METHODS,
                  name="catchall", include_in_schema=False)


@app.exception_handler(Exception)
async def unhandled(request: Request, exc: Exception):
    LOG.exception("unhandled error on %s", request.url.path)
    return JSONResponse({"error": "internal", "detail": repr(exc)}, status_code=500)


if __name__ == "__main__":  # 与 run.py 等价，方便 `python main.py` 直接调试
    import uvicorn

    uvicorn.run(
        "main:app",
        host="0.0.0.0",
        port=settings.port,
        log_level=settings.log_level.lower(),
        proxy_headers=True,
        forwarded_allow_ips="*",
        ws="websockets",
    )
