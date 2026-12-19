"""风控指纹探测：从服务端回源探一次目标站，判断它挂了几层防护、
我们这个「纯 HTTP 转发 + 头部伪装」的反代能不能吃得下。

判据来自各家产品的公开特征（Set-Cookie 名、响应头、页面标记），
不是猜测；每一项都标了「依据」，探测结果里能看到命中的具体字符串。

结论分三级：
  pass      静态可达，没有 JS 挑战，带对 UA/Referer 就能反代
  partial   需要浏览器执行 JS 才能拿到会话 cookie，或存在人工验证码；
            反代下浏览器仍在本地跑 JS，所以有概率能用，但不保证
  blocked   绑 IP / 绑 TLS(JA3-JA4) 指纹 / 必须真实浏览器指纹链，纯反代过不去
"""
from __future__ import annotations

import re
import time
from typing import Any, Dict, List

# (匹配位置, 正则, 风控名称, 层级, 结论, 依据说明)
SIGNATURES: List[tuple] = [
    ("header", r"cf-ray|server:\s*cloudflare", "Cloudflare CDN/WAF", "边缘", "pass",
     "只说明走 CF 接入；无挑战时纯 HTTP 抓取不受影响"),
    ("header", r"cf-mitigated:\s*challenge", "Cloudflare 托管挑战", "JS 挑战", "blocked",
     "服务端直接返回挑战页，cookie 与 IP+TLS 指纹绑定，换出口即失效"),
    ("body", r"__cf_chl|_cf_chl_opt|challenge-platform|cf-chl", "Cloudflare JS Challenge", "JS 挑战", "blocked",
     "需要真实浏览器执行脚本生成 cf_clearance"),
    ("body", r"/turnstile|cf-turnstile|challenges\.cloudflare\.com", "Cloudflare Turnstile", "人机验证", "partial",
     "控件能在你的浏览器里渲染，但 token 校验绑定域名/IP，经代理后站点后端常判失败"),
    ("header", r"set-cookie:\s*cf_clearance", "cf_clearance 会话", "指纹绑定", "blocked",
     "该 cookie 与客户端 IP + TLS 指纹强绑定，浏览器侧与回源侧不同源"),
    ("header", r"set-cookie:\s*__cf_bm", "Cloudflare Bot Manager", "行为评分", "partial",
     " bm cookie 由服务端下发，配合 JS 信号打分"),
    ("header", r"set-cookie:\s*datadome|x-datadome", "DataDome", "设备指纹+IP", "blocked",
     "综合浏览器指纹、行为与 IP 信誉，纯反代基本无解"),
    ("body", r"datadome|captcha-delivery\.com", "DataDome 验证页", "设备指纹", "blocked", ""),
    ("header", r"set-cookie:\s*(px[a-z_]*|_pxhd)|cf-px", "PerimeterX / HUMAN", "设备指纹", "blocked", ""),
    ("body", r"_pxhd|px-captcha|cdn\.perimeterx", "PerimeterX / HUMAN", "设备指纹", "blocked",
     "采集 200+ 浏览器信号，服务端二次校验"),
    ("header", r"set-cookie:\s*(incap_ses_|visid_incap_|nlbi_)", "Imperva / Incapsula", "JS 挑战", "blocked",
     "首访下发会话 cookie 要求浏览器算一次再重跳"),
    ("body", r"incap_ses|__Incapsula|_Incapsula_Resource", "Imperva / Incapsula", "JS 挑战", "blocked", ""),
    ("header", r"set-cookie:\s*reese84", "Radware Bot Manager", "JS 挑战", "blocked", ""),
    ("body", r"\$_ts|l_bw|D0oG", "瑞数信息 RS 系列", "动态 URL+JS 混淆", "blocked",
     "URL 带时效性动态段、cookie 由混淆 JS 计算，且常与 IP 会话绑定"),
    ("header", r"set-cookie:\s*(WZWSR1|FSSC|CWENAKCQ)", "瑞数动态安全", "动态 URL+JS 混淆", "blocked", ""),
    ("body", r"arg1=.*refresh|geoo\.js|jiasule", "加速乐 / 创宇盾", "JS 计算 cookie", "blocked",
     "先返回一段 JS 让浏览器算 cookie 再自动刷新"),
    ("header", r"set-cookie:\s*yunsuo_session_verify", "云锁", "JS 计算 cookie", "blocked", ""),
    ("header", r"x-safedog|set-cookie:\s*Safedog", "安全狗", "WAF 规则", "partial", ""),
    ("body", r"static\.geetest\.com|geetest|gt[\"']?\s*:", "极验 GeeTest", "行为验证码", "partial",
     "滑块在用户浏览器跑，但站点后端校验时 IP 与验证时不一致，成功率看站点实现"),
    ("body", r"cdn\.dun\.163\.com|ne_captcha|yidun", "网易易盾", "行为验证码", "partial", ""),
    ("body", r"shumei|aishumei|captcha.*verify", "数美", "行为验证码", "partial", ""),
    ("header", r"x-waf-|waf-|aliyungf_tc", "阿里云 WAF", "规则+WAF cookie", "partial",
     "aliyungf_tc 由服务端下发，规则命中与否看 UA/路径特征"),
    ("header", r"set-cookie:\s*(acw_tc|cdn_sec_tc)", "阿里云/CDN 会话盾", "JS 挑战", "partial",
     "缺 acw_tc 时首个请求可能被 302 重跳一次，反代可自动跟随"),
    ("body", r"window\.__INITIAL_STATE__|__NEXT_DATA__", "前端渲染框架", "信息", "pass",
     "非风控信号：说明是 SPA/SSR，注意 history 路由与接口地址需要 shim 兜住"),
]

STATUS_HINTS = {
    403: ("被拒", "服务端直接拦了，多半是 IP 信誉或 WAF 规则"),
    429: ("限频", "出口 IP 被打满，换 IP 或降速"),
    503: ("挑战/过载", "很多风控用它承载 JS 挑战页"),
    520: ("CF 未知错误", "上游拒绝了我们的 TLS 握手特征"),
    521: ("CF: 源站不可达", "常见于指纹不匹配被源站掐断"),
    522: ("CF: 连接超时", ""),
    401: ("需认证", "站点要求登录，代理要带上你的 Cookie"),
}

JS_ONLY = re.compile(r"<noscript>|请(开启|启用)JavaScript|enable javascript", re.I)


def analyze(status: int, headers: Dict[str, str], body_head: str, latency_ms: float,
           final_url: str) -> Dict[str, Any]:
    """把响应喂给规则表，产出分层结论。"""
    header_blob = "\n".join(f"{k.lower()}: {v[:120]}" for k, v in headers.items()).lower()
    body_low = (body_head or "")[:40000].lower()
    found: List[Dict[str, Any]] = []
    seen = set()

    for where, pattern, name, layer, verdict, note in SIGNATURES:
        if name in seen:
            continue
        hay = header_blob if where == "header" else body_low
        m = re.search(pattern.lower(), hay)
        if m:
            seen.add(name)
            found.append({"name": name, "layer": layer, "verdict": verdict,
                          "evidence": m.group(0)[:60], "note": note})

    challenge = status in (403, 503) and (JS_ONLY.search(body_head or "") or len(body_head) < 2500)
    if challenge and not any(f["verdict"] == "blocked" for f in found):
        found.append({"name": "疑似 JS 挑战页", "layer": "JS 挑战", "verdict": "blocked",
                      "evidence": f"HTTP {status}", "note": "返回体极短或提示需开启脚本"})

    redirect_chain = "set-cookie" in header_blob and status in (301, 302, 307)
    if redirect_chain:
        found.append({"name": "首访下发会话 cookie 后重跳", "layer": "会话握手", "verdict": "partial",
                      "evidence": str(status), "note": "反代会把 302 交回浏览器，通常能自己走完一轮"})

    # 综合结论：一层不过 = 整体不过（composite trust scoring 是近似合取）
    if any(f["verdict"] == "blocked" for f in found):
        overall = "blocked"
    elif any(f["verdict"] == "partial" for f in found) or status in (401, 403, 429, 520, 521):
        overall = "partial"
    elif 200 <= status < 400:
        overall = "pass"
    else:
        overall = "partial"

    return {
        "probed_at": round(time.time(), 1),
        "final_url": final_url,
        "status": status,
        "latency_ms": round(latency_ms, 1),
        "bytes": len(body_head),
        "server": headers.get("server", ""),
        "content_type": (headers.get("content-type") or "").split(";")[0],
        "cookie_names": sorted({c.split("=")[0].strip()
                                for c in _all(headers, "set-cookie")
                                if "=" in c}),
        "signals": found,
        "verdict": overall,
        "status_hint": STATUS_HINTS.get(status, ("", ""))[0],
        "status_detail": STATUS_HINTS.get(status, ("", ""))[1],
    }


def _all(headers: Dict[str, str], key: str) -> List[str]:
    val = headers.get(key, "")
    if isinstance(val, (list, tuple)):
        return list(val)
    return [val] if val else []
