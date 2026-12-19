# Railway 网站反向代理服务（Python / FastAPI + httpx）

> v1.4：解锁后落到 `/` 门户会**自动前往代理版 Bing**（点输入框或「留在此页」即可取消，留在门户改输别的域名）；其余搜索引擎实测都不可用，门户只保留 **Bing** 一个入口。
> v1.3：**全量代理**——页面里的跨域链接、图片、脚本、iframe、CSS `url()`、fetch/XHR 一律改写成 `/proxy/<绝对URL>`，点搜索结果也会留在代理里；访客门户新增 **18 个搜索引擎首页**入口，点一下直接进，不用再手输域名。
> v1.2：**跨域跳转也走代理**——上游 302 / `Refresh` / meta refresh 跳到别的域名时改写成 `/proxy/<绝对URL>`，浏览器不离开代理；并新增**访客门户**：打开首页输入域名即可直接代理该站（不用改配置）。
> v1.1：两道密码（访客 `ACCESS_KEY` + 控制台 `CONSOLE_KEY`）、在线控制台 `/__rp`（改参数、增删挂载点、看指标日志、探风控）与运行时热更新。

一个开箱即用的**通用网站反向代理**：把整个站点（HTML / CSS / 图片 / 接口 / WebSocket）挂到你自己的
域名下的某个路径前缀，浏览器只看到你的域名。零数据库、零构建步骤，纯环境变量配置，直接部署到 Railway。

```
浏览器 ──HTTPS──> Railway(uvicorn+FastAPI) ──HTTPS──> 上游站点
                     │
                     ├─ 改写 HTML/CSS/srcset/form/meta-refresh 里的 URL
                     ├─ 注入 fetch / XHR 拦截脚本（SPA 动态请求也能走代理）
                     ├─ 改写 Set-Cookie 的 Domain/Path、302 Location
                     └─ 二进制/视频/SSE 直接流式透传，不进内存
```

---

## 1. 一分钟部署到 Railway

### 方式 A：GitHub 仓库（推荐）

先在 GitHub 建一个**空**仓库 `railway-reverse-proxy`（Public，不要勾 README / .gitignore / LICENSE），然后：

```bash
cd railway-reverse-proxy
git remote add origin https://github.com/你的用户名/railway-reverse-proxy.git
git push -u origin main
```

Railway Dashboard → **New Project → Deploy from GitHub repo** → 选这个仓库。
首次部署前先挂一个测试站点（Variables 里加）：

| Variable | 值 |
| --- | --- |
| `ROUTE_DEMO` | `https://example.com` |
| `ACCESS_KEY` | 访客用代理的密码，例如 `openssl rand -hex 16` |
| `CONSOLE_KEY` | 进控制台 `/__rp` 的另一个密码，不设则控制台只读 |

然后 **Settings → Networking → Generate Domain**，访问 `https://xxx.up.railway.app/demo/` 即可。
首次访问不带 `?ak=` 会出**解锁页**，输完密码自动 302 回原地址并记住 30 天（脚本调用改用请求头 `X-Access-Key`）。

### 方式 B：Railway CLI

```bash
npm i -g @railway/cli
railway login
railway init                     # 起个名字，Empty 项目
railway variables --set "ROUTE_DEMO=https://example.com" --set "ACCESS_KEY=换成你的随机串"
railway up                       # 上传当前目录并部署
railway open
```

### 方式 C：只做演示、不要密钥

Variables 里只写 `ROUTE_DEMO=https://example.com`，`ACCESS_KEY` 留空即可（**任何人都能用你的实例去访问任意网站，
公网域名务必至少设一个挂载点+密钥或关掉动态模式**）。

> 部署成功标志：`/healthz` 返回 `{"ok":true,...}`，根路径出现深色的「反向代理控制台」页面。

---

## 2. 两种用法

### ① 固定挂载（适合长期用）

一个 `ROUTE_<名字>` 环境变量 = 一条路由，挂载路径由名字决定：

```bash
ROUTE_DEMO=https://example.com
ROUTE_DOCS=https://developer.mozilla.org
ROUTE_NEWS=https://news.ycombinator.com
```

得到：

```
https://你的域名/demo/...   ->  https://example.com/...
https://你的域名/docs/...   ->  https://developer.mozilla.org/...
```

想把子路径当根（例如只反代某站的 `/blog`）：

```bash
ROUTE_BLOG=https://example.com/blog     # /blog/a.html  <->  /blog 下的 a.html
```

想整站占满根域名（`https://你的域名/` 就是目标站）：

```bash
DEFAULT_TARGET=https://example.com      # 控制台自动挪到 /__rp
```

### ② 动态反代（临时试一个网站）

```
https://你的域名/proxy/https://example.com/some/page
https://你的域名/proxy/?u=https%3A%2F%2Fexample.com%2F
```

改写后的页面里所有链接都会带上 `/proxy/https://example.com` 前缀，因此可以像正常浏览一样点下去。
不想开放就设 `ALLOW_DYNAMIC=false`。

### ②-b 访客门户：在页面上输入域名直接代理

没配根挂载（`DEFAULT_TARGET`）时，**访问 `https://你的域名/` 就是访客门户**：一个大输入框，
填 `example.com` 或 `https://example.com/path` 回车，浏览器就跳到 `/proxy/<绝对URL>` 打开它，
效果与手写 `/proxy/...` 完全一样。页面下方还会列出已配置的固定站点快捷入口。
配了根挂载时 `/` 被目标站占走，门户固定地址是 **`/__rp/home`**（同样受 `ACCESS_KEY` 保护）。

- 设了 `ACCESS_KEY`：先见解锁页，解锁后才是门户（Cookie `rp_ak` 30 天）。
- `ALLOW_DYNAMIC=false`：输入框置灰并说明原因，固定站点入口照旧可用。
- 输入框下面只有一个 **Bing** 入口（实测 Google 吃机房 IP 验证码、其余引擎多被风控或需 JS，都不可用，已全部移除），链到 `/proxy/https://www.bing.com/`。
- **解锁后自动前往 Bing**：访问 `/` 落到门户时，页面 0.9 秒后自动跳到代理版 Bing（顶上有蓝色提示条）；点输入框、点「留在此页，输入其它域名」或任何按钮就取消跳转。同一个标签页只自动跳一次，从 Bing 按返回不会被反复弹走；`/__rp/home` 门户不自动跳。

### ②-c 跨域跳转也留在代理里（`PROXY_ALL_REDIRECTS`，默认开）

上游让你「去别处」时，默认把浏览器留在代理里、由代理下一跳去取：

| 上游的跳转 | 改写后的去向 |
| --- | --- |
| `302 Location: /login`（同源） | `/demo/login`（照旧） |
| `302 Location: https://other.com/auth?x=1`（跨域） | `/proxy/https://other.com/auth?x=1` |
| `Refresh: 0; url=https://other.com/` / `<meta http-equiv="refresh">` | 同上，URL 部分改写 |
| 页面里的普通外链 `<a href="https://other.com">` | 不归这一节管——由 `PROXY_ALL_LINKS`（默认开）改写成 `/proxy/https://other.com`，见 ②-d |

下一跳取 `other.com` 时仍会过一遍 `BLOCK_PRIVATE_NETWORK` 的 SSRF 检查（私网/环回/元数据地址会被 403），
所以不会变成打内网的口子。前提是 `ALLOW_DYNAMIC=true`（跨域跳转的去处就是动态入口）：
动态关闭或 `PROXY_ALL_REDIRECTS=false` 时，跨域跳转原样返回，浏览器直接离开代理。
控制台 →「代理参数 → 安全」里也能热切这个开关。

> 管不到的情况：脚本里自己写的 `location.href = 'https://other.com'`、`location.replace`、
> `history.pushState` 之类的**客户端跳转**——纯反向代理改不了 JS 运行时赋值，页面会在浏览器里直接跳走
> （这是浏览器行为，不是被拦了）。这类站需要改页面本身或换浏览器方案。

### ②-d 全量代理：页面里所有跨域链接与资源都走代理（`PROXY_ALL_LINKS`，默认开）

`PROXY_ALL_REDIRECTS` 只管「跳转」，`PROXY_ALL_LINKS` 则把**页面正文里**的跨域地址也收进来：

| 页面里的写法 | 改写后 |
| --- | --- |
| `<a href="https://other.com/a?x=1#top">`（含 `//other.com/...` 协议相对） | `/proxy/https://other.com/a?x=1#top` |
| `<img src>` / `<script src>` / `<iframe src>` / `<video poster>` / `srcset` / `data-src` 等 | 同上 |
| `<form action="https://other.com/login">` | 同上（POST 也会经代理转发） |
| `<style>` / style 属性 / 外部 CSS 里的 `url(https://cdn.../x.png)`、`@import` | 同上 |
| 页面 JS 运行时发出的跨域 `fetch()` / `XHR` / `sendBeacon`（由注入的 shim 改写） | 同上 |
| `href="mailto:"`、`javascript:`、`data:`、`#锚点`、`ws://`/`wss://` | 不动 |
| 跨域 `<script type="module">`、`integrity="sha384-..."` 校验的资源 | 资源会经代理返回，但 SRI 哈希对不上（我们可能改写了 CSS/JS），会被浏览器拦下；这类站点把 `PROXY_ALL_LINKS=false` 更好 |

效果：在代理后的 Bing 里搜一个词，结果链接、图片、样式全部落在 `/proxy/...` 下，点进结果页还是你的域名。
前提同样是 `ALLOW_DYNAMIC=true`：动态入口关闭或 `PROXY_ALL_LINKS=false` 时，跨域地址保持原样直连。
控制台 →「代理参数 → 安全」可热切。

> 注意：全量代理意味着**浏览别人网站时，它的图片/脚本/CDN 流量都记在你 Railway 的流量账单上**；
> 而且所有资源都先经 Railway 再回源，页面会比直连慢一点。只在需要时开，或对固定站点关掉它。

### ③ 设了 `ACCESS_KEY` 之后

浏览器第一次访问任何代理路径，会看到解锁页而不是内容：输完密码提交，服务端校验通过就 302 回原地址
（并清掉 URL 里的明文 `ak`）、写一枚 30 天的 `rp_ak` Cookie，之后正常浏览。脚本调用则用
`?ak=` 或请求头 `X-Access-Key`；`Accept: application/json` 的请求拿到的仍是 JSON 401。
`/healthz` 与 `/__rp` 不受 `ACCESS_KEY` 影响。

---

## 3. 全部环境变量

### 路由

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `ROUTE_<名字>` | – | 挂到 `/<小写名字>`，值为上游完整地址（可带子路径） |
| `ROUTES` | – | `demo=https://a.com; api=https://b.com` 一行写多条 |
| `ROUTES_JSON` | – | `[{"mount":"/a","upstream":"https://a.com"}]` |
| `DEFAULT_TARGET` | – | 挂到根路径，别名 `TARGET` / `UPSTREAM_URL` |
| `ALLOW_DYNAMIC` | `true` | 是否开放 `/proxy/<url>`（访客门户的「输入域名」也依赖它） |
| `PROXY_ALL_REDIRECTS` | `true` | 上游跨域 302 / Refresh / meta refresh 改写为 `/proxy/<绝对URL>`（需 `ALLOW_DYNAMIC=true`） |
| `PROXY_ALL_LINKS` | `true` | 页面里的跨域链接/图片/脚本/iframe/CSS/fetch 也改写成 `/proxy/<绝对URL>`（需 `ALLOW_DYNAMIC=true`） |
| `DYNAMIC_MOUNT` | `/proxy` | 动态前缀 |
| `DYNAMIC_DEFAULT_SCHEME` | `https` | 裸主机名（不带协议）时补的协议 |

### 改写行为

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `REWRITE_HTML` / `REWRITE_CSS` / `REWRITE_XML` | `true` | 按 Content-Type 决定是否改写 |
| `REWRITE_JS` | `false` | 额外改写 `.js` 源码里的同源绝对 URL（可能破坏校验和，谨慎） |
| `INJECT_SHIM` | `true` | 注入 `fetch` / `XMLHttpRequest` / `sendBeacon` 拦截脚本 |
| `REWRITE_ORIGIN` | `true` | 把转发给上游的 `Origin` / `Referer` 换上游口径，过一些站的来源校验 |
| `STRIP_COOKIE_DOMAIN` | `true` | 去掉 `Set-Cookie` 的 `Domain`，让 Cookie 落在你的域名 |
| `COOKIE_FORCE_PATH` | `true` | `Path=/` → `Path=/demo/`，多个挂载点的 Cookie 互不干扰 |
| `STRIP_COOKIE_SECURE` | `false` | 只有当你没有 HTTPS 时才设 `true` |

### 网络与安全

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `ACCESS_KEY` | 空 | **访客密码**：非空则所有代理路径要求 `?ak=`、`X-Access-Key` 头或 Cookie |
| `CONSOLE_KEY` | 空 | **控制台密码**：与访客密码分开的一个独立值；不设则控制台只读 |
| `SESSION_TTL` | `28800` | 控制台令牌有效期（秒） |
| `LOGIN_MAX_ATTEMPTS` / `LOGIN_WINDOW` | `8` / `60` | 控制台密码按 IP 限速：窗口内最多尝试次数 |
| `SHOW_GATE_PAGE` | `true` | 浏览器缺密码时返回解锁页（`false` 则一律 JSON 401） |
| `STATE_PATH` | `rp_state.json` | 控制台改动的落盘位置；Railway 想持久化需指向 Volume 内路径 |
| `AUTO_LOAD_STATE` | `true` | 启动时是否自动读回 `STATE_PATH` |
| `BLOCK_PRIVATE_NETWORK` | `true` | SSRF 防护：目标解析到内网/环回/`*.internal`/元数据地址直接 403 |
| `CONNECT_TIMEOUT` / `READ_TIMEOUT` | `10` / `45` | 秒 |
| `MAX_CONNECTIONS` | `200` | 连接池上限 |
| `MAX_CONCURRENT` | `64` | 同时回源数，防免费实例被打爆 |
| `MAX_BUFFER_BYTES` | `8388608` | 可改写文本上限，超出则流式透传或 413 |
| `USER_AGENT_OVERRIDE` | 空 | 伪装 UA，如 Googlebot 或某个 App 的 UA |
| `EXTRA_UPSTREAM_HEADERS` | 空 | 追加固定头：`Referer: https://x.com;; Cookie: t=1` |
| `FORWARD_AUTHORIZATION` | `true` | 是否透传 `Authorization` |
| `WEBSOCKET_ENABLED` | `true` | WS 双向透传 |
| `SSL_VERIFY` | `true` | 自签证书的上游可设 `false` |
| `HTTP2` | `false` | `true` 则用 h2 回源（部分站点需要） |
| `EXPOSE_SERVER_HEADER` | `false` | 是否让响应带 `Server: uvicorn` |
| `LOG_LEVEL` | `INFO` | `DEBUG` 会打印 httpx 细节 |
| `ROOT_PATH` | 空 | 挂在子路径后面时给 uvicorn 用 |

---

## 4. 两道密码与控制台

### 密码分工（都只从环境变量注入，控制台里改不了）

| 密码 | 给谁 | 怎么带 | 不带的后果 |
| --- | --- | --- | --- |
| `ACCESS_KEY` | 用代理的访客 / 脚本 | 浏览器首次访问 `?ak=密码`（302 后写入 `rp_ak` Cookie，30 天）；或请求头 `X-Access-Key`；或 Cookie | 浏览器 → 解锁页；程序 → `401 unauthorized` |
| `CONSOLE_KEY` | 管服务的人 | 只在 `/__rp` 登录，签发 HMAC 令牌，之后走请求头 `X-RP-Token` | 只能看到登录屏；所有写接口 `401` |

要点：

* 控制台令牌**不落 Cookie**，只存当前标签页的 `sessionStorage`，所以不存在 CSRF 面，关标签页即失效。
* 没设 `CONSOLE_KEY` 时，可以用 `ACCESS_KEY` 进控制台，但**只读**：能看指标日志、能探测，写接口一律 `403`。
* 两个密码都没设 → 控制台直接停用（`403`），避免公网裸奔。
* 连错 `LOGIN_MAX_ATTEMPTS` 次会在 `LOGIN_WINDOW` 秒内锁住该 IP。

### 控制台 `/__rp` 能做什么

| 视图 | 内容 |
| --- | --- |
| 总览 | 自检告警横幅、四个 KPI（请求量 / 失败率 / P95 延迟 / 出口流量）、按秒聚合的速率图、每个挂载点命中与失败、最近请求、运行时信息 |
| 挂载点 | 增 / 改上游 / 删，**保存即生效**（路由表在请求时解析，不用重启）；带命中统计与来源标记（env 基线 / 控制台新增） |
| 代理参数 | 13 个开关 + 5 个数值 + 回源 UA，改动攒成 diff 一次性应用；标注哪些项需要重启 |
| 风控探测 | 输入 URL → 用本服务真实出口姿态回源一次，给出 `pass / partial / blocked` 与命中的风控产品、依据字符串、会话 Cookie |
| 日志与指标 | WARNING 级以上日志（环形缓冲 300 条）+ 最近请求明细 + 错误摘要 + 指标清零 |

### 改动会不会丢

会。**容器重启 = 回到环境变量基线**。想留住：

1. Railway 项目里给服务加一个 Volume，挂载到 `/data`；
2. 设 `STATE_PATH=/data/rp_state.json`；
3. 控制台「代理参数 → 写入状态文件」。

重启后（`AUTO_LOAD_STATE=true`）会自动读回；也可以在控制台点「从状态文件读回」或「回到环境变量基线」。

```bash
# 命令行等价操作（脚本化时用）
TK=$(curl -s -X POST https://你的域名/__rp/api/login \
       -H 'content-type: application/json' -d '{"key":"你的CONSOLE_KEY"}' | jq -r .token)
curl -s https://你的域名/__rp/api/overview -H "x-rp-token: $TK" | jq .metrics.total
curl -s -X POST https://你的域名/__rp/api/routes -H "x-rp-token: $TK" \
     -H 'content-type: application/json' -d '{"name":"docs","upstream":"https://docs.python.org/3/"}'
curl -s -X POST https://你的域名/__rp/api/probe -H "x-rp-token: $TK" \
     -H 'content-type: application/json' -d '{"url":"https://目标站/"}' | jq .verdict,.signals
```

五个视图依次是：总览（自检横幅 + 四个 KPI + 按秒聚合速率图 + 每挂载点命中/失败 + 最近请求）、
挂载点（增删改并标注来源）、代理参数（开关与数值攒成 diff 一次提交，标出哪些需要重启）、
风控探测、日志与指标。

---

## 5. 本地跑 / 自测

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env                # 改两行 ROUTE_DEMO
python run.py                       # http://127.0.0.1:8080

python selftest.py                  # 141 项端到端断言（三阶段，多组环境变量组合）
python selftest.py --fast           # 只跑阶段一（主功能）
python demo_upstream.py 9001        # 单独起「假上游」自己点着玩
docker build -t rp . && docker run -p 8080:8080 --env-file .env rp
```

`selftest.py` 会真起一个假上游（带 WebSocket echo 服务）加一个 uvicorn 实例，逐项校验：链接/CSS/srcset
改写、302 与 Set-Cookie 改写、Referer/Origin 伪装、GBK 编码、POST body、300KB 大文件流式、动态模式、
访问密钥与解锁页、控制台登录/只读降级/热改开关/在线增删挂载点/落盘读回/风控探测、SSRF 拦截、
WebSocket 透传。已在 **FastAPI 0.116 + Starlette 0.46（Py3.12）** 与
**FastAPI 0.162 + Starlette 1.7（Py3.10）** 两套依赖上跑通全部 141 项；Starlette 1.x 移除了
`add_websocket_route`，差异由 `main.add_ws_route()` 兼容层吸收，所以 Railway 装到新版本也不会起不来。

部署后自检：

```bash
curl -s https://你的域名/healthz                     # ok:true + 已加载的挂载点
curl -s "https://你的域名/proxy/?u=https://example.com&ak=你的密钥" | head -40
```

---

## 6. 反代的边界（重要，省得踩坑）

能过：静态站、文档站、博客、多数服务端渲染站点、图片/字体/视频、JSON 接口、表单登录、Session Cookie。

会难受，属于反向代理本身的固有限制，不是配置能救的：

1. **前端算好的绝对地址**：JS 里 `location.host` / `window.origin` 拿到的是你的域名，
   依赖它拼接口的 SPA（Vue/React 独立部署的前端）需要配合 `REWRITE_JS=true` 或改前端 base。
2. **History 路由 pushState**：`history.replaceState('/foo')` 会把地址栏改成 `/foo`，跳出挂载前缀后资源会 404。
3. **第三方登录 / OAuth 回调**：回调地址是上游域名，经代理后 state 校验常失败。
4. **强风控站点**：Cloudflare / 极验 / 瑞数一类会检测 TLS 指纹、JS 挑战、Header 顺序，反代基本过不去；
   需要的话得换 curl-impersonate / 真实浏览器方案。
5. **`Set-Cookie` 加了 `SameSite=Lax`**：跨站 iframe 嵌你的代理时，第三方 Cookie 需显式配 `SameSite=None`。
6. **缓存头透传**：上游的 `Cache-Control`/`ETag` 会带到客户端（改写文本时会剥 `ETag`/`Last-Modified` 避免对不上）。
7. **根挂载时** 内置 `/healthz`、`/__rp`、`/proxy` 仍占用，目标站的同名路径会被遮住（可用 `DYNAMIC_MOUNT` 挪走）。

---

## 7. 能通过哪些风控

判定原则：这个工具做的是「头部伪装 + 会话/Cookie/链接语义改写 + 让浏览器继续在你本地执行 JS」，
**没有**改变两件事——回源用的是 Railway 机房 IP，回源握手的 TLS 指纹是 Python httpx。
现代风控是 composite trust scoring（IP 信誉层、TLS/HTTP2 指纹层、JS 执行环境层、行为层近似合取），
整体通过率受最弱那一层约束，所以下面三档的边界基本就是「判定落在哪一层」。

| 档位 | 具体能过什么 | 为什么 |
| --- | --- | --- |
| **基本能过** | Referer / UA 型防盗链与 UA 黑名单；只检查 header 是否存在的规则；无挑战的 CDN 边缘（Cloudflare / Akamai 纯接入）；「下发会话 Cookie + 302」型握手；地域 / IP 白名单；CORS / 同源限制；按 IP 计数的低频限流 | 出站 `Referer`/`Origin` 已换成上游口径，UA 可覆盖；302 不自动跟随而是交回浏览器，Cookie 剥 Domain、加路径前缀，浏览器自己就把重定向链走完；上游看到的客户端只有 Railway 一个出口 |
| **看运气 / 会掉链子** | Cloudflare Turnstile、极验、易盾、数美等点选与滑块；只校验 `__cf_bm` / `acw_tc` 存在性的浅层评分；SPA 用 `location.host` 拼接接口、pushState 深链、Service Worker；OAuth / 短信登录回调；带 Range 断点续传的下载器 | 控件能在你浏览器里渲染并划过去，但站点后端拿 token 复验时，验证侧 IP 与回源 IP 不一致，常判失败；改写覆盖不到运行时动态拼出来的地址；回调域名与原站白名单不符 |
| **过不去** | 一切 **JA3 / JA4 / HTTP2 帧序** 指纹判定；`cf_clearance` 与 JS 挑战（反代下典型表现是**无限挑战循环**）；DataDome、PerimeterX/HUMAN、Imperva/Incapsula、Radware reese84；瑞数信息（URL 动态改写 + 混淆 JS + 执行环境探测）；加速乐 / 云锁 / 安全狗的 JS 计算段；Cloudflare Adaptive Intelligence 这类实时重训的机器人引擎 | 回源握手由 httpx 发出，与你的浏览器无关，换 UA 完全无效；这些防护把会话凭证绑到 IP + 指纹 + 真实浏览器信号上，纯 HTTP 转发拿不到合法凭证。要过只能换实现：`curl-impersonate` / `curl_cffi` 之类做 TLS 伪造，或直接驱动真实浏览器（Playwright/CDP），或走住宅 IP |

想立刻验证某个站点属于哪一档，别猜——在控制台「风控探测」里填 URL 跑一次，或：

```bash
curl -s -X POST https://你的域名/__rp/api/probe -H "x-rp-token: $TK" \
     -H 'content-type: application/json' -d '{"url":"https://目标站/"}' | jq '{verdict, signals: [.signals[] | {name, layer, verdict}]}'
```

规则表在 `probe.py`（25+ 条，按 `Set-Cookie` 名、响应头、页面标记匹配，每条都带命中依据），
可自行加条目。注意探测请求由服务端发出，指纹与真实反代一致，因此「探测被拦」基本等于「反代也会被拦」。

依据：
- Cloudflare Adaptive Intelligence（机器人引擎持续重训、随机下发一次性规则，2026-09）
  https://blog.cloudflare.com/zh-tw/introducing-adaptive-intelligence/
- Cloudflare Signals Intelligence：按 JA4 给出 browser_ratio / heuristics 等全局统计
  https://developers.cloudflare.com/bots/additional-configurations/ja3-ja4-fingerprint/signals-intelligence/
- Turnstile Ephemeral IDs：跨 IP 识别同一设备，轮换出口 IP 不再有效
  https://developers.cloudflare.com/turnstile/tutorials/fraud-detection-with-ephemeral-ids/
- 数据中心 ASN / 云出口 IP 在 IP 信誉层天然劣势（Cloudflare 反爬白皮书）
  https://lncrawl.github.io/scraper/whitepaper/Cloudflare_Bypass.pdf

---

## 8. 合规提示

反代别人的站点请把 `ACCESS_KEY` 设上，别把实例当公共跳板：流量按出口流量计费，
Railway 免费额度用完后按 CPU/内存/流量结算；代理有版权内容或用于绕墙、刷量、爬取的地方，
请自行确认目标站 robots / 服务条款与所在地法规。

---

## 9. 文件结构

```
main.py            # 路由、中间件、转发核心、运行时热更新（约 780 行，注释齐全）
runtime.py         # 环境变量基线 + 控制台覆盖层 + 指标 + 日志缓冲
admin.py           # 控制台 API：登录签发、配置读写、挂载点 CRUD、探测
probe.py           # 风控签名规则表与三级判定（pass / partial / blocked）
static/console.html# 控制台单页（零依赖，内联 CSS/JS/SVG）
static/gate.html   # 访客解锁页（缺 ACCESS_KEY 时返回）
static/portal.html # 访客门户：输入域名直接代理（/ 无根挂载时，或 /__rp/home）
config.py          # 环境变量 -> Settings
rewriter.py        # HTML/CSS/srcset/meta-refresh 改写 + fetch/XHR shim
ws_proxy.py        # WebSocket 双向隧道
run.py             # 读 $PORT 启动 uvicorn（Railway 入口）
railway.toml       # 启动命令 / 健康检查 / 重启策略
Procfile           # Nixpacks 备用入口
Dockerfile         # 想用 Dockerfile 构建器时用这个
.python-version    # Nixpacks 选 Python 3.12
selftest.py        # 端到端回归测试（141 项，三阶段）
demo_upstream.py   # 假上游，配合 selftest / 手动验证
.env.example       # 全量配置注释
```
