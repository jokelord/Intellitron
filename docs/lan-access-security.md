# 1. 对本机：直接登陆，不需要 Nginx

## 1.1 本机启动

在项目根目录，先按现有流程启动所需推理服务，再分别在两个终端启动：

```bash
bash scripts/4_start_backend.sh
```

```bash
bash scripts/5_start_frontend.sh
```

Jetson 本机浏览器打开 **`http://localhost:3000/`** 或 **`http://localhost:3000/vision`**。端口若有修改，以 frontend 实际端口为准。

默认 `access.local_admin_bypass: true`，本机直接准入，共享现有完整能力。**无需安装 Nginx，无需启动 `6_start_gateway.sh`，也无需先创建 LAN 用户簿或证书。** HTTP/SSE 通过本机 Next proxy；语音 WS 直接连接回环 backend，端口从已准入配置取得。相机、麦克风仍需浏览器权限和对应硬件/模型支持。

## 1.2 本机与局域网入口的区别

本机入口仅绑定回环地址，通过真实回环连接、精确本机 Host/Origin 验证。把浏览器请求伪造成 localhost、从局域网发送转发头，均不能取得本机身份。

LAN 用户才需要下面的 HTTPS 网关准备流程。缺少或无效的 Web 凭据/证书材料时，backend 可保持明确的 local-only 状态，全部网关准入关闭；不会生成材料或匿名开放 LAN。修复材料后重启 backend，再启动网关。

配置变更和本次代码更新需重启相应 backend/frontend 进程后生效；网页刷新不能加载仍在运行的旧代码。若关闭 local_admin_bypass，本机例外也关闭，须使用完整网关准入流程。

# 2. 对局域网内的非本机：找配置和用户簿

## 2.1 只维护两份 YAML

所有命令都在项目根目录执行。

| 要改什么 | 文件 |
| --- | --- |
| 服务器地址、允许的局域网、免登录 IP | `config/config-security.yaml` |
| 需要登录的帐号 ID / PASSWORD | **`data/security/password-book.local.yaml`** |

**日常只需：编辑用户簿 → 重启 backend。无需 import。** 默认用户簿就是上表文件，不是 `/protected/password-book.yaml`。

`config/config-overall.yaml` 的 `security` 选择实际安全配置。自定义配置时，以 `setup` 打印的实际路径为准。用户簿包含明文密码，保存在本机私有目录，已排除版本管理；不要公开、提交或发送给他人。

## 2.2 首次检查服务器地址

打开安全配置，核对以下字段：

| 字段 | 用途 |
| --- | --- |
| `network.ingress_ipv4` / `ingress_port` | 服务器 LAN 地址与 HTTPS 端口，推荐端口 8443 |
| `network.allowed_lan_cidrs` | 哪些局域网来源可以打开登录页 |
| `network.allowed_hosts` / `allowed_origins` | 可省略：Host 从入口 IP/端口生成，Origin 从最终 Host 生成；显式填写时严格校验 |
| `tls.subject_alt_names` | 可省略：从最终 Host 推导服务器 IP / 域名；显式填写时须覆盖访问地址 |
| `access.local_admin_bypass` | 默认 true，本机独立入口直接使用；false 关闭本机例外 |
| `access.bypass_ips` | 可免登录的设备精确 IP；空列表表示其他 LAN 设备均需登录，本机默认免登录单独控制 |
| `access.credential_source` | 推荐值 `password_book`，直接使用用户簿 |

仓库 LAN 地址是示例，须按实际网络填写。通常只需维护下面的网络段，其余安全配置保留：

```yaml
security:
  network:
    ingress_ipv4: 192.168.1.88
    ingress_port: 8443
    allowed_lan_cidrs: [192.168.1.0/24]
```

省略 `allowed_hosts` 和 `allowed_origins` 后，程序自动得到 `192.168.1.88:8443` 与 `https://192.168.1.88:8443`；端口 443 自动省略。需要额外域名时才显式配置 `allowed_hosts`，Origin 仍可省略并从所有 Host 生成。显式 Origin 必须与最终 Host 精确对应。

上述字段只有**省略键**才启用推导；填写 `null`、`[]` 或错误值会报错，不会偷偷恢复默认。旧配置仍支持显式列表，迁移时删除重复的 Host/Origin 两行即可；只改 IP 却保留旧显式列表会被拒绝。

全新安装还可省略 `tls.subject_alt_names`，程序从最终 Host 推导证书身份。已有安装先保留原 SAN 配置；删除它可能改变证书期望集合，需要按第 7.3 节明确续签。帐号 ID 与服务器地址、客户端来源 IP 均无绑定关系。

# 3. 局域网访问：依赖安装与首次准备

## 3.1 分清 Python 依赖和系统软件

Python 依赖统一维护在 **`requirements/requirements_for_sglang.txt`**，安装到 `.sglang`。安全功能复用其中的 FastAPI、Pydantic 和 PyYAML，WebSocket 相关依赖也在同一清单声明；密码哈希使用 Python 标准库。

**Nginx 和 OpenSSL 是系统软件，使用 Ubuntu 的 apt 安装，不安装到 `.sglang` 或 `node_modules`。** 即使终端显示 `(.sglang)`，下面的 apt 命令仍操作系统软件。Nginx 负责 LAN HTTPS 网关，OpenSSL 用于证书签发和检查；本机独立访问仍无需 Nginx。

## 3.2 安装 Nginx（Ubuntu / Jetson）

### 3.2.1 首次安装

以下适用于尚未部署其他 Nginx 站点的机器。已按本节安装配置过，可直接执行第 3.2.2 节验证；如果 Nginx 承载其他站点，则保留其现有服务，不执行本节的服务屏蔽或停止操作。

Ubuntu 安装包会尝试启动默认 Nginx 服务。为保持本项目只使用配置中的 LAN 入口，首次安装前先屏蔽默认系统服务，再安装软件：[Ubuntu 安装说明](https://ubuntu.com/server/docs/how-to/web-services/install-nginx/)、[systemd mask 说明](https://www.freedesktop.org/software/systemd/man/latest/systemctl.html)。

```bash
sudo systemctl mask nginx.service
sudo apt update
sudo apt install nginx openssl
sudo systemctl stop nginx.service
```

这里的 `mask` 阻止 systemd 自动或手动启动发行版默认站点，最后的 `stop` 同时处理系统服务先前已经运行的情况。保持屏蔽状态即可；它不影响第 6.1 节的项目脚本直接运行 Nginx。只在安装软件及管理系统服务时使用 sudo，项目启动脚本使用当前普通用户运行。

### 3.2.2 验证安装

```bash
command -v nginx
nginx -v
openssl version
```

应能看到 Nginx 可执行文件路径、Nginx 版本和 OpenSSL 版本。如果已安装但当前 PATH 找不到 Nginx，可在启动时显式指定 Ubuntu 的安装路径：

```bash
NGINX_BINARY=/usr/sbin/nginx bash scripts/6_start_gateway.sh
```

该命令会实际启动网关，应在完成用户簿、证书信任和第 6.1 节的 backend/frontend 启动后运行。脚本自动生成并检查项目配置，使用 `data/security/nginx/` 私有运行目录；不依赖系统默认站点配置。

## 3.3 初始化

```bash
.sglang/bin/python scripts/security_admin.py setup
```

命令准备缺失的用户簿、内部网关键、本地 CA 和服务器证书，并打印：

1. **用户簿实际路径**：下一步编辑它。
2. **CA 公钥证书实际路径**：第 5 节在客户端安装信任。
3. **浏览器访问地址**：服务启动后使用。

重复执行保留现有用户、密钥及有效证书，不轮换 CA。已有材料不完整或无效时明确报错，不擅自覆盖。命令不启动服务、不安装 Nginx、不改网络或自动调整已有权限。

## 3.4 已执行过旧命令

保留已经生成的材料，运行同一个 `setup`。不再需要依次执行 `init-private-files`、`init-ca`、`issue-server` 或 `import-password-book`。

推荐模式只读取用户簿。旧 `credentials.local.yaml` 保留用于兼容，在 `password_book` 模式不参与授权，也不与用户簿合并。旧流程中仅存在于该哈希文件的账户，需要管理员明确写入用户簿；不能从哈希恢复原密码。

# 4. 编辑 ID / PASSWORD

## 4.1 用户簿在哪里

默认文件：**`data/security/password-book.local.yaml`**。用文本编辑器打开；如果 `setup` 打印了自定义位置，就编辑那个文件。

空簿为 `users: []`。增加用户时改成以下结构，并把 password 的说明文字替换成自己设置的密码：

```yaml
users:
  - id: "alice"
    password: "请替换为你为这个帐号设置的密码"
  - id: "张三"
    password: "请替换为另一个帐号的密码"
```

多个用户在 `users` 下继续加行。长随机 token 也可填在 `password` 字段。**ID 是自定义的唯一用户帐号，不要求特定编码或生成算法，也不要求是 IP。** 支持中文、字母、数字、标点、空格及 emoji，长度 1～128 个字符，不能全是空白，不能含控制符或换行。ID 和密码均须为 YAML 字符串，建议始终加引号，特别是纯数字或包含标点时。

**一个 ID 只能有一条帐号密码记录。** 完全相同 ID 的重复行一律拒绝，无论密码相同或不同；不会用后一条覆盖前一条。帐号区分大小写，ID 和密码均按原样匹配，不自动删空格或改变写法；`alice` 与 `Alice` 是两个不同帐号。

**帐号与客户端 IP 无关。** 登录页输入簿中自定义 ID 和密码，来源 IP 单独显示。设备通过 DHCP 获得新 IP 时无需修改用户簿。已有 ID（包括 `id: "192.168.1.66"` 这样的文本）可继续作为普通字符串帐号使用，不需要转换或另行生成 ID。

测试帐号密码登录时，该设备须不在 `bypass_ips`，且不属于本机默认免登录来源，否则它会直接使用。

## 4.2 生效与撤销

保存后首次启动 backend；若已运行，受控重启 backend。增加用户、改密码、删除行均按这个操作生效，无需 import。

改密码时直接修改该 ID 所在行的 `password`，不要再添加一条相同 ID。同一帐号从不同批准 LAN 设备登录时使用同一套 ID / PASSWORD，不按设备 IP 另外建立密码记录。

删除用户行后，该密码身份在重启后失效。若设备仍在 `bypass_ips`，还需删除其免登录资格。全部删除时保留合法 YAML：`users: []`。

backend 启动时把密码转为内存哈希，运行期间使用固定快照，不另外生成需要你管理的哈希用户表。重启使现有登录失效，也可能中断任务，维护前先结束任务。

# 5. 客户端安装证书信任

## 5.1 安装 CA 公钥证书

通过可信方式把第 3 节打印的 CA **公钥证书**提供给客户端，在客户端的系统或浏览器安装信任。不同系统的安装入口不同。

不要分发 `.key` 私钥。信任 CA 不会自动获得登录权限；添加用户和登录也不会改写证书。

## 5.2 核对访问地址

使用 `setup` 打印的 HTTPS 地址。服务器 IP / 域名改变时，先更新第 2.2 节配置，再按第 7.3 节续签服务器证书。

# 6. 局域网网关启动与使用

## 6.1 启动服务

先按既有流程启动所需推理服务，再在不同终端启动：

```bash
bash scripts/4_start_backend.sh
```

```bash
bash scripts/5_start_frontend.sh
```

```bash
bash scripts/6_start_gateway.sh
```

Nginx 安装见第 3.2 节；可用 `NGINX_BINARY` 指定现有可执行文件。网关脚本不安装软件。前端默认执行生产构建，依赖需已安装。

独立 SGLang、vLLM、ASR、OCR 回环启动不要求先准备 Web 用户簿或证书。

## 6.2 浏览器登录

打开打印的地址。默认示例为 `https://192.168.1.88:8443/`；Vision 使用同一地址的 `/vision`。

服务器本机默认直接进入；其他白名单 IP 也可免登录，其余设备输入簿中的帐号 ID 和对应密码。获准用户共享现有能力和工作环境。

当前帐号、登录方式、当前来源 IP 与退出操作统一位于 **设置 → 帐号信息**，不再占用页眉。白名单/本机免登录者没有登录帐号，不显示无效的退出按钮；密码登录者可在该页退出。切换帐号标签不会保存或重置模型参数，退出不会清空会话或停止后台任务。

访问状态区分“本机免登录”“本机免登录（网关）”与“IP 白名单访问”，由后端返回实际准入原因。旧后端未返回原因时显示“免登录访问”，不根据显示的 IP 猜测。

登录 Cookie 不绑定固定客户端 IP：同一浏览器在允许 LAN 内换 IP 后，在有效期内可继续使用；网络切换导致连接断开时仍需正常恢复连接。退出、到期或重启 backend 后须重新登录。换到允许网段之外仍拒绝访问。失败限流按真实来源 IP 统计，单 IP 会话容量按登录时来源统计；帐号不是额外的免登录 IP。

局域网浏览器统一访问 HTTPS 网关，不直连 backend、Next、ASR 或推理端口；HTTP、SSE 与 ASR WSS 共用同源入口。本机独立访问使用第 1 节流程。

# 7. 日常维护

## 7.1 用户和密码

编辑第 4 节用户簿，保存，重启 backend。不要执行 import 或手工修改哈希文件。用户簿只管理 LAN 密码身份，本机默认免登录不依赖簿中条目。登录恢复后不会自动重发旧 send、Stop、compact 或 Cycle。

密码最多 4096 个字符。登录 JSON 请求默认上限为 64 KiB，以容纳多字节字符和 JSON 转义；只影响登录路径，不提高聊天或图片额度。如果主动调小 `security.login.max_body_bytes`，较长密码可能先达到请求字节限额。已有配置仍为 4096 字节时，可按需要改为推荐值 65536，重启受影响服务。

## 7.2 白名单和网络配置

编辑安全 YAML 后，检查并受控重启受影响服务。网关地址、端口或内部 key 改变时，须同时重新启动 gateway。

### 7.2.1 同一个批准网段内更换 IP

1. 修改 `network.ingress_ipv4`。省略 Host/Origin 时，它们会同步推导；端口也只需维护 `ingress_port` 一处。
2. 检查证书身份：显式 SAN 已含新 IP 时保持原列表；否则按第 7.3 节更新身份并续签。SAN 采用自动推导时，入口变化也会改变期望证书身份。
3. 受控重启 backend 和 gateway，浏览器访问新的 HTTPS 地址。程序不自动切换运行中的监听地址。

### 7.2.2 更换到另一个局域网

1. 用 `ip -4 -brief address show` 确认真实网卡地址，修改 `ingress_ipv4`。不要选择 Docker 网桥或旧无线网络的地址。
2. 明确更新 `allowed_lan_cidrs`；程序不会从 IP 猜测 `/24`、选择网卡或自动批准新网段。例如确实同时批准两个网络时，才填写 `[192.168.1.0/24, 192.168.2.0/24]`。只保留新网络时，应同时移除已不属于批准网段的旧 `bypass_ips`，或明确填入需要免登录的实际新设备 IP。
3. 按第 7.2.1 节处理证书、重启及新地址访问。用户帐号和密码不随 IP 改变，免登录 IP 不会自动换号。

网段是独立的准入政策，Host/Origin 是入口地址的派生值；减少重复填写不等于自动扩大可访问范围。

网络限制只涉及本项目入站端口：内部服务回环，网关仅接受批准 LAN。管理员核验项目没有 WAN 转发或公网隧道；保留 SSH、无关服务及正常出站搜索、抓取、下载。脚本不改防火墙和路由器。

## 7.3 证书续签

证书到期或服务器访问身份变化时才执行：

```bash
.sglang/bin/python scripts/security_admin.py renew-server
```

然后重启 gateway。该命令保留原 CA，客户端无需重新安装同一 CA。CA 轮换是另外的高级操作，不属于添加用户或日常续签流程。

`tls.subject_alt_names` 显式填写时是证书允许使用的完整服务器身份集合；省略时由最终 `network.allowed_hosts` 的服务器名推导。证书 SAN 必须与最终集合一致，所有访问地址都必须包含在其中。SAN 中可以有暂未列入 allowed_hosts 的显式服务器身份，但不是自动授权新的 HTTP Host。

已有配置若预先列出两个网络的服务器 IP，且已签发的证书与该列表一致，在两者之间切换入口不需要重新签发。需要新增/删除身份时明确执行上述续签；程序不会自动覆盖现有证书，也不会轮换 CA。只有 localhost/127.0.0.1 的旧 ASR 证书不能直接用于 LAN 地址。添加用户或客户端换 IP 不需要改变 SAN。

# 8. 常见问题

## 8.1 找不到 password-book.yaml

默认文件名是 **`password-book.local.yaml`**，位于 **`data/security/password-book.local.yaml`**。运行第 3 节 `setup`，按打印路径打开。不要执行旧教程中带 `/protected/password-book.yaml` 的示例命令。

## 8.2 修改后旧密码仍可用

确认 `credential_source` 为 `password_book`，修改的是打印的文件，并已重启 backend。确认该设备不在免登录白名单。刷新网页不会加载用户簿。本机默认免登录不能用来判断密码是否已撤销，应从非免登录的 LAN 设备测试密码。

如果仍提示帐号必须符合固定格式或要求转换旧 IP 帐号，确认运行的是更新后的项目代码和选中的安全配置；当前版本直接使用自定义帐号名。重复帐号则删除重复行或选择不同 ID。后端本机入口可继续使用，不代表 LAN 凭据已通过检查。

## 8.3 请求频繁或服务繁忙

请求过于频繁表示登录进入冷却期，稍后再试；服务繁忙表示验证或会话容量不足。它们不表示密码一定错误。

## 8.4 证书或私有文件校验失败

按报错实际路径检查。用户簿、网关键和私钥须为当前用户拥有的普通文件，权限 0600，私有目录 0700；不支持符号链接。不要放宽权限或删除 CA 来绕过错误；已有材料无效时 setup 不覆盖它。

## 8.5 手机输入地址出现 400

LAN 入口使用 HTTPS，例如 `https://192.168.1.88:8443/vision`。误用 HTTP 访问该 TLS 端口时，新网关配置会自动跳转至固定 HTTPS 地址，并保留页面路径和查询参数，无需另外开放 80 端口。首次使用仍须完成客户端 CA 信任。

更新网关代码后需重启 `6_start_gateway.sh` 才能加载新配置。裸地址在不同浏览器可能被解释为搜索、HTTP 或 HTTPS；明确输入 HTTPS 地址最直接。

## 8.6 头像或欢迎图无法显示

检查服务器上配置的图片文件确实存在。已有本地图片通过受保护的同源 `/api/backend/v1/webui/assets/…` 地址提供，手机不需要访问服务器文件系统路径或 backend 端口。模型图片上传与这些界面图片是不同链路。

配置文件不存在或无法登记时，页面使用空值/原有默认图，不再把服务器文件路径作为浏览器图片地址。已有 public 静态资源和显式 Web URL 仍按原方式使用。

图片只显示一部分时，不要提高上传预算：`max_body_bytes` 限制的是请求体，不限制图片下载。网关现已将代理响应临时目录设为项目私有运行目录中的 `nginx/proxy`，避免非 root Nginx 在慢连接下向不可写的系统目录落盘而截断响应。此项更新也需重启 `6_start_gateway.sh`。

前端或图片序列化代码更新后需重启 backend，并通过 `5_start_frontend.sh` 重新构建/启动前端。手机仍不显示时，核对是否使用最新页面及正确的 HTTPS 入口；服务器端返回成功不能替代手机端实际显示验收。

## 8.7 关闭本机免登录后 localhost 无法登录

`access.local_admin_bypass: false` 会关闭独立 localhost HTTP 通道。此时应打开管理员配置的 **HTTPS 局域网入口** 再输入帐号密码；不要在 localhost 页面反复尝试，也不要通过转发 Cookie 或开放 backend 端口绕过。登录页遇到这类本机 HTTP 403 会给出条件提示。配置默认仍为 true，本机免登录继续可用。

## 8.8 重新登录后相机预览失效

失权会停止相机流并清空预览；重新登录不会自动打开硬件。点击“开始”重新申请相机即可，旧采集或枚举结果不会写回新预览。现有后台 producer、会话历史和恢复记录不因相机状态清理而删除。


## 8.9 网关提示 Cannot assign requested address

`bind() ... failed (99: Cannot assign requested address)` 表示指定地址当前无法绑定，常见原因是服务器更换无线网络后仍配置旧 IP。先执行：

```bash
ip -4 -brief address show
```

将结果中的实际 LAN 地址与 `network.ingress_ipv4` 核对，按第 7.2 节更新网络配置。不要改成 `0.0.0.0` 或开启系统的非本机地址绑定来绕过检查。Host/Origin 已省略时无需重复填写；只增加 SAN 不会让本机获得该网卡地址。

# 9. 验收

## 9.1 区分代码验证与部署可用

单元测试、临时真实 Nginx 测试验证代码行为，不能证明客户端已信任 CA 或实际公网不可达。测试结果以本次交付说明为准。

## 9.2 实际设备检查

1. 验证白名单/本机免登录、非白名单帐号密码、错误帐号/密码、删除用户重启后拒绝；从不同批准 LAN IP 使用同一帐号，并确认同一浏览器更换 LAN IP 后 Cookie 继续有效。
2. 验证 Text/Vision、Chat/Agent、大于 1 MiB 图片、compact、WSS、SSE 和恢复。
3. 验证失权仅断开订阅并暂停本地采集，后台任务可恢复；采集需手动重启。
4. 检查 IPv4/IPv6 和容器实际监听，从其他 LAN 来源及独立外网检查本项目端口。
5. 检查证书信任与服务器名称，登录和新增用户前后证书不变。

目标设备与 LAN/WAN 检查未执行前，不宣布实际部署可用。
