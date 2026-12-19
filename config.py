"""环境变量配置解析。

所有配置都通过环境变量注入，方便在 Railway Dashboard / railway.toml 里设置，
不需要改代码、不需要重新构建镜像。
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional
from urllib.parse import urlsplit


@dataclass(frozen=True)
class Route:
    """一条挂载规则：把 proxy 的 mount 前缀反代到 upstream。"""

    name: str
    mount: str      # "" 表示挂在根路径；否则形如 "/demo"
    upstream: str   # 形如 "https://example.com" 或 "https://example.com/blog"

    @property
    def label(self) -> str:
        return self.name or self.upstream


def _get(key: str, default: str = "") -> str:
    v = os.environ.get(key)
    return v if v is not None else default


def _bool(key: str, default: bool = False) -> bool:
    v = _get(key).strip().lower()
    if not v:
        return default
    return v in ("1", "true", "yes", "y", "on")


def _num(key: str, default: float) -> float:
    try:
        return float(_get(key) or default)
    except ValueError:
        return default


def _int(key: str, default: int) -> int:
    try:
        return int(_get(key) or default)
    except ValueError:
        return default


def norm_mount(raw: str) -> str:
    """规范化挂载前缀：'/demo/' -> '/demo'，'' 或 '/' -> ''（根挂载）。"""
    p = (raw or "").strip()
    if p in ("", "/", "@root", "root", "@"):
        return ""
    if not p.startswith("/"):
        p = "/" + p
    while p.endswith("/"):
        p = p[:-1]
    return p


def norm_upstream(raw: str) -> Optional[str]:
    """规范化上游地址，保留其子路径（如 https://host/blog）。非法则返回 None。"""
    u = (raw or "").strip().strip("\"'")
    if not u:
        return None
    if "://" not in u:
        u = "https://" + u
    s = urlsplit(u)
    if s.scheme not in ("http", "https") or not s.netloc:
        return None
    out = f"{s.scheme}://{s.netloc}"
    path = (s.path or "").rstrip("/")
    if path and path != "/":
        out += path
    return out


_PAIR_SPLIT = re.compile(r"[;\n,]+")
_KV_SPLIT = re.compile(r"\s*=\s*")


def _pairs_from_string(raw: str) -> List[Route]:
    """解析 'demo=https://a.com; api=https://b.com' 这类字符串。"""
    routes: List[Route] = []
    for chunk in _PAIR_SPLIT.split(raw or ""):
        chunk = chunk.strip()
        if not chunk or "=" not in chunk:
            continue
        name, upstream = [p.strip() for p in _KV_SPLIT.split(chunk, 1)][:2]
        up = norm_upstream(upstream)
        if not up:
            continue
        routes.append(Route(name=name, mount=norm_mount(name), upstream=up))
    return routes


def parse_routes() -> List[Route]:
    """按优先级汇总所有路由来源。

    1. ROUTES_JSON：'[{"mount":"/demo","upstream":"https://a.com"}]'
    2. ROUTES     ：'demo=https://a.com; api=https://b.com'
    3. ROUTE_<NAME>=https://...（逐个变量，最适合 Railway）
    4. DEFAULT_TARGET / TARGET / UPSTREAM_URL：挂载到根路径
    """
    routes: List[Route] = []
    seen: set[tuple[str, str]] = set()

    def add(route: Route) -> None:
        key = (route.mount, route.upstream)
        if key in seen:
            return
        seen.add(key)
        routes.append(route)

    raw_json = _get("ROUTES_JSON").strip()
    if raw_json:
        try:
            data = json.loads(raw_json)
            if isinstance(data, dict):
                data = [{"name": k, "mount": k, "upstream": v} for k, v in data.items()]
            for item in data or []:
                if not isinstance(item, dict):
                    continue
                up = norm_upstream(str(item.get("upstream") or item.get("target") or ""))
                if not up:
                    continue
                mount = str(item.get("mount") or item.get("prefix") or item.get("name") or "")
                add(
                    Route(
                        name=str(item.get("name") or norm_mount(mount).lstrip("/") or "root"),
                        mount=norm_mount(mount),
                        upstream=up,
                    )
                )
        except (ValueError, TypeError) as exc:  # 配置写错时不崩，只跳过
            print(f"[config] ROUTES_JSON 解析失败: {exc}")

    for route in _pairs_from_string(_get("ROUTES")):
        add(route)

    for key, value in os.environ.items():
        if key.upper().startswith("ROUTE_") and len(key) > 6:
            name = key[6:].lower().replace("_", "-")
            up = norm_upstream(value)
            if up:
                add(Route(name=name, mount=norm_mount("/" + name), upstream=up))

    for key in ("DEFAULT_TARGET", "TARGET", "UPSTREAM_URL", "UPSTREAM"):
        up = norm_upstream(_get(key))
        if up:
            add(Route(name="root", mount="", upstream=up))
            break

    # 根挂载放最后，避免抢走 /healthz、/__rp 等内置路径之外的匹配
    routes.sort(key=lambda r: (1 if r.mount == "" else 0, -len(r.mount)))
    return routes


def _extra_headers() -> Dict[str, str]:
    """EXTRA_UPSTREAM_HEADERS='Cookie: a=1; User-Agent: xxx' 追加固定请求头。"""
    out: Dict[str, str] = {}
    for line in re.split(r"\n|;;", _get("EXTRA_UPSTREAM_HEADERS")):
        if ":" in line:
            k, v = line.split(":", 1)
            if k.strip():
                out[k.strip()] = v.strip()
    raw = _get("EXTRA_HEADERS_JSON").strip()
    if raw:
        try:
            for k, v in (json.loads(raw) or {}).items():
                out[str(k)] = str(v)
        except ValueError:
            pass
    return out


def _load_dotenv(path: str = ".env") -> None:
    """本地调试自动读取 .env（不覆盖已有环境变量；Railway 上无 .env 则跳过）。"""
    if os.environ.get("SKIP_DOTENV") or not os.path.exists(path):
        return
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                key, value = key.strip(), value.strip().strip("\"'")
                if key and key not in os.environ:
                    os.environ[key] = value
    except OSError:
        pass


_load_dotenv()


@dataclass
class Settings:
    routes: List[Route] = field(default_factory=list)
    allow_dynamic: bool = True
    proxy_all_redirects: bool = True
    proxy_all_links: bool = True
    dynamic_mount: str = "/proxy"
    dynamic_default_scheme: str = "https"
    access_key: str = ""
    console_key: str = ""
    session_ttl: int = 8 * 3600
    state_path: str = "rp_state.json"
    show_gate_page: bool = True
    login_max_attempts: int = 8
    login_window: int = 60
    connect_timeout: float = 10.0
    read_timeout: float = 45.0
    max_connections: int = 200
    max_concurrent: int = 64
    html_buffer_limit: int = 8 * 1024 * 1024
    rewrite_html: bool = True
    rewrite_css: bool = True
    rewrite_xml: bool = True
    rewrite_js_text: bool = False
    inject_shim: bool = True
    rewrite_origin_headers: bool = True
    user_agent_override: str = ""
    strip_cookie_domain: bool = True
    cookie_force_path: bool = True
    strip_cookie_secure: bool = False
    websocket_enabled: bool = True
    block_private_network: bool = True
    forward_authorization: bool = True
    keep_query: bool = True
    ssl_verify: bool = True
    http2: bool = False
    extra_headers: Dict[str, str] = field(default_factory=dict)
    log_level: str = "INFO"
    port: int = 8080
    instance_id: str = "railway"


def load_settings() -> Settings:
    s = Settings()
    s.routes = parse_routes()
    s.allow_dynamic = _bool("ALLOW_DYNAMIC", True)
    s.proxy_all_redirects = _bool("PROXY_ALL_REDIRECTS", True)
    s.proxy_all_links = _bool("PROXY_ALL_LINKS", True)
    s.dynamic_mount = norm_mount(_get("DYNAMIC_MOUNT", "/proxy")) or "/proxy"
    s.dynamic_default_scheme = (_get("DYNAMIC_DEFAULT_SCHEME") or "https").rstrip("://") or "https"
    s.access_key = _get("ACCESS_KEY").strip()
    s.console_key = _get("CONSOLE_KEY").strip()
    s.session_ttl = int(_num("SESSION_TTL", 8 * 3600))
    s.state_path = _get("STATE_PATH", "rp_state.json").strip() or "rp_state.json"
    s.show_gate_page = _bool("SHOW_GATE_PAGE", True)
    s.login_max_attempts = _int("LOGIN_MAX_ATTEMPTS", 8)
    s.login_window = _int("LOGIN_WINDOW", 60)
    s.connect_timeout = _num("CONNECT_TIMEOUT", 10)
    s.read_timeout = _num("READ_TIMEOUT", 45)
    s.max_connections = _int("MAX_CONNECTIONS", 200)
    s.max_concurrent = _int("MAX_CONCURRENT", 64)
    s.html_buffer_limit = _int("MAX_BUFFER_BYTES", s.html_buffer_limit)
    s.rewrite_html = _bool("REWRITE_HTML", True)
    s.rewrite_css = _bool("REWRITE_CSS", True)
    s.rewrite_xml = _bool("REWRITE_XML", True)
    s.rewrite_js_text = _bool("REWRITE_JS", False)
    s.inject_shim = _bool("INJECT_SHIM", True)
    s.rewrite_origin_headers = _bool("REWRITE_ORIGIN", True)
    s.user_agent_override = _get("USER_AGENT_OVERRIDE").strip()
    s.strip_cookie_domain = _bool("STRIP_COOKIE_DOMAIN", True)
    s.cookie_force_path = _bool("COOKIE_FORCE_PATH", True)
    s.strip_cookie_secure = _bool("STRIP_COOKIE_SECURE", False)
    s.websocket_enabled = _bool("WEBSOCKET_ENABLED", True)
    s.block_private_network = _bool("BLOCK_PRIVATE_NETWORK", True)
    s.forward_authorization = _bool("FORWARD_AUTHORIZATION", True)
    s.ssl_verify = _bool("SSL_VERIFY", True)
    s.http2 = _bool("HTTP2", False)
    s.extra_headers = _extra_headers()
    s.log_level = _get("LOG_LEVEL", "INFO").upper()
    s.port = int(_get("PORT") or 8080)
    s.instance_id = _get("RAILWAY_PUBLIC_DOMAIN") or _get("RAILWAY_SERVICE_NAME") or "railway"
    return s
