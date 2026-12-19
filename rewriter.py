"""把上游页面里的 URL 改写成走代理的 URL。

核心思路：我们同时知道
  * 上游真实地址   target_url  = https://example.com/docs/a.html
  * 代理侧对应地址 proxy_url   = /demo/docs/a.html（/demo 是挂载前缀）

于是对页面里出现的任意 URL 取值 v：
  1. 用 target_url 作为 base 解析成绝对地址（相对路径、./、../ 都能正确处理）
  2. 只有当解析结果与上游同源时，才改写成 proxy_url 形式；外链保持原样

这样即使不注入 <base> 标签，静态资源、表单、CSS、srcset 也能正常工作。
"""
from __future__ import annotations

import re
from typing import Optional
from urllib.parse import quote, urljoin, urlsplit

SKIP_PREFIXES = (
    "#", "data:", "javascript:", "mailto:", "tel:", "blob:", "about:", "file:",
    "ftp:", "ftps:", "sms:", "intent:", "whatsapp:", "weixin:", "android-app:",
    "chrome-extension:", "moz-extension:", "filesystem:", "view-source:",
)

_ATTR_NAMES = (
    "href|src|action|formaction|poster|background|cite|manifest|ping|pingback|"
    "xlink:href|data-src|data-href|data-original|data-bg|data-url|loading"
)

ATTR_RE = re.compile(
    r"(?P<pre>\s(?P<name>" + _ATTR_NAMES + r")\s*=\s*)(?P<q>[\"'])(?P<val>.*?)(?P=q)",
    re.I | re.S,
)

SRCSET_RE = re.compile(
    r"(?P<pre>\s(?P<name>srcset|imagesrcset)\s*=\s*)(?P<q>[\"'])(?P<val>.*?)(?P=q)",
    re.I | re.S,
)

URL_FN_RE = re.compile(
    r"url\(\s*(?P<q>[\"']?)(?P<val>[^\"')]+)(?P=q)\s*\)",
    re.I,
)

STYLE_BLOCK_RE = re.compile(r"(?P<open><style[^>]*>)(?P<body>.*?)(?P<close></style>)", re.I | re.S)

STYLE_ATTR_RE = re.compile(r"(?P<pre>\sstyle\s*=\s*)(?P<q>[\"'])(?P<val>.*?)(?P=q)", re.I | re.S)

META_REFRESH_RE = re.compile(
    r"(?P<pre><meta[^>]*?\bcontent\s*=\s*)(?P<q>[\"'])(?P<head>[^;\"']*;\s*url\s*=\s*)(?P<val>[^\"'>]+)(?P=q)",
    re.I,
)

HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
SCRIPT_BLOCK_RE = re.compile(r"(?P<open><script\b[^>]*>)(?P<body>.*?)(?P<close></script>)", re.I | re.S)
TAG_HEAD_RE = re.compile(r"<head\b[^>]*>", re.I)
TAG_HTML_RE = re.compile(r"<html\b[^>]*>", re.I)


class URLMapper:
    """单个请求上下文里的 URL 映射器（无状态共享，避免并发串台）。"""

    def __init__(
        self,
        mount: str,
        target_url: str,
        upstream_base: str = "",
        proxy_origin: str = "",
        proxy_scheme: str = "https",
        redirect_mount: str = "",
    ) -> None:
        s = urlsplit(target_url)
        self.mount = (mount or "").rstrip("/")
        self.up_scheme = s.scheme
        self.up_netloc = s.netloc.lower()
        self.target_url = target_url
        self.up_base = (upstream_base or "").rstrip("/")
        self.proxy_origin = proxy_origin.rstrip("/")
        self.proxy_scheme = proxy_scheme
        # 跨域跳转的去处：非空时把「跳到别的域名」也改写成 {redirect_mount}/<绝对URL>
        # （即动态反代入口），让浏览器继续留在代理里。空串 = 只改写同源跳转。
        self.redirect_mount = (redirect_mount or "").rstrip("/")

    # ---- 基础判定 -------------------------------------------------
    def same_origin(self, url: str) -> bool:
        s = urlsplit(url)
        return s.netloc.lower() == self.up_netloc and s.scheme in ("http", "https")

    def to_proxy(self, absolute_url: str, as_ws: bool = False) -> Optional[str]:
        s = urlsplit(absolute_url)
        if s.netloc.lower() != self.up_netloc:
            return None
        path = s.path or "/"
        if self.up_base:
            if path == self.up_base:
                path = "/"
            elif path.startswith(self.up_base + "/"):
                path = path[len(self.up_base):]
        out = self.mount + path
        if s.query:
            out += "?" + s.query
        if s.fragment:
            out += "#" + s.fragment
        if as_ws:
            scheme = "wss" if self.proxy_scheme.startswith("https") else "ws"
            out = f"{scheme}://{self.proxy_origin.split('://')[-1]}{out}"
        return out

    def map_value(self, value: str) -> Optional[str]:
        """返回改写后的取值；无需改写时返回 None（保留原值）。"""
        v = (value or "").strip()
        if not v:
            return None
        low = v.lower()
        if low.startswith(SKIP_PREFIXES):
            return None

        ws_mode = False
        probe = v
        if low.startswith(("ws://", "wss://")):
            ws_mode = True
            probe = ("https://" if low.startswith("wss://") else "http://") + v.split("://", 1)[1]
        elif v.startswith("//"):
            probe = (self.up_scheme or "https") + ":" + v
        elif "://" not in v:
            if v.startswith(("/", ".")):
                probe = v
            else:
                probe = v  # urljoin 会按 target_url 解析

        # 去掉 fragment 再解析，避免把 # 带进上游请求路径
        frag = ""
        if "#" in probe:
            probe, frag = probe.split("#", 1)
            frag = "#" + frag
        try:
            absolute = urljoin(self.target_url, probe)
        except ValueError:
            return None
        absolute += frag

        mapped = self.to_proxy(absolute, as_ws=ws_mode)
        if mapped is None:
            return None
        return mapped

    # ---- 跳转目标（Location / Refresh / meta refresh） ---------------
    def map_redirect(self, value: str) -> Optional[str]:
        """同源跳转照旧改写；enable 了跨域时，跳到别的域名也收进代理。

        只有跳转语义才用它：普通外链（CDN 图片、外站链接）依然保持原样。
        """
        mapped = self.map_value(value)
        if mapped is not None:
            return mapped
        if not self.redirect_mount:
            return None
        v = (value or "").strip().strip("\"'")
        if not v:
            return None
        try:
            absolute = urljoin(self.target_url, v)
        except ValueError:
            return None
        s = urlsplit(absolute)
        if s.scheme not in ("http", "https") or not s.netloc:
            return None
        if s.netloc.lower() == self.up_netloc:
            return None
        path = quote(s.path or "/", safe="/%:@!$&'()*+,;=~-._")
        out = f"{self.redirect_mount}/{s.scheme}://{s.netloc}{path}"
        if s.query:
            out += "?" + s.query
        if s.fragment:
            out += "#" + s.fragment
        return out


# ------------------------------------------------------------------
# 各类型内容的改写
# ------------------------------------------------------------------

def rewrite_html(text: str, mapper: URLMapper, inject_shim: str = "") -> str:
    # 注释里的 URL 不动，降低误伤
    comments: list[str] = []

    def _stash(m: re.Match) -> str:
        comments.append(m.group(0))
        return f"\x00COMMENT{len(comments) - 1}\x00"

    work = HTML_COMMENT_RE.sub(_stash, text)

    def attr_sub(m: re.Match) -> str:
        new = mapper.map_value(m.group("val"))
        if new is None:
            return m.group(0)
        return f"{m.group('pre')}{m.group('q')}{new}{m.group('q')}"

    work = ATTR_RE.sub(attr_sub, work)

    def srcset_sub(m: re.Match) -> str:
        items = []
        for part in m.group("val").split(","):
            stripped = part.strip()
            if not stripped:
                items.append(part)
                continue
            bits = stripped.split(None, 1)
            new = mapper.map_value(bits[0]) or bits[0]
            items.append((" ".join([new] + bits[1:])) if len(bits) > 1 else new)
        return f"{m.group('pre')}{m.group('q')}{', '.join(items)}{m.group('q')}"

    work = SRCSET_RE.sub(srcset_sub, work)

    def style_attr_sub(m: re.Match) -> str:
        new = _rewrite_css(m.group("val"), mapper)
        return m.group(0) if new is None else f"{m.group('pre')}{m.group('q')}{new}{m.group('q')}"

    work = STYLE_ATTR_RE.sub(style_attr_sub, work)

    def style_block_sub(m: re.Match) -> str:
        new = _rewrite_css(m.group("body"), mapper)
        return m.group(0) if new is None else m.group("open") + new + m.group("close")

    work = STYLE_BLOCK_RE.sub(style_block_sub, work)

    def meta_refresh_sub(m: re.Match) -> str:
        new = mapper.map_redirect(m.group("val"))
        if new is None:
            return m.group(0)
        return f"{m.group('pre')}{m.group('q')}{m.group('head')}{new}{m.group('q')}"

    work = META_REFRESH_RE.sub(meta_refresh_sub, work)

    if inject_shim:
        work = _inject(work, inject_shim)

    for idx, raw in enumerate(comments):
        work = work.replace(f"\x00COMMENT{idx}\x00", raw)
    return work


def _inject(html: str, snippet: str) -> str:
    m = TAG_HEAD_RE.search(html)
    if m:
        return html[: m.end()] + snippet + html[m.end():]
    m = TAG_HTML_RE.search(html)
    if m:
        return html[: m.end()] + snippet + html[m.end():]
    return snippet + html


def _rewrite_css(css: str, mapper: URLMapper) -> Optional[str]:
    changed = False

    def sub(m: re.Match) -> str:
        nonlocal changed
        new = mapper.map_value(m.group("val"))
        if new is None:
            return m.group(0)
        changed = True
        return f"url({m.group('q')}{new}{m.group('q')})"

    out = URL_FN_RE.sub(sub, css)
    return out if changed else None


def rewrite_css(text: str, mapper: URLMapper) -> str:
    """@import / font url() 等，以 CSS 文件自身的 URL 作为 base。"""
    return _rewrite_css(text, mapper) or text


def rewrite_xml(text: str, mapper: URLMapper) -> str:
    def sub(m: re.Match) -> str:
        new = mapper.map_value(m.group("val"))
        return m.group(0) if new is None else f"{m.group('pre')}{m.group('q')}{new}{m.group('q')}"

    return re.sub(
        r"(?P<pre><(?:link|loc|url|href)\b[^>]*>|\s(?P<a>href)\s*=\s*)(?P<q>[\"'])(?P<val>[^\"'<>&]+)(?P=q)",
        sub,
        text,
        flags=re.I,
    )


def rewrite_js_text(text: str, mapper: URLMapper) -> str:
    """把 JS 源码里同源的绝对 URL 换成代理路径（保守：只处理带引号的完整 URL）。"""
    origin_variants = [
        f"{mapper.up_scheme}://{mapper.up_netloc}",
        f"//{mapper.up_netloc}",
    ]
    if mapper.up_base:
        origin_variants = [mapper.up_base.replace("//", "//", 1)] + origin_variants

    def sub(m: re.Match) -> str:
        q, url = m.group("q"), m.group("val")
        for variant in origin_variants:
            if url.startswith(variant):
                new = mapper.map_value(url)
                return f"{q}{new}{q}" if new else m.group(0)
        return m.group(0)

    return re.sub(r"(?P<q>[\"'`])(?P<val>https?://[^\"'`\s\\)]+)(?P=q)", sub, text)


# ------------------------------------------------------------------
# 前端 shim：拦截 fetch / XHR，让 SPA 动态拼出来的同源请求也走代理
# ------------------------------------------------------------------

SHIM_TEMPLATE = """<script data-rp-shim>
(function () {
  var BASE = %(mount)s;            /* 代理挂载前缀，'' 表示挂在根路径 */
  if (window.__RP_SHIM__) return;
  window.__RP_SHIM__ = true;
  window.__RP_BASE__ = BASE;
  function fix(u) {
    try {
      if (!u || typeof u !== 'string') return u;
      if (/^(data|blob|javascript|mailto|tel|about|ws|wss):|^#/i.test(u)) return u;
      var abs = new URL(u, location.href);
      if (abs.origin !== location.origin) return u;          /* 外链不动 */
      if (BASE && (abs.pathname === BASE || abs.pathname.indexOf(BASE + '/') === 0)) return u;
      return BASE + abs.pathname + abs.search + abs.hash;
    } catch (e) { return u; }
  }
  var _fetch = window.fetch;
  if (_fetch) {
    window.fetch = function (input, init) {
      try {
        if (typeof input === 'string' || input instanceof String) input = fix(String(input));
        else if (window.Request && input instanceof Request) input = new Request(fix(input.url), input);
      } catch (e) {}
      return _fetch.call(this, input, init);
    };
  }
  var _open = XMLHttpRequest.prototype.open;
  XMLHttpRequest.prototype.open = function (method, url) {
    var args = [].slice.call(arguments);
    args[1] = fix(url);
    return _open.apply(this, args);
  };
  var _sendBeacon = navigator.sendBeacon;
  if (_sendBeacon) {
    navigator.sendBeacon = function (url, data) { return _sendBeacon.call(this, fix(url), data); };
  }
  document.addEventListener('click', function (ev) {
    var a = ev.target && ev.target.closest ? ev.target.closest('a[href]') : null;
    if (!a) return;
    var raw = a.getAttribute('href');
    if (!raw || raw.charAt(0) === '#' || /^([a-z][a-z0-9+.-]*:|\\/\\/)/i.test(raw)) return;
    try { var abs = new URL(raw, location.href); a.setAttribute('href', fix(abs.href)); } catch (e) {}
  }, true);
})();
</script>"""


def build_shim(mount: str) -> str:
    import json as _json

    return SHIM_TEMPLATE % {"mount": _json.dumps(mount or "")}
