"""端到端回归测试。

  python selftest.py          跑全部两阶段
  python selftest.py --fast   只跑阶段一（主功能）

阶段一：假上游（HTTP + WebSocket echo）+ 真 uvicorn 代理，逐项校验改写与转发。
阶段二：切换环境变量组合，验证 ALLOW_DYNAMIC / REWRITE_* / INJECT_SHIM /
        ACCESS_KEY / DEFAULT_TARGET 根挂载 / SSRF 拦截 均按 README 生效。
阶段三：双密码与控制台 —— 登录签发、只读降级、热改参数、在线增删挂载点、
        状态落盘、指标清零、风控探测接口。
"""
from __future__ import annotations

import os
import signal
import socket
import subprocess
import sys
import time
from typing import Callable, Dict

import httpx

HERE = os.path.dirname(os.path.abspath(__file__))
UP_HTTP, UP_WS = 9123, 9124
results: list[tuple[str, bool, str]] = []


def check(name: str, cond, detail: str = "") -> None:
    ok = bool(cond)
    results.append((name, ok, "" if ok else str(detail)))
    print(f"{'PASS' if ok else 'FAIL':4}  {name}{'' if ok else '   <- ' + str(detail)[:280]}", flush=True)


def port_free(port: int) -> bool:
    with socket.socket() as s:
        return s.connect_ex(("127.0.0.1", port)) != 0


def spawn(args: list[str], env: Dict[str, str] | None = None) -> subprocess.Popen:
    return subprocess.Popen([sys.executable, *args], cwd=HERE, env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def wait_health(url: str, timeout: float = 25.0) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        try:
            if httpx.get(url, timeout=1.5).status_code < 500:
                return True
        except Exception:
            time.sleep(0.25)
    return False


def with_proxy(port: int, overrides: Dict[str, str], body: Callable[[str], None]) -> None:
    env = {
        **os.environ,
        "SKIP_DOTENV": "1",
        "PORT": str(port),
        "ALLOW_DYNAMIC": "true",
        "BLOCK_PRIVATE_NETWORK": "false",
        "READ_TIMEOUT": "10",
        "LOG_LEVEL": "WARNING",
        **overrides,
    }
    px = spawn(["run.py"], env)
    try:
        if not wait_health(f"http://127.0.0.1:{port}/healthz"):
            check(f"代理(端口{port})启动", False, "健康检查超时")
            return
        body(f"http://127.0.0.1:{port}")
    finally:
        px.send_signal(signal.SIGINT)
        try:
            px.wait(timeout=6)
        except subprocess.TimeoutExpired:
            px.kill()


# ---------------------------------------------------------------- 阶段一

def phase_main() -> None:
    def run(BASE: str) -> None:
        c = httpx.Client(timeout=15, follow_redirects=False)
        host = BASE.split("//")[-1]

        r = c.get(f"{BASE}/demo/")
        html = r.text
        check("挂载点返回 200", r.status_code == 200, r.status_code)
        check("绝对路径 /assets/style.css 已改写", 'href="/demo/assets/style.css"' in html)
        check("相对路径 ./favicon.ico 已改写", 'href="/demo/favicon.ico"' in html)
        check("锚点 #sec2 保留", 'href="/demo/docs/intro.html#sec2"' in html)
        check("外链默认也改走动态入口（PROXY_ALL_LINKS）",
              'href="/proxy/https://example.com/outbound"' in html
              and 'href="/proxy/http://cdn.example.com/x.js"' in html, html[:900])
        check("shim 带上全量代理开关 EXT", 'var EXT = "/proxy"' in html, "")
        check("srcset 已改写", "/demo/assets/logo@2x.png 2x" in html)
        check("data-src 懒加载已改写", 'data-src="/demo/assets/lazy.png"' in html)
        check("form action 已改写", 'action="/demo/search"' in html)
        check("meta refresh 已改写", "url=/demo/next.html" in html)
        check("<style> 内 url() 已改写", "url('/demo/assets/bg.png')" in html)
        check("style 属性相对 url 以页面地址解析", "url(/demo/other/tile.png)" in html.replace("'", ""))
        check("已注入 fetch/XHR shim", "data-rp-shim" in html)

        r = c.get(f"{BASE}/demo/assets/style.css")
        check("CSS @font-face 改写", "url(/demo/assets/f.woff2)" in r.text.replace("'", ""))
        check("CSS 相对 url 按 CSS 自身地址解析", "/demo/assets/images/x.png" in r.text)
        check("CSS 外链也改走动态入口", "url(/proxy/https://cdn.example.com/y.png)" in r.text.replace("'", ""), r.text[:300])

        r = c.get(f"{BASE}/demo/app.js")
        check("JS 默认不改写绝对 URL", f"fetch('http://127.0.0.1:{UP_HTTP}/api/data')" in r.text, r.text[:200])
        r = c.get(f"{BASE}/demo/api/data?x=1")
        check("查询串透传", r.json().get("qs") == "/api/data?x=1", r.text[:200])
        r = c.get(f"{BASE}/demo/charset")
        check("GBK 页面按声明字符集回编码", "中文测试" in r.text, r.text[:200])

        r = c.get(f"{BASE}/demo/redirect")
        check("302 不自动跟随", r.status_code == 302, r.status_code)
        check("Location 改写为代理路径", r.headers.get("location") == "/demo/docs/intro.html",
              r.headers.get("location"))
        # 跨域跳转：上游 302 跳到「别的域名」→ 改写成动态入口 /proxy/<绝对URL>，浏览器留在代理里
        ext = f"http://127.0.0.2:{UP_HTTP}/next.html?from=ext"
        r = c.get(f"{BASE}/demo/redir-external")
        check("跨域 302 不自动跟随", r.status_code == 302, r.status_code)
        loc = r.headers.get("location", "")
        check("跨域 Location 改写为动态入口", loc == f"/proxy/{ext}", loc)
        r = c.get(f"{BASE}{loc}")
        check("跟随跨域跳转后仍被代理且拿到页面", r.status_code == 200 and "next page" in r.text,
              f"{r.status_code} {r.text[:120]}")
        check("跨域跳转后页面里的链接仍指回代理", "/proxy/http://127.0.0.2:" in r.text, r.text[:300])
        r = c.get(f"{BASE}/demo/refresh-external")
        check("Refresh 头跨域也改写", r.headers.get("refresh") == f"0; url=/proxy/{ext}",
              r.headers.get("refresh"))
        cookie = c.get(f"{BASE}/demo/").headers.get("set-cookie", "")
        check("Set-Cookie 去掉 Domain", "Domain=" not in cookie, cookie)
        check("Set-Cookie Path 加挂载前缀", "Path=/demo/" in cookie, cookie)

        r = c.get(f"{BASE}/demo/echohead",
                  headers={"x-keep": "1", "cookie": "a=b", "connection": "keep-alive, X-Leak-Me"})
        head = r.json()
        check("自定义请求头透传", head.get("x-keep") == "1")
        check("Cookie 透传", head.get("cookie") == "a=b")
        check("Host 换成上游主机", head.get("host") == f"127.0.0.1:{UP_HTTP}", head.get("host"))
        check("客户端 hop-by-hop 头不外泄", "X-Leak-Me" not in str(head.get("connection", "")),
              head.get("connection"))
        r = c.get(f"{BASE}/demo/echohead",
                  headers={"referer": f"http://{host}/demo/docs/a.html?x=1", "origin": f"http://{host}"})
        hh = r.json()
        check("Referer 换回上游口径", hh.get("referer") == f"http://127.0.0.1:{UP_HTTP}/docs/a.html?x=1",
              hh.get("referer"))
        check("Origin 换回上游口径", hh.get("origin") == f"http://127.0.0.1:{UP_HTTP}", hh.get("origin"))
        check("附带 x-reverse-proxy 响应头", "python-rp" in r.headers.get("x-reverse-proxy", ""))
        check("不泄露上游 Server 头", "UpstreamLeakTest" not in str(r.headers.get("server", "")),
              r.headers.get("server"))
        check("x-frame-options 被剥离", "x-frame-options" not in r.headers)

        r = c.post(f"{BASE}/demo/", content="hello=1", headers={"content-type": "text/plain"})
        check("POST body 转发", r.json().get("echo") == "hello=1", r.text[:200])
        r = c.get(f"{BASE}/demo/big")
        check("二进制大文件透传完整", len(r.content) == 300 * 1024, len(r.content))
        check("非文本走流式不改写", "x-reverse-proxy" in r.headers)

        r = c.get(f"{BASE}/proxy/?u=http://127.0.0.1:{UP_HTTP}/next.html?t=1")
        check("动态 ?u= 模式可用", r.status_code == 200 and "/proxy/" in r.text, r.text[:200])
        r = c.get(f"{BASE}/proxy/?u=http://127.0.0.1:{UP_HTTP}/api/data")
        check("动态模式查询串取自 u", r.json().get("qs") == "/api/data", r.text[:200])
        r = c.get(f"{BASE}/proxy/127.0.0.1:{UP_HTTP}/next.html?z=9")
        check("动态裸主机自动补协议", r.status_code == 200 and "/proxy/" in r.text, r.text[:120])
        check("动态缺目标返回 400", c.get(f"{BASE}/proxy/").status_code == 400)

        check("/healthz 命中内置", c.get(f"{BASE}/healthz").json().get("ok") is True)
        check("/robots.txt 禁止索引", "Disallow" in c.get(f"{BASE}/robots.txt").text)
        cp = c.get(f"{BASE}/__rp").text
        check("控制台页可渲染", "<title>反代控制台</title>" in cp and "风控探测" in cp, cp[:120])

        try:
            import asyncio

            import websockets

            async def probe():
                async with websockets.connect(f"ws://{host}/wsd/socket") as w:
                    await w.send("ping-123")
                    return await asyncio.wait_for(w.recv(), timeout=8)

            check("WebSocket 双向透传", asyncio.run(probe()) == "echo:ping-123")
        except Exception as exc:
            check("WebSocket 双向透传", False, repr(exc))

    with_proxy(9125, {
        "ROUTE_DEMO": f"http://127.0.0.1:{UP_HTTP}",
        "ROUTE_WSD": f"http://127.0.0.1:{UP_WS}",
        "DYNAMIC_DEFAULT_SCHEME": "http",
    }, run)


# ---------------------------------------------------------------- 阶段二

def phase_toggles() -> None:
    U = f"http://127.0.0.1:{UP_HTTP}"

    def dyn_off(BASE: str) -> None:
        r = httpx.get(f"{BASE}/proxy/?u={U}/", timeout=10, follow_redirects=False)
        check("ALLOW_DYNAMIC=false 关闭动态模式", r.status_code == 403 and "dynamic_disabled" in r.text,
              r.status_code)
        # 动态入口关掉后跨域改写无处可去：外链保持原样，同源照旧
        html = httpx.get(f"{BASE}/x/", timeout=10).text
        check("动态关闭时外链保持原样", 'href="https://example.com/outbound"' in html
              and "/proxy/https://" not in html, html[:300])
        check("动态关闭时同源链接照旧改写", 'href="/x/assets/style.css"' in html, html[:200])

    def no_rewrite(BASE: str) -> None:
        r = httpx.get(f"{BASE}/x/", timeout=10, follow_redirects=False)
        check("REWRITE_HTML=false 原样返回", 'href="/assets/style.css"' in r.text, r.text[:200])
        check("INJECT_SHIM=false 不注入脚本", "data-rp-shim" not in r.text)

    def js_rewrite(BASE: str) -> None:
        r = httpx.get(f"{BASE}/x/app.js", timeout=10)
        check("REWRITE_JS=true 改写 JS 内同源 URL",
              r.status_code == 200 and "fetch('/x/api/data')" in r.text
              and f"http://127.0.0.1:{UP_HTTP}/api/data" not in r.text, r.text[:280])
        check("REWRITE_JS 不动外链", "https://cdn.example.com/keep.js" in r.text, r.text[:280])

    def keyed(BASE: str) -> None:
        r = httpx.get(f"{BASE}/x/", timeout=10, follow_redirects=False)
        check("ACCESS_KEY 无密钥拦 401", r.status_code == 401, r.status_code)
        r = httpx.get(f"{BASE}/x/?ak=secret99", timeout=10, follow_redirects=False)
        check("ak 放行：302 到干净地址并下发 Cookie",
              r.status_code == 302 and r.headers.get("location", "").endswith("/x/")
              and "rp_ak=secret99" in r.headers.get("set-cookie", ""), (r.status_code, r.headers.get("location")))
        r = httpx.get(f"{BASE}/x/?q=1&ak=secret99", timeout=10, follow_redirects=False)
        check("解锁时保留其它查询参数", r.headers.get("location", "").endswith("/x/?q=1"),
              r.headers.get("location"))
        r = httpx.get(f"{BASE}/x/", timeout=10, cookies={"rp_ak": "secret99"})
        check("放行后链接照常改写", 'href="/x/assets/style.css"' in r.text, r.text[:200])
        g = httpx.get(f"{BASE}/x/", timeout=10, headers={"accept": "text/html,*/*"}, follow_redirects=False)
        check("浏览器无密钥 -> 解锁页而非 JSON", g.status_code == 401 and "输入访问密码" in g.text, g.text[:120])
        j = httpx.get(f"{BASE}/x/", timeout=10, headers={"accept": "application/json"}, follow_redirects=False)
        check("程序调用无密钥 -> JSON 401", j.status_code == 401 and "unauthorized" in j.text, j.text[:120])
        check("X-Access-Key 头可用",
              httpx.get(f"{BASE}/x/", timeout=10, headers={"x-access-key": "secret99"}).status_code == 200)

    def root_mount(BASE: str) -> None:
        r = httpx.get(f"{BASE}/", timeout=10, follow_redirects=False)
        check("DEFAULT_TARGET 根挂载生效", r.status_code == 200 and "demo upstream" in r.text, r.text[:150])
        check("根挂载不加多余前缀", 'href="/assets/style.css"' in r.text, r.text[200:400])
        check("根挂载下 /__rp 控制台仍在", "反代控制台" in httpx.get(f"{BASE}/__rp", timeout=10).text)
        check("根挂载下 /healthz 仍在", httpx.get(f"{BASE}/healthz", timeout=10).status_code == 200)
        check("根挂载 Cookie Path=/", "Path=/;" in r.headers.get("set-cookie", ""), r.headers.get("set-cookie"))

    def ssrf(BASE: str) -> None:
        r = httpx.get(f"{BASE}/proxy/{U}/", timeout=10, follow_redirects=False)
        check("BLOCK_PRIVATE_NETWORK=true 拦内网", r.status_code == 403 and "内网" in r.text, r.text[:150])
        r = httpx.get(f"{BASE}/proxy/http://localhost:1/healthz", timeout=10, follow_redirects=False)
        check("拦 localhost 主机名", r.status_code == 403, r.text[:120])
        r = httpx.get(f"{BASE}/proxy/http://169.254.169.254/latest/meta-data/", timeout=15,
                      follow_redirects=False)
        check("拦云元数据地址", r.status_code in (403, 502, 504), r.text[:120])

    def no_cross(BASE: str) -> None:
        r = httpx.get(f"{BASE}/x/redir-external", timeout=10, follow_redirects=False)
        ext = f"http://127.0.0.2:{UP_HTTP}/next.html?from=ext"
        check("关掉跨域跳转后 Location 原样外链", r.status_code == 302 and r.headers.get("location") == ext,
              r.headers.get("location"))
        r = httpx.get(f"{BASE}/x/redirect", timeout=10, follow_redirects=False)
        check("关掉跨域跳转不影响同源跳转", r.headers.get("location") == "/x/docs/intro.html",
              r.headers.get("location"))

    def no_dyn_redirect(BASE: str) -> None:
        # 动态入口被关时，跨域改写没有去处：保留为绝对外链
        r = httpx.get(f"{BASE}/x/redir-external", timeout=10, follow_redirects=False)
        ext = f"http://127.0.0.2:{UP_HTTP}/next.html?from=ext"
        check("动态关闭时跨域 Location 保留原样", r.headers.get("location") == ext, r.headers.get("location"))

    with_proxy(9131, {"ALLOW_DYNAMIC": "false", "ROUTE_X": U}, dyn_off)
    with_proxy(9132, {"REWRITE_HTML": "false", "INJECT_SHIM": "false", "ROUTE_X": U}, no_rewrite)
    with_proxy(9133, {"REWRITE_JS": "true", "ROUTE_X": U}, js_rewrite)
    with_proxy(9134, {"ACCESS_KEY": "secret99", "ROUTE_X": U}, keyed)
    with_proxy(9135, {"DEFAULT_TARGET": U}, root_mount)
    with_proxy(9136, {"BLOCK_PRIVATE_NETWORK": "true", "ROUTE_X": U}, ssrf)
    def no_all_links(BASE: str) -> None:
        html = httpx.get(f"{BASE}/x/", timeout=10).text
        css = httpx.get(f"{BASE}/x/assets/style.css", timeout=10).text
        check("PROXY_ALL_LINKS=false 外链保持原样",
              'href="https://example.com/outbound"' in html and 'href="//cdn.example.com/x.js"' in html
              and "/proxy/https://" not in html, html[:300])
        check("PROXY_ALL_LINKS=false 同源照旧改写", 'href="/x/assets/style.css"' in html, html[:200])
        check("PROXY_ALL_LINKS=false CSS 外链不动", "url(https://cdn.example.com/y.png)" in css.replace("'", ""),
              css[:200])
        check("PROXY_ALL_LINKS=false shim 不带 EXT", 'var EXT = ""' in html, "")
        check("PROXY_ALL_LINKS=false 不影响跨域 302 改写（仍是 /proxy/…）",
              httpx.get(f"{BASE}/x/redir-external", timeout=10, follow_redirects=False).headers.get("location", "")
              .startswith("/proxy/http://127.0.0.2:"), "")

    with_proxy(9131, {"PROXY_ALL_REDIRECTS": "false", "ROUTE_X": U}, no_cross)
    with_proxy(9132, {"PROXY_ALL_LINKS": "false", "ROUTE_X": U}, no_all_links)
    with_proxy(9132, {"ALLOW_DYNAMIC": "false", "ROUTE_X": U}, no_dyn_redirect)


# ---------------------------------------------------------------- 阶段三

def phase_console() -> None:
    U = f"http://127.0.0.1:{UP_HTTP}"
    STATE = os.path.join(HERE, "_state_test.json")
    if os.path.exists(STATE):
        os.remove(STATE)

    def console_api(BASE: str) -> None:
        A = f"{BASE}/__rp/api"

        def bad(msg: str, cond, d: str = "") -> None:
            check(msg, cond, d)

        # 未登录：读接口与写接口都要 401
        bad("未登录读 overview -> 401", httpx.get(A + "/overview", timeout=10).status_code == 401)
        bad("未登录写 config -> 401",
            httpx.post(A + "/config", json={"bools": {"rewrite_html": False}}, timeout=10).status_code == 401)
        r = httpx.post(A + "/login", json={"key": "wrong-key"}, timeout=10)
        bad("控制台密码错误 -> 401", r.status_code == 401 and "不正确" in r.text, r.text[:120])
        r = httpx.post(A + "/login", json={"key": "ck_secret"}, timeout=10)
        bad("控制台密码正确 -> 发令牌且非只读", r.status_code == 200 and r.json().get("token")
            and r.json().get("readonly") is False, r.text[:160])
        tk = r.json().get("token", "")
        H = {"x-rp-token": tk}
        bad("伪造令牌被拒", httpx.get(A + "/overview", headers={"x-rp-token": tk[:-4] + "zzzz"},
                                    timeout=10).status_code == 401)
        ov = httpx.get(A + "/overview", headers=H, timeout=10).json()
        bad("overview 结构完整", all(k in ov for k in ("meta", "config", "metrics", "logs", "selfcheck"))
            and ov["meta"]["console_readonly"] is False, list(ov))
        bad("selfcheck 产出可渲染的告警项",
            ov["selfcheck"] and all({"lvl", "msg"} <= set(a) for a in ov["selfcheck"])
            and any("BLOCK_PRIVATE_NETWORK" in a["msg"] for a in ov["selfcheck"]), ov["selfcheck"])
        bad("schema 给出数值范围", "read_timeout" in httpx.get(A + "/schema", headers=H, timeout=10).json())

        # 热改开关：关掉动态 -> 立即 403，再打开 -> 立即 200
        dyn = f"{BASE}/proxy/?u={U}/"
        CK = {"rp_ak": "ak_secret"}          # 这台实例设了 ACCESS_KEY，业务路径要带访客密码
        bad("带 Cookie 可访问业务路径", httpx.get(f"{BASE}/x/", cookies=CK, timeout=10).status_code == 200)
        bad("改前动态模式可用", httpx.get(dyn, cookies=CK, timeout=10, follow_redirects=False).status_code == 200)
        r = httpx.post(A + "/config", headers=H, json={"bools": {"allow_dynamic": False}}, timeout=10)
        bad("热改 allow_dynamic", r.status_code == 200 and r.json()["changed"] == ["allow_dynamic"], r.text[:150])
        bad("改后动态立即 403（无需重启）",
            httpx.get(dyn, cookies=CK, timeout=10, follow_redirects=False).status_code == 403)
        httpx.post(A + "/config", headers=H, json={"bools": {"allow_dynamic": True}}, timeout=10)
        bad("改回后动态恢复 200",
            httpx.get(dyn, cookies=CK, timeout=10, follow_redirects=False).status_code == 200)
        r = httpx.post(A + "/config", headers=H, json={"nums": {"read_timeout": 3.5}}, timeout=10)
        bad("数值改动写进覆盖层", r.status_code == 200
            and r.json()["config"]["nums"]["read_timeout"] == 3.5, r.text[:150])
        bad("越界数值被拒", httpx.post(A + "/config", headers=H, json={"nums": {"read_timeout": 9999}},
                                     timeout=10).status_code == 422
            or httpx.post(A + "/config", headers=H, json={"nums": {"read_timeout": 9999}}, timeout=10).status_code == 400)
        bad("白名单外配置项被拒",
            httpx.post(A + "/config", headers=H, json={"bools": {"access_key": True}}, timeout=10).status_code == 400)

        # 挂载点：加 -> 立刻可访问；改上游 -> 立刻变；删 -> 立刻 404
        r = httpx.post(A + "/routes", headers=H, json={"name": "live", "upstream": U}, timeout=10)
        bad("新增挂载点", r.status_code == 200 and r.json()["route"]["mount"] == "/live", r.text[:160])
        r = httpx.get(f"{BASE}/live/", cookies=CK, timeout=10, follow_redirects=False)
        bad("新挂载点立即生效", r.status_code == 200 and "demo upstream" in r.text, r.status_code)
        bad("重名挂载被拒", httpx.post(A + "/routes", headers=H,
                                    json={"name": "live", "upstream": U}, timeout=10).status_code == 400)
        bad("内置路径被拒", httpx.post(A + "/routes", headers=H,
                                    json={"name": "healthz", "upstream": U}, timeout=10).status_code == 400)
        bad("非法上游被拒", httpx.post(A + "/routes", headers=H,
                                    json={"name": "ok1", "upstream": "ftp://x"}, timeout=10).status_code == 400)
        r = httpx.patch(A + "/routes/live", headers=H, json={"upstream": U + "/docs"}, timeout=10)
        bad("改上游生效", r.status_code == 200 and r.json()["route"]["upstream"].endswith("/docs"), r.text[:160])
        bad("删除挂载点", httpx.delete(A + "/routes/live", headers=H, timeout=10).status_code == 200)
        bad("删除后路径立即 404", httpx.get(f"{BASE}/live/", cookies=CK, timeout=10).status_code == 404)
        bad("删不存在的挂载点报错",
            httpx.delete(A + "/routes/nope", headers=H, timeout=10).status_code == 400)

        # 指标与日志
        httpx.get(f"{BASE}/x/", cookies=CK, timeout=10)
        httpx.get(f"{BASE}/no-such-mount", cookies=CK, timeout=10)
        met = httpx.get(A + "/overview", headers=H, timeout=10).json()["metrics"]
        bad("指标计数累积", met["total"] >= 2 and met["recent"], {k: met[k] for k in ("total", "status_class")})
        bad("按挂载聚合", "(root)" in met["mounts"] or "x" in met["mounts"] or len(met["mounts"]) >= 1,
            list(met["mounts"]))
        bad("404 计入错误", met["status_class"].get("4xx", 0) >= 1, met["status_class"])
        bad("延迟分位数存在", set(met["latency"]) == {"p50", "p95", "p99", "avg"}, met["latency"])
        bad("清空指标", httpx.post(A + "/metrics/clear", headers=H, timeout=10).status_code == 200
            and httpx.get(A + "/overview", headers=H, timeout=10).json()["metrics"]["total"] == 0)

        # 风控探测
        r = httpx.post(A + "/probe", headers=H, json={"url": U + "/"}, timeout=15)
        pv = r.json()
        bad("探测接口返回三级结论", r.status_code == 200 and pv.get("verdict") in ("pass", "partial", "blocked")
            and isinstance(pv.get("signals"), list) and pv.get("notes"), r.text[:200])
        bad("探测记录状态与耗时", isinstance(pv.get("status"), int) and pv.get("latency_ms", 0) > 0,
            {k: pv.get(k) for k in ("status", "latency_ms", "content_type")})
        r = httpx.post(A + "/probe", headers=H, json={"url": "http://127.0.0.1:9/"}, timeout=15)
        bad("不可达目标给出 blocked", r.json().get("verdict") == "blocked", r.text[:160])

        # 落盘 / 读回 / 回基线
        httpx.post(A + "/config", headers=H, json={"bools": {"rewrite_css": False}}, timeout=10)
        httpx.post(A + "/routes", headers=H, json={"name": "kept", "upstream": U}, timeout=10)
        r = httpx.post(A + "/state", headers=H, json={"action": "save"}, timeout=10)
        bad("状态落盘成功", r.status_code == 200 and os.path.exists(STATE), r.text[:160])
        bad("落盘内容含挂载与开关", "kept" in open(STATE, encoding="utf-8").read())
        r = httpx.post(A + "/state", headers=H, json={"action": "reset"}, timeout=10)
        bad("回基线后新增挂载消失", r.status_code == 200
            and all(x["name"] != "kept" for x in r.json()["config"]["routes"]), r.text[:160])
        bad("非法 action -> 400",
            httpx.post(A + "/state", headers=H, json={"action": "nope"}, timeout=10).status_code == 400)
        bad("回基线后 /kept 立即 404", httpx.get(f"{BASE}/kept/", cookies=CK, timeout=10).status_code == 404)

        # 前端资源真的被服务（不是 404/占位）
        gp = httpx.get(f"{BASE}/__rp", timeout=10, headers={"accept": "text/html"}).text
        bad("控制台含双密码说明与矩阵", "CONSOLE_KEY" in gp and "能力矩阵" in gp and "sessionStorage" in gp, gp[:120])
        bad("解锁页可访问", "访问密码" in httpx.get(f"{BASE}/__rp/gate", timeout=10).text)

    def readonly(BASE: str) -> None:
        A = f"{BASE}/__rp/api"
        w = httpx.get(A + "/whoami", timeout=10).json()
        check("无 CONSOLE_KEY -> whoami 只读", w["readonly"] is True and w["console_key_set"] is False
              and w["access_key_set"] is True, w)
        r = httpx.post(A + "/login", json={"key": "nope"}, timeout=10)
        check("只读模式仍校验密码", r.status_code == 401, r.text[:120])
        tk = httpx.post(A + "/login", json={"key": "ak_secret"}, timeout=10).json()["token"]
        H = {"x-rp-token": tk}
        check("可用 ACCESS_KEY 进只读控制台",
              httpx.get(A + "/overview", headers=H, timeout=10).status_code == 200)
        r = httpx.post(A + "/config", headers=H, json={"bools": {"rewrite_html": False}}, timeout=10)
        check("只读模式写接口 -> 403", r.status_code == 403 and "CONSOLE_KEY" in r.text, r.text[:140])
        check("只读模式新增挂载 -> 403",
              httpx.post(A + "/routes", headers=H, json={"name": "z", "upstream": "http://127.0.0.1:1"},
                         timeout=10).status_code == 403)
        check("只读模式探测 -> 403", httpx.post(A + "/probe", headers=H, json={"url": "http://x"},
                                            timeout=10).status_code == 403)

    def naked(BASE: str) -> None:
        A = f"{BASE}/__rp/api"
        w = httpx.get(A + "/whoami", timeout=10).json()
        check("两密码全未设 -> whoami 全 false", not w["logged_in"] and not w["readonly"]
              or (w["access_key_set"] is False and w["console_key_set"] is False), w)
        r = httpx.post(A + "/login", json={"key": "x"}, timeout=10)
        check("全裸机登录 -> 403 停用控制台", r.status_code == 403, r.text[:140])
        check("全裸机读接口 -> 403", httpx.get(A + "/overview", timeout=10).status_code == 403)

    def portal(BASE: str) -> None:
        # 无根挂载 + 设了 ACCESS_KEY："/" 是访客门户，未解锁先见解锁页
        h = {"accept": "text/html,application/xhtml+xml"}
        r = httpx.get(f"{BASE}/", headers=h, timeout=10, follow_redirects=False)
        check("未解锁访问 / -> 401 解锁页", r.status_code == 401 and "访问密码" in r.text, r.status_code)
        CK = {"rp_ak": "ak_secret"}
        r = httpx.get(f"{BASE}/", cookies=CK, timeout=10, follow_redirects=False)
        check("解锁后 / 是访客门户（不再 302 控制台）", r.status_code == 200 and 'id="dq"' in r.text
              and "/x/" in r.text and "已配置的站点" in r.text, r.status_code)
        check("门户带出动态入口与默认协议", 'data-mount="/proxy"' in r.text and 'data-scheme="https"' in r.text
              and 'data-dyn="on"' in r.text, r.text[:400])
        check("门户里已配置站点是快捷链接", 'class="site" href="/x/"' in r.text, "")
        check("门户搜索引擎只剩 Bing，入口指向 /proxy/https://www.bing.com/",
              'class="engine" href="/proxy/https://www.bing.com/"' in r.text
              and r.text.count('class="engine"') == 1
              and "/proxy/https://www.baidu.com/" not in r.text
              and "/proxy/https://www.google.com/" not in r.text
              and "/proxy/https://duckduckgo.com/" not in r.text, r.text.count('class="engine"'))
        check("解锁后落到门户会自动前往代理版 Bing（可取消）",
              'data-auto="/proxy/https://www.bing.com/"' in r.text and 'id="autonote"' in r.text
              and "留在此页，输入其它域名" in r.text, "")
        r = httpx.get(f"{BASE}/__rp/home", timeout=10, follow_redirects=False)
        check("/__rp/home 未解锁 -> 401", r.status_code == 401, r.status_code)
        r = httpx.get(f"{BASE}/__rp/home", cookies=CK, timeout=10, follow_redirects=False)
        check("/__rp/home 解锁后可进门户", r.status_code == 200 and 'id="dq"' in r.text, r.status_code)
        check("/__rp/home 不自动跳转（只有 / 门户自动去 Bing）", 'data-auto=""' in r.text, "")
        # 门户输入 -> 动态入口真的可用
        r = httpx.get(f"{BASE}/proxy/http://127.0.0.1:{UP_HTTP}/next.html", cookies=CK, timeout=10,
                      follow_redirects=False)
        check("门户引导的 /proxy/<绝对URL> 可打开", r.status_code == 200 and "next page" in r.text,
              r.status_code)

    def portal_no_dyn(BASE: str) -> None:
        # 根挂载占走 "/" -> 门户在 /__rp/home；动态关 -> 输入框禁用并提示
        r = httpx.get(f"{BASE}/", timeout=10, follow_redirects=False)
        check("根挂载占走 / 仍是原站", r.status_code == 200 and "demo upstream" in r.text, r.status_code)
        r = httpx.get(f"{BASE}/__rp/home", timeout=10, follow_redirects=False)
        check("根挂载时 /__rp/home 仍可达门户", r.status_code == 200 and 'id="dq"' in r.text, r.status_code)
        check("动态关闭时门户禁用输入并说明", r.status_code == 200 and " disabled" in r.text
              and 'data-dyn="off"' in r.text and "ALLOW_DYNAMIC=false" in r.text, r.text[:300])
        check("动态关闭时搜索引擎入口置灰且不带链接", 'class="engine off"' in r.text
              and 'href="/proxy/https://www.bing.com/"' not in r.text, r.text[:300])

    with_proxy(9137, {"CONSOLE_KEY": "ck_secret", "ACCESS_KEY": "ak_secret", "STATE_PATH": STATE,
                      "ROUTE_X": U, "AUTO_LOAD_STATE": "false"}, console_api)
    with_proxy(9138, {"ACCESS_KEY": "ak_secret", "ROUTE_X": U}, readonly)
    with_proxy(9139, {"ROUTE_X": U}, naked)
    with_proxy(9137, {"ACCESS_KEY": "ak_secret", "ROUTE_X": U}, portal)
    with_proxy(9138, {"DEFAULT_TARGET": U, "ALLOW_DYNAMIC": "false"}, portal_no_dyn)
    if os.path.exists(STATE):
        os.remove(STATE)


# ---------------------------------------------------------------- 入口

def main() -> int:
    ports = [UP_HTTP, UP_WS, 9125, 9131, 9132, 9133, 9134, 9135, 9136, 9137, 9138, 9139]
    busy = [p for p in ports if not port_free(p)]
    if busy:
        print(f"端口 {busy} 被占用，释放后再跑")
        return 2
    up = spawn(["demo_upstream.py", str(UP_HTTP)])
    try:
        time.sleep(1.2)
        if not wait_health(f"http://127.0.0.1:{UP_HTTP}/"):
            print("假上游启动失败")
            return 2
        phase_main()
        if "--fast" not in sys.argv:
            phase_toggles()
            phase_console()
    finally:
        up.terminate()
        try:
            up.wait(timeout=5)
        except subprocess.TimeoutExpired:
            up.kill()
    bad = [n for n, ok, _ in results if not ok]
    print("-" * 60)
    print(f"{len(results) - len(bad)}/{len(results)} 通过"
          + ("  |  ALL PASS" if not bad else f"  |  失败项: {bad}"))
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
