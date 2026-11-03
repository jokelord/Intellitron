# 配置通用 MCP 与 REA

本仓库的 MCP MVP 支持 Linux 上的 stdio tools server。管理员通过 YAML 登记服务器，用户在 Web 高级设置中按服务器选择；manager/basic 分别配置。选中服务器后提供它公布的全部工具，没有工具搜索或逐工具勾选。

## 准备工作目录

MCP 条目省略 `cwd` 时会使用 `config/config-agent-operation.yaml` 中的 `agent.work_dir`。当前配置为仓库内的 `./.agent_workdir`；相对路径以项目根目录解析。启用 MCP、启动后端或运行验收脚本前，在项目根目录创建该目录：

```bash
mkdir -p -m 700 ./.agent_workdir
```

如果修改过 `agent.work_dir`，请创建实际配置的目录。仓库内的 `.agent_workdir` 不受系统临时目录清理影响，且已被 `.gitignore` 忽略；目录不存在会报 `mcp_config_invalid: mcp.servers[0].cwd`。也可以在 MCP 条目中显式填写已存在的 `cwd`；相对目录以项目根解析。

后端启动脚本把每次启动的 gate、nonce 和 SearXNG 清理记录放在仓库的 `temp/.backend-startup.*` 私有目录中，正常退出时只清理本次启动目录。`temp` 不存在时会自动创建，且已被 `.gitignore` 忽略；它与 Agent 工作目录用途不同。

## 登记服务器

配置位置是 `config/config-agent-operation.yaml` 的 `mcp.servers`。首次启用时，将 `servers: []` 改为 `servers:`，再添加或取消注释完整条目：

```yaml
mcp:
  servers:
    - name: rea
      command: /opt/llm-mcp/node/bin/node
      args:
        - /opt/llm-mcp/rea/node_modules/rea-agents/scripts/rea.mjs
        - mcp
      env:
        REA_MCP_INPUT_SCHEMA_PROFILE: compact
        REA_MCP_OUTPUT_SCHEMA_PROFILE: full
      startup_timeout_seconds: 30
      tool_timeout_seconds: 450
      cancel_grace_seconds: 5
      shutdown_timeout_seconds: 10
```

这些 `/opt` 路径是本机根目录下的部署示例，必须换成实际安装位置。若 Node 由 nvm 安装，`command` 可以使用不包含用户名的写法：

```yaml
command: ~/.nvm/versions/node/v26.13.0/bin/node
```

启动器将开头的 `~/` 展开为运行后端的操作系统账户的主目录，配置仍保留 `~`；后端若由其他账户运行，应确认该账户下存在对应 Node。普通相对程序路径仍相对该服务器的 `cwd`，裸程序名仍走受控 PATH 查找。此处只展开 `command`，不会对 `args` 或环境变量值执行 shell 替换。

command/args 是固定的程序和参数，不填写 shell 命令、管道或 `bash -lc`；不要通过 PATH/NODE_OPTIONS 覆盖选择 Node。cwd 省略时使用已配置的 `agent.work_dir`，显式相对 cwd 以项目根解析。

服务器 name 必须唯一，使用小写字母开头的字母、数字、下划线或连字符。args 可以为空数组；env 仅接受字符串键值。URL/HTTP/SSE 不属于本版本支持范围，会明确报错，不能替代 command。

停用时，注释该服务器**完整条目**并重启后端即可。全注释后形成的 `servers: null` 与 `servers: []` 都表示空集合。不需要额外 enabled 开关，也不需要删除浏览器缓存；被移除的未来选择会提示并剔除。

## 在设置中使用

1. 重启后端。启动期通过临时连接读取完整工具目录，随后关闭临时进程；设置显示实际工具数量与连接错误。
2. 打开 Text 或 Vision 页面的高级设置，在对应 manager/basic MCP 列表中勾选服务器。新安装的 MCP 默认不勾选。
3. 向新 Agent context 发送第一条消息。接纳后的快照决定该 context 的权限，设置随之锁定工具列表。
4. 如需更换选择，先按现有 Clear 流程清除该 context，再创建新上下文。修改浏览器默认值不会改变仍运行的后端 context。

普通 Chat 不使用这些工具。manager 创建的 basic child 使用父快照的 basic 选择，每个 child 有独立服务器进程；同一 context 切换 profile 后返回，会复用其原分析连接。

目录显示 available 只说明初始化和目录校验成功，不保证每个外部 provider 都已安装。REA 的具体可用操作应以同一连接上的 `binary_session` 结果为准。

## REA 固定版本与运行时

本功能的验收基线为 `rea-agents@6.8.0`，其 Node 范围为 `^22.23.4 || ^24.22.1 || >=26.12.1`。为 REA 使用满足要求的独立 Node 安装和绝对启动路径即可，不必切换前端或系统 Node。

1. 升级 Node.js（推荐使用 nvm）
推荐通过 nvm（Node Version Manager） 管理 Node.js，可以安装、升级、切换多个版本。

如果已经安装 nvm：
```bash
# 查看当前版本
node -v

# 安装最新 LTS（长期支持）版本
nvm install --lts

# 切换到最新 LTS
nvm use --lts

# 设置为默认版本
nvm alias default 'lts/*'

# 验证
node -v
```

2. 在受信、独立且可写的安装目录中，通过对应 Node 环境的 npm 安装固定 REA 版本，例如：

```bash
sudo npm install --prefix /opt/llm-mcp/rea --ignore-scripts --omit=optional --no-audit --no-fund rea-agents@6.8.0
```

目录位置可按部署实际情况更换。该示例不安装可选 Frida 或其他外部分析引擎，也不代表全部 REA provider 可用；需要它们时按各 provider 的官方要求另行安装。先确认该安装的 `package.json` 与 `bin.rea` 指向，启动时直接调用该入口，不让每个 context 运行 npx 再解析包。

本项目不需要运行面向 Codex/Claude 等客户端的 `rea setup`。那类命令会修改其他客户端注册，不会自动配置本项目 YAML。

**发布包与 main 的差异：**检查固定的 6.8.0 npm 包确认，输入 schema profile 支持 compact/full，输出 profile 只支持 full/off。不要把当前 main 文档中的 `REA_MCP_OUTPUT_SCHEMA_PROFILE=compact` 用于该发布包。默认示例使用 full；如明确选择 off，服务器不公布 outputSchema，但仍公布全部工具输入定义。host 会验证服务器实际提供的 outputSchema。

参考：[REA 安装说明](https://github.com/morluto/rea/blob/main/docs/installation.md)、[MCP contracts](https://github.com/morluto/rea/blob/main/docs/mcp-contracts.md)。发布版本应以实际安装包为准。

## 显式运行真实验收

使用项目的 Python 环境与已安装的绝对 Node / REA 入口运行：

```bash
cd ~/Project/LLM-deployment
.sglang/bin/python scripts/verify_mcp_rea.py \
  --node "$HOME/.nvm/versions/node/v26.13.0/bin/node" \
  --entry /opt/llm-mcp/rea/node_modules/rea-agents/scripts/rea.mjs \
  --report /tmp/rea-mcp-report.json
```

脚本不安装包、不运行 setup、不改活动 YAML，不需要正在运行的推理服务器。它通过本仓库 MCPRuntime 与真实会话权限执行目录发现、空参数 binary_session、JavaScript fixture 分析、Evidence 后续读取、独立上下文、错误状态和清理检查。退出码 0 表示该 lane 通过；检查 JSON report 的各步骤和 cleanup 字段，而不只检查工具名或握手。

这里的 `$HOME` 由终端 shell 展开后传入 CLI，用于避免在教程中写入具体用户名；YAML 的 `command` 使用上面的 `~/` 写法。

Ghidra 属于独立可选 lane，可同时提供 `--provider-fixture`、`--ghidra-home`、`--java-home`。Linux ARM64 需要安装声明支持的完整 JDK、`linux_arm_64` 原生反编译组件和 procps-compatible ps。没有这些前置条件时，报告必须明确标记未验证；普通 JavaScript/目录验收不构成 Ghidra 已可用的证明。

2026-11-02 的真实验收使用隔离的 Node 24.22.1 与 REA 6.8.0，通过了全部 229 个工具的发现、空参数 binary_session、JavaScript 分析、Evidence 记录读取、跨 profile 复用、第二上下文记录隔离、类型化失败和 Stop。实际模型工具 schema JSON 共 326,921 字节；选中 REA 会完整暴露这些定义。调用发出后的 Stop 本次走有界强制关闭，后续返回 `mcp_state_lost`，没有自动重连。context/shutdown 清理回执成功，运行时线程与已记录的进程均退出。可选 Ghidra lane 因前置依赖未提供而跳过。

同日补充的真实模型实验使用当前 Qwen3.6 tokenizer 和仓库 Qwen 模板：229 个工具使相同简短消息增加 **95,192 tokens**，约占 262,144 token 窗口的 36.3%。实际首轮模型输入为 96,047 tokens，首次正文约 46.7 秒；完整一次 JavaScript 分析和 Evidence 查询任务约 124.4 秒。后续工具反馈也会占用上下文；这里的 byte 数不能替代 token 预算。

该实验由真实 AgentRunner/LocalLLMModel/LLMService 驱动，模型选择了正确的分析工具，并使用返回的 Evidence ID 成功读取匹配记录。不过，最终文字把源码 `value + 7` 错述成了 `value + "static"`。因此只确认本次工具选择、执行与记录连续性成功，最终答案准确性未通过；单个任务也不足以给出总体工具选择成功率。本 MVP 不通过重写模型答案、裁剪历史或临时隐藏部分工具来掩盖这些成本和限制。

## Stop 与连接丢失

正常调用之间保留连接和 REA 状态。Stop 先取消精确调用；如果服务器有界终结，健康连接可以继续使用。如果无法确认终结，会关闭该 context/server 的进程并报告 `mcp_state_lost`。此时不会自动重开目标或重放有副作用的调用，需要新建 context。

页面刷新、切换 Chat/Agent 和 subscriber 断开不等于 Stop 或删除。明确删除、inactive TTL 回收和后端 shutdown 才按原生命周期关闭对应连接。

运行时不把任意 MCP 内部操作自动限制在内置文件工具 roots 中。登记的服务器是管理员信任的代码；需要文件系统或网络隔离时，应另行部署 OS 沙箱。进程清理覆盖 owned group 和继承私有 ownership token 的独立后代，不使用进程名称猜测所有权。

## 排障

| 现象 | 检查 |
|---|---|
| 设置显示 unavailable | 安装入口、cwd、受控 PATH/环境、启动超时、schema/帧大小错误；修复后重启后端 |
| 可选择 REA，但某工具失败 | 同一连接的 binary_session availability、所选 provider 和真实错误诊断 |
| tool_catalog_changed | 刷新配置；旧已锁定 context 不能换成另一份工具目录 |
| mcp_capability_denied | profile 是否选择该服务器、是否在正确的已接纳 context/run 调用 |
| mcp_state_lost | 连接已退出，原内存 Evidence/目标不再可继续；新建 context |
| 结果或目录超过大小限制 | 明确配置预算或服务器支持的 advertisement；不要静默删工具/裁历史 |
| 一次输出两个同服务器调用被拒绝 | 这是 MVP 的显式限制，要求模型等待 observation 后在后续 turn 调用 |

本版本不把 MCP 图片/音频自动接入模型媒体链路，遇到不支持的内容会明确失败；不自动读取 resource link。工具 schema、消息、结果和权限的完整契约见对应 SPEC。
