"""控制台后端：登录签发、配置读写、挂载点增删、风控探测、日志与指标。

鉴权设计（对应「两道密码」）
  * ACCESS_KEY  —— 给普通访客用代理时的密码，走 Cookie / ?ak=
  * CONSOLE_KEY —— 进控制台的密码，只走请求头 X-RP-Token
    控制台 token 用 HMAC(CONSOLE_KEY) 签名 + 过期时间，不落 Cookie，
    因此天然没有 CSRF 面；跨站脚本也拿不到（前端只存 sessionStorage）。
  * CONSOLE_KEY 未设置时：控制台只读，所有写接口返回 403，避免裸奔。
"""
from __future__ import annotations

import hashlib
import hmac
import time
from collections import deque
from typing import Any, Deque, Dict, List

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request

from probe import analyze
from runtime import NUM_FIELDS, StateError

router = APIRouter(prefix="/__rp/api")

# ---------------------------------------------------------------- 令牌


def _secret(key: str) -> bytes:
    return hashlib.sha256(f"rp-console|{key}".encode()).digest()


def make_token(key: str, ttl: int) -> str:
    exp = int(time.time()) + max(60, ttl)
    sig = hmac.new(_secret(key), str(exp).encode(), hashlib.sha256).hexdigest()[:40]
    return f"{exp}.{sig}"


def verify_token(token: str, key: str) -> bool:
    if not token or not key:
        return False
    try:
        exp, sig = token.split(".", 1)
        exp_i = int(exp)
    except ValueError:
        return False
    if exp_i < time.time():
        return False
    want = hmac.new(_secret(key), exp.encode(), hashlib.sha256).hexdigest()[:40]
    return hmac.compare_digest(sig, want)


def client_ip(request: Request) -> str:
    xf = request.headers.get("x-forwarded-for", "")
    return xf.split(",")[0].strip() if xf else (request.client.host if request.client else "unknown")


# ---------------------------------------------------------------- 登录限速

_attempts: Dict[str, Deque[float]] = {}


def _too_many(ip: str, limit: int, window: int) -> bool:
    now = time.time()
    q = _attempts.setdefault(ip, deque(maxlen=max(16, limit * 4)))
    while q and now - q[0] > window:
        q.popleft()
    return len(q) >= limit


def _mark(ip: str) -> None:
    _attempts.setdefault(ip, deque(maxlen=64)).append(time.time())


def _clear(ip: str) -> None:
    _attempts.pop(ip, None)


# ---------------------------------------------------------------- 依赖


def st(request: Request):
    return request.app.state


def auth_key(s) -> str:
    """签发/校验令牌用的密钥：优先 CONSOLE_KEY；没设就退化成 ACCESS_KEY（只读）。"""
    return s.settings.console_key or s.settings.access_key


def guard_read(request: Request) -> str:
    """读取运行数据（挂载点、指标、日志）必须有有效令牌。"""
    s = st(request)
    key = auth_key(s)
    if not key:
        raise HTTPException(403, "未设置 CONSOLE_KEY 也未设置 ACCESS_KEY，控制台不可用")
    if not verify_token(request.headers.get("x-rp-token", ""), key):
        raise HTTPException(401, "未登录或会话已过期，请重新输入密码")
    return "reader"


def guard(request: Request) -> str:
    """写操作：必须单独设置 CONSOLE_KEY 才放行。"""
    s = st(request)
    if not s.settings.console_key:
        raise HTTPException(403, "未设置 CONSOLE_KEY，控制台为只读模式，无法修改配置")
    return guard_read(request)


# ---------------------------------------------------------------- 登录


@router.post("/login")
async def login(request: Request):
    s = st(request)
    settings = s.settings
    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(400, "需要 JSON body") from None
    key = str(payload.get("key") or "").strip()
    ip = client_ip(request)
    if settings.login_max_attempts and _too_many(ip, settings.login_max_attempts, settings.login_window):
        raise HTTPException(429, f"尝试过于频繁，{settings.login_window}s 后再试")
    _mark(ip)
    want = auth_key(st(request))          # CONSOLE_KEY，缺省退化为 ACCESS_KEY
    if not want:
        raise HTTPException(403, "两个密码环境变量都没设，控制台已停用；请设置 CONSOLE_KEY")
    if not hmac.compare_digest(key, want):
        raise HTTPException(401, "密码不正确")
    _clear(ip)
    return {"readonly": not bool(settings.console_key),
            "token": make_token(want, settings.session_ttl),
            "expires_in": settings.session_ttl}


@router.get("/whoami")
async def whoami(request: Request):
    s = st(request)
    token = request.headers.get("x-rp-token", "")
    key = auth_key(s)
    return {"console_key_set": bool(s.settings.console_key),
            "access_key_set": bool(s.settings.access_key),
            "logged_in": bool(key and verify_token(token, key)),
            "readonly": not bool(s.settings.console_key)}


# ---------------------------------------------------------------- 快照


@router.get("/overview", dependencies=[Depends(guard_read)])
async def overview(request: Request):
    s = st(request)
    return {
        "meta": {
            "version": s.version,
            "uptime_s": int(time.time() - s.started),
            "host": request.headers.get("host", ""),
            "scheme": (request.headers.get("x-forwarded-proto") or request.url.scheme),
            "python": s.python,
            "fastapi": s.fastapi_version,
            "websocket_lib": s.has_ws,
            "console_readonly": not bool(s.settings.console_key),
            "access_key_set": bool(s.settings.access_key),
            "dynamic_mount": s.settings.dynamic_mount,
        },
        "config": s.runtime.public_view(),
        "metrics": s.runtime.metrics.snapshot(),
        "logs": s.runtime.logs.tail(60),
        "selfcheck": s.selfcheck,
    }


@router.get("/logs", dependencies=[Depends(guard_read)])
async def logs(request: Request, since: float = 0.0, n: int = 80):
    return {"rows": st(request).runtime.logs.tail(min(300, max(1, n)), since)}


# ---------------------------------------------------------------- 配置写


@router.post("/config", dependencies=[Depends(guard)])
async def patch_config(request: Request):
    s = st(request)
    try:
        data = await request.json()
    except Exception:
        raise HTTPException(400, "需要 JSON body") from None
    changed: List[str] = []
    try:
        for k, v in (data.get("bools") or {}).items():
            s.runtime.set_flag(k, bool(v))
            changed.append(k)
        for k, v in (data.get("nums") or {}).items():
            s.runtime.set_num(k, v)
            changed.append(k)
    except StateError as exc:
        raise HTTPException(400, str(exc)) from None
    if not changed:
        raise HTTPException(400, "没有可应用的改动")
    return {"ok": True, "changed": changed, "config": s.runtime.public_view()}


@router.get("/schema", dependencies=[Depends(guard_read)])
async def schema():
    """给前端做输入校验用（类型与允许范围）。"""
    return {k: {"type": v[0].__name__, "range": list(v[1]) if v[1] else None}
            for k, v in NUM_FIELDS.items()}


# ---------------------------------------------------------------- 挂载点


@router.post("/routes", dependencies=[Depends(guard)])
async def add_route(request: Request):
    s = st(request)
    try:
        data = await request.json()
    except Exception:
        raise HTTPException(400, "需要 JSON body") from None
    try:
        route = s.runtime.add_route(str(data.get("name") or ""), str(data.get("upstream") or ""))
    except StateError as exc:
        raise HTTPException(400, str(exc)) from None
    return {"ok": True, "route": {"name": route.name, "mount": route.mount, "upstream": route.upstream},
            "config": s.runtime.public_view()}


@router.patch("/routes/{name}", dependencies=[Depends(guard)])
async def edit_route(name: str, request: Request):
    s = st(request)
    try:
        data = await request.json()
    except Exception:
        raise HTTPException(400, "需要 JSON body") from None
    try:
        route = s.runtime.update_route(name, str(data.get("upstream") or ""))
    except StateError as exc:
        raise HTTPException(400, str(exc)) from None
    return {"ok": True, "route": {"name": route.name, "mount": route.mount, "upstream": route.upstream}}


@router.delete("/routes/{name}", dependencies=[Depends(guard)])
async def del_route(name: str, request: Request):
    s = st(request)
    try:
        s.runtime.del_route(name)
    except StateError as exc:
        raise HTTPException(400, str(exc)) from None
    return {"ok": True, "config": s.runtime.public_view()}


# ---------------------------------------------------------------- 状态落盘


@router.post("/state", dependencies=[Depends(guard)])
async def state_action(request: Request):
    s = st(request)
    try:
        data = await request.json()
    except Exception:
        raise HTTPException(400, "需要 JSON body") from None
    action = str(data.get("action") or "")
    try:
        if action == "save":
            path = s.runtime.save()
            return {"ok": True, "path": path, "note": "重启/重新部署后会自动读回；Railway 需把该路径放进 Volume"}
        if action == "load":
            ok = s.runtime.load()
            return {"ok": ok, "note": "已读回" if ok else "没有找到可读取的状态文件"}
        if action == "reset":
            s.runtime.reset()
            return {"ok": True, "config": s.runtime.public_view(), "note": "已回到环境变量基线"}
    except StateError as exc:
        raise HTTPException(422, str(exc)) from None
    raise HTTPException(400, "action 需要 save / load / reset")


@router.post("/metrics/clear", dependencies=[Depends(guard)])
async def clear_metrics(request: Request):
    from runtime import Metrics

    s = st(request)
    s.runtime.metrics = Metrics()
    return {"ok": True}


# ---------------------------------------------------------------- 风控探测


@router.post("/probe", dependencies=[Depends(guard)])
async def probe_target(request: Request):
    """按当前反代的真实出口姿态探一次目标站，返回分层风控判定。"""
    s = st(request)
    try:
        data = await request.json()
    except Exception:
        raise HTTPException(400, "需要 JSON body") from None
    url = str(data.get("url") or "").strip()
    if "://" not in url:
        url = "https://" + url
    if not url.startswith(("http://", "https://")):
        raise HTTPException(400, "只支持 http/https")

    ok, reason = await s.target_allowed(url)
    if not ok:
        return {"verdict": "blocked", "error": reason, "signals": []}

    headers = {
        "user-agent": s.runtime.get("user_agent_override")
        or "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
           "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "accept-language": "zh-CN,zh;q=0.9,en;q=0.8",
        "accept-encoding": "gzip, deflate, br",
    }
    t0 = time.time()
    try:
        r = await s.client.get(url, headers=headers, timeout=httpx.Timeout(
            connect=s.settings.connect_timeout, read=min(20, s.settings.read_timeout),
            write=10, pool=10))
    except httpx.RequestError as exc:
        return {"verdict": "blocked", "error": f"回源失败：{exc.__class__.__name__}",
                "signals": [{"name": "网络层不可达", "layer": "IP/网络", "verdict": "blocked",
                             "evidence": exc.__class__.__name__, "note": "DNS 失败、连接被拒或被出口拦截"}],
                "latency_ms": round((time.time() - t0) * 1000, 1)}
    body = r.text[:40000] if r.content else ""
    out = analyze(r.status_code, {k.lower(): v for k, v in r.headers.items()}, body,
                  (time.time() - t0) * 1000, str(r.url))
    out["blocked_by_policy"] = not ok
    out["notes"] = _notes(out, s)
    return out


def _notes(res: Dict[str, Any], app_state) -> List[str]:
    notes: List[str] = []
    v = res.get("verdict")
    if v == "pass":
        notes.append("HTTP 层没有挑战信号，挂到反代后一般可直接浏览。")
    elif v == "partial":
        notes.append("存在 JS 计算 cookie 或人机验证：浏览器端仍会执行脚本，"
                     "但会话与出口 IP 绑定可能导致反复要求验证。")
    else:
        notes.append("判定为不可通过：不要指望改 UA/Referer 解决，"
                     "需要 TLS 指纹伪装（curl-impersonate / curl_cffi）或真实浏览器。")
    notes.append("本探测由服务端发出，TLS 指纹是 Python httpx；"
                 "而反代场景下浏览器只与你同源，上游看到的一直是这个指纹，"
                 "所以「探测被拦」基本等于「反代也会被拦」。")
    if not app_state.settings.access_key:
        notes.append("提醒：未设 ACCESS_KEY，任何知道域名的人都能借这个实例访问外站。")
    return notes
