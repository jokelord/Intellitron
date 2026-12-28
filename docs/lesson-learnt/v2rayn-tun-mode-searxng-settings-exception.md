# SearXNG 代理例外记录：本机 `v2rayn-tun` 模式与 `settings.yml` 配置

日期：2026-12-28。环境：Ubuntu / Jetson Thor（ARM64）；SearXNG `2026.10.9-f4822b3fc`（Docker Compose `deploy/searxng/`）；v2rayN + Xray-core（外置 systemd 服务 `v2rayn-tun.service`）。

> **适用边界**：本文记录的是**本机特例**（已部署独立 `v2rayn-tun` 透明代理服务）。仓库常规部署文档（`deploy/searxng/01_Docker-Compose安装及searXNG拉取教材.md`、`deploy/searxng/02_searxng-backend-managed-setup.md`）面向未启用全局 TUN、通过 `host.docker.internal:10808` 显式代理外网引擎的通用环境，二者不要混用。

## 1. 现象（Issue Description）

按仓库常规配置在 `deploy/searxng/core-config/settings.yml` 中为海外引擎显式配置：

```yaml
proxies:
  all://:
    - http://host.docker.internal:10808
```

并重启 SearXNG 容器后，本地 Agent 调用 `web_search` 与 `search_and_fetch` 连续全部返回 0 结果。`unresponsive_engines` 返回：

```text
不可用/受限搜索引擎: baidu (parsing error), duckduckgo (HTTP connection error), google (HTTP connection error), sogou (unexpected crash)
```

`searxng-core` 容器日志同时持续出现：

```text
WARNING:searx.network.google: ConnectionError: the server has disconnected, retrying
WARNING:searx.network.duckduckgo: ConnectionError: the server has disconnected, retrying
WARNING:searx.engines.google: ErrorContext('searx/search/processors/online.py', 211, ..., 'curl_cffi.requests.exceptions.ConnectionError', None, (None, None, 'www.google.com')) False
WARNING:searx.engines.duckduckgo: ErrorContext('searx/search/processors/online.py', 211, ..., 'curl_cffi.requests.exceptions.ConnectionError', None, (None, None, 'html.duckduckgo.com')) False
```

（同期国内引擎 `baidu`、`sogou`、`360search` 及 `startpage`、`mojeek` 的失效原因见第 4 节。）

## 2. 根因与证据（Root Cause）

### 2.1 `host.docker.internal:10808` 被直接拒绝

1. 宿主机 `xray`（v2rayN 普通核心）仅监听回环地址 `127.0.0.1:10808`（以及 DNS `127.0.0.1:1053`），**并未**开启“允许来自局域网的连接”监听 `0.0.0.0:10808`：
   ```text
   LISTEN 0 4096 127.0.0.1:10808 0.0.0.0:* users:(("xray",...))
   LISTEN 0 4096 127.0.0.1:1053  0.0.0.0:* users:(("xray",...))
   ```
2. 容器内 `host.docker.internal` 解析为 `172.17.0.1`（Docker `host-gateway`）。在 `searxng-core` 内直接发起 TCP 连接 `172.17.0.1:10808` 立即失败：
   ```text
   ConnectionRefusedError(111, 'Connection refused')
   ```
3. 因此，只要 `settings.yml` 显式写死了 `http://host.docker.internal:10808`，海外引擎流量就会被主动导进一个拒绝连接的端口，导致 `curl_cffi` 报 `ConnectionError`。

### 2.2 本机实际已启用外置 `v2rayn-tun` 透明代理

参考本机独立技能包 `~/Project/prevent-DNS-and-webRTC-leaks/skills`（尤其是 `SKILL.md` 与 `references/xray-tun-service.md`），本机的代理拓扑与常规 v2rayN 手动代理不同：

```text
普通应用 / Docker 容器出站 → systemd 管理的 v2rayn-tun 网卡 → 本机 SOCKS 127.0.0.1:10808
                                                                      ↓
                                                          v2rayN 管理的普通 Xray → 代理节点

系统解析器 → 普通 Xray UDP/TCP 127.0.0.1:1053 → 经代理节点的加密 DNS
```

- 宿主机网络接口存在 `v2rayn-tun`（`172.31.0.1/30`），主路由表包含 `0.0.0.0/1 dev v2rayn-tun metric 1` 与 `128.0.0.0/1 dev v2rayn-tun metric 1` 两条全量捕获路由。
- 在 `searxng-core` 内**不配置任何 proxy** 直接访问外网校验接口，与宿主机走 `http://127.0.0.1:10808` 的 IPv4 出口完全一致（同一国家且同一出口 IP）。
- **容易误判的点**：在此模式下，v2rayN GUI 的“TUN 总开关”和“旧版 TUN 保护”**保持关闭才是正常状态**，不能凭 GUI 开关判断 TUN 是否生效，也不要为了兼容旧教程而把 `10808` 盲目改成 `0.0.0.0:10808` 或再打开 GUI TUN（后者会额外创建 `xray_tun`，与 `v2rayn-tun` 争用地址和路由）。

## 3. 已验证解决方案（Verified Solution）

### 3.1 当前本机方案（沿用 `v2rayn-tun`）

在 `deploy/searxng/core-config/settings.yml` 中：

- **移除**所有引擎的 `proxies: { all://: [http://host.docker.internal:10808] }`，也不在 `outgoing` 下设置全局 `proxies`，让容器出站流量自然经过 `v2rayn-tun` 透明代理。
- 保留 `valkey.url: redis://valkey:6379/0`、`server.limiter: false` 与 `outgoing` 超时控制（当前 live 配置为 `request_timeout: 9.0`、`max_request_timeout: 12.0`）。
- 只启用在当前出口 IP 与 SearXNG `2026.10.9` 下实测稳定、返回文章深链的引擎，并显式设置 `disabled: false` 与 `inactive: false`：

```yaml
use_default_settings:
  engines:
    keep_only:
      - bing
      - yandex
      - bing news
      - duckduckgo news
      - yahoo news
      - chinaso news

engines:
  - name: bing
    disabled: false
    inactive: false

  - name: yandex
    disabled: false
    inactive: false

  - name: bing news
    disabled: false
    inactive: false
    categories: [general, news]

  - name: duckduckgo news
    disabled: false
    inactive: false
    categories: [general, news]

  - name: yahoo news
    disabled: false
    inactive: false
    categories: [general, news]

  - name: chinaso news
    disabled: false
    inactive: false
    categories: [news]
```

> 说明：`deploy/searxng/core-config/settings.yml` 归属容器用户 `977:977`（`0664`）。修改后需保留 `977:977` 所有权，并执行 `./dc down && ./dc up -d` 彻底重载引擎列表。

### 3.2 若日后停用 `v2rayn-tun`，如何切回常规模式

若本机停用 `v2rayn-tun.service` 并切回非 TUN 模式，**必须同时完成以下两步**，否则 SearXNG 海外引擎会重新失联：

1. 在 v2rayN【参数设置】中开启“允许来自局域网的连接”，并确保**不要**勾选“为局域网打开新端口”（使 `xray` 监听 `0.0.0.0:10808`）。
2. 为 `settings.yml` 中的 `bing`、`yandex`、`bing news`、`duckduckgo news`、`yahoo news` 补回引擎级代理：
   ```yaml
   proxies:
     all://:
       - http://host.docker.internal:10808
   ```
   随后执行 `cd deploy/searxng && ./dc down && ./dc up -d`。

## 4. 同期排查出的非代理因素（便于复盘）

去掉错误的 `10808` 代理后，原有 8 个引擎在 `searxng-core` 内仍全部失败或静默返回空结果，这也是当时全军覆没的叠加原因：

| 引擎 | 实测表现（SearXNG `2026.10.9`） | 处理 |
| --- | --- | --- |
| `google` | 当前代理出口 IP 触发 `SearxEngineAccessDeniedException` | 暂不启用（换用低风控出口 IP 后可重试） |
| `duckduckgo` | 网页版触发 `SearxEngineCaptchaException` / `AccessDenied` | 改用走 JSON 接口的 `duckduckgo news` |
| `startpage` / `mojeek` | 默认配置带 `inactive: true`，原文件只写 `disabled: false` 导致静默跳过；强行激活后 `startpage` 报 `JSONDecodeError`，`mojeek` 连续请求即触发 `AccessDenied` | 暂不启用 |
| `baidu` | 验证码跳转至 `bioc-static.cdn.bcebos.com/pages/ds_svcp.html`，SearXNG 只识别旧域名 `wappass.baidu.com/static/captcha`，对 HTML 执行 `json.loads()` 报 `JSONDecodeError` | 暂不启用 |
| `sogou` | 返回 `/captcha/` 重定向，且 `searx/engines/sogou.py:56` 在 `curl_cffi` 迁移后访问不存在的 `resp.next_request`，必现 `AttributeError` | 暂不启用 |
| `360search` | 重定向至 `qcaptcha.so.com/noresult.html`，未抛验证码异常而静默返回 0 结果 | 暂不启用 |
| `chinaso news` | 默认仅挂在 `news` 分类，英文查询会报 `SearxEngineAPIException` | 仅保留在 `categories: [news]` |
| 5 个学术引擎 | `keep_only` 已注释但 `engines:` 仍保留覆盖项，导致启动报 `The "engine" field is missing` | 一并移除未启用项的覆盖配置 |

另外，若将来需要向 `settings.yml` 添加默认 `inactive: true` 的引擎，必须同时写 `disabled: false` 与 `inactive: false`。

## 5. 验证与排查清单

1. **确认本机是否处于 `v2rayn-tun` 模式**（避免套错教程）：
   ```bash
   ip -br addr | grep v2rayn-tun
   ip route show | grep -E '0\.0\.0\.0/1|128\.0\.0\.0/1'
   ss -tlnp | grep -E '10808|1053'
   # 若需查看外置 TUN 服务与 DNS 就绪状态：
   python3 ~/Project/prevent-DNS-and-webRTC-leaks/skills/scripts/tun_manager.py status
   ```
   - `v2rayn-tun` 网卡存在、主路由表有 `0.0.0.0/1` / `128.0.0.0/1`、且 `xray` 仅监听 `127.0.0.1:10808` → 按本文 **3.1** 不写 `proxies`。
   - 没有 `v2rayn-tun` 且 `10808` 监听 `0.0.0.0:10808` → 按仓库常规教材与 **3.2** 显式配置 `http://host.docker.internal:10808`。
2. **确认 SearXNG 容器无 proxy 也能正常出站**：
   ```bash
   docker exec searxng-core /usr/local/searxng/.venv/bin/python -c \
     'from curl_cffi import requests; print(requests.get("https://ipinfo.io/country", timeout=6).text.strip())'
   ```
3. **验证中英文搜索结果**：
   ```bash
   curl -sS "http://127.0.0.1:8080/search?q=ChatGPT+Ada+OpenAI+news&format=json" | python3 -c 'import sys,json; d=json.load(sys.stdin); print("EN:", len(d["results"]), "unresp:", d["unresponsive_engines"])'
   curl -sS --data-urlencode "q=人工智能 大模型 最新进展" -G "http://127.0.0.1:8080/search?format=json" | python3 -c 'import sys,json; d=json.load(sys.stdin); print("ZH:", len(d["results"]), "unresp:", d["unresponsive_engines"])'
   ```
4. **实测结果**：
   - 使用上述配置在 `searxng-core` 内通过 Flask `test_client` 验证：英文查询 2.31s / 42 条、英文新闻 0.91s / 43 条、中文查询 0.89s / 35 条，启动无 `engine field is missing` 报错。
   - 替换线上 `settings.yml` 并重启后，用户复测确认 `web_fetch` 与 `search_and_fetch` 成功率大幅提升。
