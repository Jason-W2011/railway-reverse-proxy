"""运行时状态：可被控制台在线修改的配置、指标与日志缓冲。

设计要点
  * 环境变量是「基线」，控制台改动是「覆盖层」，两者合成 runtime 快照；
    想彻底回到环境变量，点「恢复为环境变量」即可。
  * 覆盖层落盘到 STATE_PATH。Railway 容器文件系统是临时的，重启即丢——
    要跨部署保留必须挂 Volume 并把 STATE_PATH 指到卷路径（README 有写）。
  * 路由表改成请求时解析，因此增删挂载点立即生效，不需要重建 Starlette 路由。
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from collections import Counter, deque
from dataclasses import asdict, dataclass
from typing import Any, Deque, Dict, List, Optional
from urllib.parse import urlsplit

from config import Route, Settings, norm_mount, norm_upstream

# 控制台可改的开关 / 数值（键名 -> (类型, 允许范围)）
NUM_FIELDS: Dict[str, tuple] = {
    "read_timeout": (float, (1, 600)),
    "connect_timeout": (float, (1, 120)),
    "max_concurrent": (int, (1, 512)),
    "max_connections": (int, (1, 2048)),
    "html_buffer_limit": (int, (65536, 268435456)),
    "dynamic_default_scheme": (str, ("http", "https")),
    "user_agent_override": (str, None),
}
BOOL_FIELDS = (
    "allow_dynamic", "proxy_all_redirects", "proxy_all_links", "rewrite_html", "rewrite_css", "rewrite_xml", "rewrite_js_text",
    "inject_shim", "rewrite_origin_headers", "strip_cookie_domain", "cookie_force_path",
    "strip_cookie_secure", "websocket_enabled", "block_private_network",
    "forward_authorization",
)

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9\-]{0,30}$")
MOUNT_BLACKLIST = {"/healthz", "/__rp", "/robots.txt", "/proxy", "/favicon.ico"}


class StateError(ValueError):
    """配置校验失败，API 返回 400。"""


@dataclass
class MountStat:
    hits: int = 0
    ok: int = 0
    err: int = 0
    ms_sum: float = 0.0
    bytes_out: int = 0
    last_status: int = 0
    last_ms: float = 0.0
    last_ts: float = 0.0
    last_path: str = ""


class Metrics:
    """轻量指标：总量 + 每挂载 + 最近请求环形缓冲，纯内存。"""

    def __init__(self, recent: int = 240) -> None:
        self.lock = threading.Lock()
        self.started = time.time()
        self.total = 0
        self.status_class: Counter = Counter()
        self.by_mount: Dict[str, MountStat] = {}
        self.errors: Deque[Dict[str, Any]] = deque(maxlen=40)
        self.recent: Deque[Dict[str, Any]] = deque(maxlen=recent)
        self.latencies: Deque[float] = deque(maxlen=1000)
        self.bytes_out = 0
        self.rewrites = Counter()
        self.ws = 0
        self.ws_errors = 0

    def record(self, *, mount: str, method: str, path: str, status: int, ms: float,
               size: int, kind: str, host: str, err: str = "") -> None:
        with self.lock:
            self.total += 1
            self.status_class[str(status // 100) + "xx"] += 1
            self.bytes_out += size
            self.latencies.append(ms)
            if kind:
                self.rewrites[kind] += 1
            st = self.by_mount.setdefault(mount or "(root)", MountStat())
            st.hits += 1
            st.last_status, st.last_ms, st.last_ts, st.last_path = status, ms, time.time(), path
            st.bytes_out += size
            st.ms_sum += ms
            if 200 <= status < 400:
                st.ok += 1
            else:
                st.err += 1
                if len(self.errors) < self.errors.maxlen or status >= 500:
                    self.errors.appendleft({"ts": round(time.time(), 1), "mount": mount, "status": status,
                                            "path": path, "detail": err[:180]})
            self.recent.appendleft({
                "ts": round(time.time(), 1), "m": method, "p": (path or "/")[:110],
                "s": status, "ms": round(ms, 1), "mount": mount or "(root)",
                "host": host, "kind": kind or "stream", "size": size, "err": err[:160],
            })

    def record_ws(self, ok: bool) -> None:
        with self.lock:
            self.ws += 1
            if not ok:
                self.ws_errors += 1

    def snapshot(self) -> Dict[str, Any]:
        with self.lock:
            lat = sorted(self.latencies)
            p = lambda q: lat[min(len(lat) - 1, int(len(lat) * q))] if lat else 0  # noqa: E731
            return {
                "uptime_s": int(time.time() - self.started),
                "total": self.total,
                "rps": round(self.total / max(1.0, time.time() - self.started), 3),
                "status_class": dict(self.status_class),
                "bytes_out": self.bytes_out,
                "latency": {"p50": round(p(0.50), 1), "p95": round(p(0.95), 1),
                            "p99": round(p(0.99), 1), "avg": round(sum(lat) / len(lat), 1) if lat else 0},
                "rewrites": dict(self.rewrites),
                "websocket": {"open": self.ws, "errors": self.ws_errors},
                "mounts": {
                    k: {"hits": v.hits, "ok": v.ok, "err": v.err,
                        "avg_ms": round(v.ms_sum / v.hits, 1) if v.hits else 0,
                        "last_ms": round(v.last_ms, 1), "last_status": v.last_status,
                        "last_path": v.last_path, "last_ts": v.last_ts, "bytes_out": v.bytes_out}
                    for k, v in self.by_mount.items()
                },
                "recent": list(self.recent)[:80],
                "errors": list(self.errors)[:20],
            }


class LogBuffer:
    """把 rp.* 的日志收进环形缓冲，控制台实时看。"""

    def __init__(self, maxlen: int = 300) -> None:
        import logging

        self.rows: Deque[Dict[str, Any]] = deque(maxlen=maxlen)
        self.lock = threading.Lock()

        outer = self

        class _Handler(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                try:
                    if record.levelno < logging.WARNING:
                        return
                    outer.push({"ts": round(record.created, 1), "lvl": record.levelname,
                                 "src": record.name, "msg": record.getMessage()[:400]})
                except Exception:
                    pass

        self.handler = _Handler()

    def attach(self) -> None:
        import logging

        for name in ("rp", "rp.ws", "httpx"):
            logging.getLogger(name).addHandler(self.handler)
        logging.getLogger("rp").setLevel(logging.INFO)

    def push(self, row: Dict[str, Any]) -> None:
        with self.lock:
            self.rows.append(row)

    def tail(self, n: int = 80, since: float = 0.0) -> List[Dict[str, Any]]:
        with self.lock:
            rows = [r for r in self.rows if r["ts"] > since] if since else list(self.rows)
        return rows[-n:]


class RuntimeState:
    """环境变量基线 + 控制台覆盖层。"""

    def __init__(self, base: Settings) -> None:
        self.base = base
        self.lock = threading.RLock()
        self.routes: List[Route] = list(base.routes)
        self.flags: Dict[str, Any] = {k: getattr(base, k) for k in BOOL_FIELDS}
        self.nums: Dict[str, Any] = {k: getattr(base, k) for k in NUM_FIELDS}
        self.metrics = Metrics()
        self.logs = LogBuffer()
        self.overridden: set[str] = set()
        self.saved_at: float = 0.0

    # ---- 读取 ------------------------------------------------------
    def get(self, key: str) -> Any:
        with self.lock:
            if key in self.flags:
                return self.flags[key]
            if key in self.nums:
                return self.nums[key]
        return getattr(self.base, key)

    def active_routes(self) -> List[Route]:
        with self.lock:
            return list(self.routes)

    def resolve(self, path: str) -> Optional[tuple[Route, str]]:
        """按最长前缀匹配挂载点；根挂载作兜底。"""
        with self.lock:
            cands = sorted(self.routes, key=lambda r: -len(r.mount))
        for r in cands:
            if not r.mount:
                continue
            if path == r.mount or path.startswith(r.mount + "/"):
                return r, path[len(r.mount):] or "/"
        for r in cands:
            if r.mount == "":
                return r, path
        return None

    # ---- 写入 ------------------------------------------------------
    def set_flag(self, key: str, value: bool) -> None:
        if key not in BOOL_FIELDS:
            raise StateError(f"不允许修改的配置项: {key}")
        with self.lock:
            self.flags[key] = bool(value)
            self.overridden.add(key)

    def set_num(self, key: str, value: Any) -> None:
        if key not in NUM_FIELDS:
            raise StateError(f"不允许修改的配置项: {key}")
        typ, rng = NUM_FIELDS[key]
        if typ is str:
            if value not in rng:
                raise StateError(f"{key} 只能是 {'/'.join(rng)}")
            v = value
        else:
            try:
                v = typ(value)
            except (TypeError, ValueError):
                raise StateError(f"{key} 需要数字") from None
            lo, hi = rng
            if not (lo <= v <= hi):
                raise StateError(f"{key} 需要在 {lo}~{hi} 之间")
        with self.lock:
            self.nums[key] = v
            self.overridden.add(key)

    def add_route(self, name: str, upstream: str) -> Route:
        name = (name or "").strip().lstrip("/").lower().replace("_", "-")
        if not NAME_RE.match(name):
            raise StateError("挂载名只能用小写字母、数字、连字符，长度 1-31")
        mount = norm_mount("/" + name)
        if mount in MOUNT_BLACKLIST:
            raise StateError(f"{mount} 是内置路径，换一个名字")
        up = norm_upstream(upstream)
        if not up:
            raise StateError("上游地址无效，需要 http/https 开头的完整 URL")
        with self.lock:
            if any(r.mount == mount for r in self.routes):
                raise StateError(f"挂载点 {mount} 已存在")
            route = Route(name=name, mount=mount, upstream=up)
            self.routes.append(route)
            self.overridden.add("routes")
        return route

    def update_route(self, name: str, upstream: str = "") -> Route:
        name = (name or "").strip().lower()
        with self.lock:
            for i, r in enumerate(self.routes):
                if r.name == name:
                    up = norm_upstream(upstream) if upstream else r.upstream
                    if upstream and not up:
                        raise StateError("上游地址无效")
                    self.routes[i] = Route(name=r.name, mount=r.mount, upstream=up)
                    self.overridden.add("routes")
                    return self.routes[i]
        raise StateError(f"找不到挂载点 {name}")

    def del_route(self, name: str) -> None:
        name = (name or "").strip().lower()
        with self.lock:
            before = len(self.routes)
            self.routes = [r for r in self.routes if r.name != name]
            if len(self.routes) == before:
                raise StateError(f"找不到挂载点 {name}")
            self.overridden.add("routes")

    def reset(self) -> None:
        with self.lock:
            self.routes = list(self.base.routes)
            self.flags = {k: getattr(self.base, k) for k in BOOL_FIELDS}
            self.nums = {k: getattr(self.base, k) for k in NUM_FIELDS}
            self.overridden = set()

    def public_view(self) -> Dict[str, Any]:
        with self.lock:
            return {
                "routes": [{"name": r.name, "mount": r.mount or "/", "upstream": r.upstream}
                           for r in self.routes],
                "bools": dict(self.flags),
                "nums": {k: (v if k != "user_agent_override" else v) for k, v in self.nums.items()},
                "overridden": sorted(self.overridden),
                "baseline": {
                    "routes": [f"{r.mount or '/'} -> {r.upstream}" for r in self.base.routes],
                    "allow_dynamic": self.base.allow_dynamic,
                    "access_key_set": bool(self.base.access_key),
                    "console_key_set": bool(self.base.console_key),
                },
                "saved_at": self.saved_at,
                "state_path": self.base.state_path,
            }

    # ---- 持久化 ----------------------------------------------------
    def save(self) -> str:
        payload = {"v": 1, "ts": time.time(), "flags": self.flags, "nums": self.nums,
                   "routes": [asdict(r) for r in self.routes]}
        path = self.base.state_path
        try:
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False, indent=1)
            os.replace(tmp, path)
            self.saved_at = time.time()
            return path
        except OSError as exc:
            raise StateError(f"状态无法写入 {path}: {exc}（Railway 需要挂 Volume）") from exc

    def load(self) -> bool:
        path = self.base.state_path
        if not path or not os.path.exists(path):
            return False
        try:
            with open(path, encoding="utf-8") as fh:
                payload = json.load(fh)
        except (OSError, ValueError):
            return False
        routes = []
        for item in payload.get("routes") or []:
            up = norm_upstream(str(item.get("upstream", "")))
            mount = norm_mount(str(item.get("mount", "")))
            name = str(item.get("name") or mount.strip("/") or "root")
            if up:
                routes.append(Route(name=name, mount=mount, upstream=up))
        with self.lock:
            if routes:
                self.routes = routes
            for k, v in (payload.get("flags") or {}).items():
                if k in self.flags:
                    self.flags[k] = bool(v)
            for k, v in (payload.get("nums") or {}).items():
                if k in self.nums:
                    self.nums[k] = v
            self.overridden = set(payload.get("overridden") or []) | {"routes"}
            self.saved_at = float(payload.get("ts") or 0)
        return True


def safe_host(url: str) -> str:
    return urlsplit(url).netloc or "?"
