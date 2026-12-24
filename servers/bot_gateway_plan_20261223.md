# bot 合并与统一 AI 网关：可行性分析和开发规划

> 日期：2026-12-23　状态：**已确认，按阶段 0–5 开发中**（进度见第 6 节）
>
> 目标：
> 1. `ai-bot` 和 `mac_bot` 合并，让 Ubuntu 也能运行 bot：参与对话、调用 AI、执行本机操作，并统一做安全控制；
> 2. `model-gateway` 成为所有 AI / agent 调用的唯一入口（本地模型、本地 agent、第三方 API），提供规范统一的 API。

## 1. 结论

**两件事都可行，建议做。** 不需要更换 Matrix、LiveKit 或 Ollama，App 也基本不用改。

| 项目 | 结论 | 主要难点 |
|---|---|---|
| 合并 bot | 可行，难度中等 | macOS 专用代码要拆成平台模块；迁移时不能影响正在使用的 @mac |
| Ubuntu 执行本机操作 | 可行，**风险最高** | 这台机器存放全部密钥和数据，当前用户又在 `docker` 组（等同 root） |
| 网关统一模型调用 | 可行，难度低到中等 | 各家 API 的工具调用、流式格式不同，需要转换 |
| 网关统一 agent 调用 | 可行，难度中等 | agent 有会话、工具事件和人工确认，不能当成普通模型接口 |

三个关键决定：

1. **合并代码，不合并进程和权限。** 一套代码按配置运行多个实例。只聊天的 @qwen、@claude 仍在容器里，没有任何本机操作能力。
2. **网关负责“调用 AI”，bot 负责“是否允许执行”。** 确认操作只在执行操作的那台机器上判断，网关无权批准。
3. **先修安全问题，再开放 Ubuntu。** 见第 3 节，其中有两项会让 Ubuntu 直接暴露。

## 2. 现状

### 2.1 两个 bot 的重复与差异

| 部分 | ai-bot | mac_bot | 合并方式 |
|---|---|---|---|
| Matrix 登录、收发、同步 | 有 | 有，几乎相同 | 合并为一份 |
| 私聊 / 群聊 / @ 判断 | 有 | 有，几乎相同 | 合并为一份 |
| 流式回复 | 有 | 没有 | 保留，所有实例可用 |
| 对话历史 | 普通聊天 | 含工具记录，并过滤可能编造的回答 | 保留两种策略，按是否启用工具选择 |
| 账号限制、操作确认 | 没有 | 有 | 移到公共安全模块 |
| 本机工具 | 没有 | macOS 专用 | 拆成公共、macOS、Linux 三部分 |
| ZeroClaw、Claude Code | 没有 | 有 | 移到公共 agent 模块，Ubuntu 也能用 |
| 优雅退出 | 没有 | 有 | 所有实例可用 |

`voice-agent/agent.py` 和 `mac_bot/voice_agent.py` 的语音流程也大量重复，适合在后期一并合并。

Ubuntu 上已经装有 `zeroclaw`、`claude` 和 `tmux`，不需要另找替代品。

### 2.2 目前的 AI 调用

| 调用方 | 调用对象 | 是否经过网关 |
|---|---|---|
| mac_bot 文字、语音、截图描述 | Ollama、speech | 是 |
| Mac 上的 ZeroClaw | Ollama | 是 |
| qwen-bot | Ollama | **否，直连** |
| claude-bot | Anthropic API | **否，直连外网** |
| voice-agent | Ollama、speech | **否，直连** |
| duplex-agent | speech、omni（WebSocket） | **否，直连** |
| 端到端测试脚本 | speech | **否，直连** |
| mac_bot | ZeroClaw（ACP 协议）、Claude Code（tmux） | **否，本机直连** |

现在的网关只是 nginx 转发：所有调用方共用一个令牌，没有按调用方授权、用量记录、排队和格式转换，也不支持第三方 API 和 agent。

App 内的语音识别和语音合成在手机端运行，不属于服务端调用，不纳入本次范围。

## 3. 必须先处理的安全问题

以下问题来自代码、配置和文档检查，合并后会从一台测试机扩大到存放全部数据的服务器。

| # | 问题 | 依据 | 处理 |
|---|---|---|---|
| S1 | **账号密码可从 APK 提取。** bot 听 `@test` 的，默认打包会内置它的密码；README 记载服务器可从公网 IPv6 访问。拿到 APK 的人就可能指挥 bot | Mac 上 `ALLOWED_USERS=@test:synneu.io`；`build-apk.sh` 注释；README“端口”一节 | **未消除，已接受**：决定继续使用 `@test`，靠 APK 不外传来控制 |
| S2 | **“只读命令”检查可以绕过。** 以下命令会被判为安全、直接执行：`env rm -rf …`、`git branch -D main`、`git diff --output=…`、`sysctl -w …`、`rg --pre 脚本`、`sort --output=…` | 用现有 `shell_is_safe()` 实测，只做判断，未执行命令 | 去掉 `env` 等能启动其他程序的命令，按参数白名单判断，补测试 |
| S3 | **读取密钥不需要确认。** `cat ~/.ssh/id_ed25519`、`cat servers/.env`、`printenv` 都被判为安全，内容会进入聊天和模型 | 同上 | 敏感路径直接拒绝；bot 使用读不到这些文件的系统用户 |
| S4 | **当前用户等同 root。** `mil2er` 在 `docker` 组和 `sudo` 组 | `id` 的输出 | Ubuntu bot 使用专用用户，不加入这两个组 |
| S5 | **允许的账号为空时，任何人都能操作**，只有一条日志警告 | `matrix_bot.py`、`voice_agent.py` | 启用本机工具但没有设置账号时，拒绝启动 |
| S6 | **网关监听所有 IPv6 地址，只靠一个共用令牌，且为明文 HTTP。** 接入付费 API 后，令牌泄漏会直接产生费用 | `default.conf.template`；50004 在路由器放行范围内 | 防火墙只允许局域网访问 50004；每个调用方使用独立令牌和额度 |

说明：Mac 目前由 ZeroClaw 判断风险，S2、S3 的检查在 `BRAIN=local` 时才起作用。但 Ubuntu 若沿用这份代码就会直接受影响。
Mac mini 是专用测试机，按已有决定不额外加固；以上收紧措施主要针对 Ubuntu。

## 4. 目标架构

```
 手机 App ── Matrix / LiveKit
                 │
   ┌─────────────┼──────────────────┬──────────────────┐
   ▼             ▼                  ▼                  ▼
 @qwen @claude  @voice            @ubuntu             @mac
 只聊天，容器    只语音，容器       Ubuntu 本机         Mac mini 本机
 无本机工具      无本机工具         systemd，专用用户    launchd
   │             │                  │ 安全策略+确认     │ 安全策略+确认
   └─────────────┴────────┬─────────┴──────────────────┘
                          ▼  统一 API，每个调用方独立令牌
                 ┌──────────────────┐
                 │  model-gateway   │ 鉴权 · 路由 · 格式转换 · 额度 · 排队 · 记录
                 └──┬─────┬─────┬───┘
          ┌─────────┘     │     └──────────────┐
      本地模型         第三方 API            agent
   Ollama · speech    Anthropic 等      各主机上的 ZeroClaw /
      · omni          （密钥只在网关）    Claude Code（主机主动连接网关）
```

### 4.1 合并后的 bot

目录改为 `servers/bot/`：

```
servers/bot/
├── main.py              入口，读取实例配置
├── core/                Matrix 收发、对话历史、流式回复、网关客户端
├── policy/              允许的账号、风险分级、确认、审计日志
├── tools/
│   ├── common.py        终端命令、文件、系统状态
│   ├── macos.py         应用、AppleScript、截图、音量、通知、显示器
│   └── linux.py         systemd 状态、日志、容器状态
├── agents/              ZeroClaw、Claude Code
├── voice/               语音端（后期合并）
├── profiles/            qwen / claude / ubuntu / mac 实例配置
└── deploy/              Dockerfile、systemd、launchd 安装脚本
```

一个实例由配置决定能力，例如：

```yaml
# profiles/ubuntu.yaml
user: "@ubuntu:synneu.io"
allowed_users: ["@<你的账号>:synneu.io"]
model: chat-default
tools: [shell, system_status, service_status, logs]
confirm: risky
agents: [zeroclaw]
```

`tools` 不写就是没有本机能力。@qwen 和 @claude 的容器镜像也不包含 `tools/` 和 `agents/`，即使配置写错也无法操作主机。

### 4.2 Ubuntu 的权限控制

不能只靠程序判断命令是否危险，要让操作系统限制它实际能做什么：

| 层 | 措施 |
|---|---|
| 身份 | 只接受 `allowed_users` 里的账号（`@test`）；其他人的消息和邀请一律忽略 |
| 系统用户 | 专用用户 `synneu-bot`，不在 `docker`、`sudo` 组，读不到 `servers/.env`、`data/` 和你的主目录 |
| systemd 限制 | 系统目录只读，只能写自己的工作目录，禁止提升权限 |
| 需要特权的操作 | 每项操作写成固定脚本（如“重启 speech”），只授权这些脚本，不开放通用 `sudo` 或 `docker` |
| 确认 | 只读操作直接执行，其余由你确认；高风险操作只接受文字确认，不接受语音 |
| 审计 | 谁、何时、执行什么、是否确认、结果如何，写入独立日志 |

代价：bot 默认不能改你主目录里的项目。需要时，可以给指定目录单独授权，或让它在自己的 clone 里工作。

### 4.3 统一 API

**模型接口**沿用行业通用格式，现有代码大多只需改地址和令牌：

| 接口 | 用途 |
|---|---|
| `GET /v1/models` | 列出当前令牌可用的模型和 agent，标明能力 |
| `POST /v1/chat/completions` | **默认接口**，OpenAI 格式：聊天、工具调用、图片、流式 |
| `POST /v1/messages` | Anthropic 原生格式，需要提示缓存等 Claude 专有功能时使用 |
| `POST /v1/embeddings` | 向量 |
| `POST /v1/audio/transcriptions`、`/v1/audio/speech` | 语音识别、合成 |
| `WS /v1/duplex` | 真全双工语音（最后阶段） |

网关内部用 Anthropic 原生 Messages API 调用 Claude，不用它的 OpenAI 兼容层：Anthropic 文档说明该兼容层主要用于测试和比较，多数情况下不适合长期生产使用。

**agent 接口**单独设计。agent 有会话、会执行工具、会停下来等确认，放进聊天接口会丢失这些信息：

| 接口 | 用途 |
|---|---|
| `GET /v1/agents` | 列出 agent、所在主机和在线状态 |
| `POST /v1/agents/{id}/sessions` | 新建会话 |
| `POST /v1/sessions/{sid}/turns` | 发送一轮请求，流式返回事件 |
| `POST /v1/sessions/{sid}/cancel` | 中断 |
| `DELETE /v1/sessions/{sid}` | 关闭 |

事件统一为：`text.delta`、`tool.started`、`tool.finished`、`permission.pending`、`permission.resolved`、`done`、`error`。语义参照 ZeroClaw 已在使用的 ACP 协议，便于以后接入其他 agent。

**接口里故意没有“批准”操作。** 确认请求由执行操作的那台主机直接发到你的聊天里，也由它判断你的回复。这样即使网关被攻破，也不能替你批准。

其他约定：

- **逻辑模型名**：bot 只写 `chat-default`、`vision`、`stt`、`tts` 等，由网关映射到实际模型，换模型不改 bot。
- **不自动从本地切到外部**：本地模型出错时直接报错，除非某个模型名明确配置了外部备用，避免聊天内容意外发往第三方。
- **记录**：默认只记调用方、模型、用量、耗时和状态，不记聊天内容。
- **优先级**：只有一块 GPU，实时语音优先于文字聊天和后台任务。

### 4.4 Claude 的两种使用方式

| 方式 | 用途 | 限制 |
|---|---|---|
| Anthropic API 密钥 | @claude 和所有普通模型调用 | 按量付费；目前 `ANTHROPIC_API_KEY` 为空，需你提供 |
| 你的 Claude Code 订阅 | 只作为 agent，在主机上运行官方 `claude` 程序 | **仅限你本人**；网关不保存订阅令牌，也不把它包装成 `/v1/chat/completions` 模型 |

Anthropic 的条款不允许第三方通过用户的订阅凭据转发请求，所以两者必须分开。以后若有其他人使用，要先改用 API 密钥。

## 5. 网关的技术选型

| 方案 | 优点 | 缺点 |
|---|---|---|
| **自写 FastAPI 服务（推荐）** | 与 `rtc-auth`、`speech` 技术栈一致；依赖少；能按 4.3 实现 agent 接口 | 格式转换要自己维护 |
| LiteLLM | 支持 100 多家供应商，自带令牌、额度和 A2A agent 网关 | 令牌和额度功能依赖 Postgres；**2026 年 3 月和 10 月两次报告 PyPI 发布包被植入窃密代码**，而网关正好集中保存所有密钥；仍要自己处理确认流程 |
| 继续用 nginx | 改动最小 | 做不了格式转换、额度和 agent 会话 |

推荐自写，因为首批只需接 Ollama、speech 和 Anthropic。多数第三方供应商提供 OpenAI 兼容接口，加一段配置即可。若以后要接大量格式各异的供应商，再考虑把 LiteLLM 放在网关后面。

## 6. 开发规划

每个阶段都能单独上线和回退。

**进度**

- [x] **阶段 0**（2026-12-23）：命令判断改为按参数白名单（`shell_policy.py`，含单元测试），密钥文件直接拒绝；`ALLOWED_USERS` 为空拒绝启动；
  网关只监听本机和局域网 IPv4；**取消 `@test` 的服务器管理员身份**（检查时发现它能调用管理接口、重置任何账号的密码）。
  另外修复：取消非终端类操作后仍显示执行记录；语音经 ZeroClaw 时模型只说不做；`create-users.sh` 在容器内用错端口。
- [x] **阶段 1**（2026-12-23）：`model-gateway` 由 nginx 换成 FastAPI 服务；qwen-bot、claude-bot、voice-agent、duplex-agent、mac_bot 的
  模型调用全部经过它，各用各的令牌。实测网关开销：LLM 约 1 ms、识别约 2 ms、合成约 2 ms；标准语音开口延迟 1.68 s（改造前 1.58–1.66 s）。
  **Claude 只用模拟服务测试过**：还没有 `ANTHROPIC_API_KEY`，填好后需要实际验证一次。omni 的 WebSocket 在阶段 5 接入。
- [x] **阶段 2**（2026-12-23）：`ai-bot/` 和 `mac_bot/` 合并为 `bot/`，旧目录已删除。@qwen、@mac（文字、语音、确认 / 取消 / 停、Claude Code 转发）
  实测通过。只聊天的镜像里不含操作本机的代码。@claude 用同一份代码，因为没有 API 密钥，没有实际启动过。
- [x] **阶段 3**（2026-12-23）：@ubuntu 的代码、沙箱、固定操作、审计和安装脚本完成，并在一次性 systemd 容器里用真实安装脚本验收：
  能查状态、经确认执行和重启；读不到 `.env`、`data/` 和自己的密钥；docker、sudo、改程序、启停其他服务都被拒绝；其他账号被拒绝。
  **在服务器上安装需要 sudo，要由你运行** `sudo ./bot/deploy/install-ubuntu.sh`（容器测试里 docker 是模拟的，真正重启容器要在安装后验证）。
- [x] **阶段 4**（2026-12-23）：`/v1/agents` 和主机端连接器完成，`mac.zeroclaw`、`mac.claude`、`ubuntu.local` 用同一套接口实测通过
  （批准、拒绝、中断；任务执行中重启网关后结果完整）。确认只在主机的聊天里进行，带编号。
  发现 ZeroClaw 的确认请求会截断约 100 字以上的命令，协议里拿不到全文，已在提示里注明。
- [x] **阶段 5**（2026-12-23）：两份语音代码合并为 `bot/voice/`，`voice-agent/` 已删除（compose 服务名不变）；@ubuntu 可以接听 `@test` 的通话，
  通话端用单独的系统用户 `synneu-voice`，文字端读不到 LiveKit 密钥；omni 只经网关 `WS /v1/duplex` 访问。
  标准语音、@mac 语音、@ubuntu 语音、真全双工实测通过。测试中发现本地 9B 模型会不查就编造磁盘数据，已加检查，但语音里可能先念出再更正。

| 阶段 | 内容 | 验收标准 |
|---|---|---|
| **0 安全修复** | 修复 S2、S3、S5；50004 限局域网 | 第 3 节列出的绕过命令全部需要确认或被拒绝；没有设置账号时拒绝启动 |
| **1 网关：模型** | 用新服务替换 nginx，仍用 50004；实现模型接口、独立令牌、额度、记录、优先级；接入 Ollama、speech、Anthropic；迁移 qwen-bot、claude-bot、voice-agent、duplex-agent 的语音转写 | 现有端到端测试通过；除网关外没有服务直连 Ollama、speech 或外部 API；语音延迟增加不超过 50 ms |
| **2 合并 bot** | 建立 `servers/bot/`；先迁 @qwen、@claude，再迁 @mac；旧目录保留到验收完成 | @qwen 流式回复正常；@mac 的执行、确认、取消、中断、Claude Code 转发都正常 |
| **3 Ubuntu 实例** | 创建 `@ubuntu` 账号、专用用户、systemd 服务、Linux 工具、审计日志 | 能查状态、经确认执行操作；读不到 `.env` 和 `data/`；其他账号不能操作 |
| **4 网关：agent** | 实现 agent 接口；各主机的 bot 主动连接网关并登记本机 agent；接入 ZeroClaw 和 Claude Code | Ubuntu 和 Mac 用同一接口；断线能恢复；网关无法批准操作 |
| **5 语音合并** | 两份语音代码合并进 bot；omni 接入 `/v1/duplex` | 标准语音、@mac 语音、真全双工测试全部通过 |

**顺序理由：** 先做网关，合并后的 bot 就只需对接一种接口；Ubuntu 放在合并之后，可以直接使用已经验证过的安全模块。

**工作量：** 若由 Claude Code 开发，估计编写、构建和自动测试合计约 1–3 小时，阶段 2 和 4 占比最大。不含等你确认、Mac 上点击系统授权和手机真机测试的时间。这是粗略估计，主要不确定因素是联调。

**建议的第一批范围：阶段 0–3。** 完成后 Ubuntu 就能参与对话并执行操作，模型调用也已统一。阶段 4、5 可视使用情况再做。

## 7. 主要风险

| 风险 | 应对 |
|---|---|
| 提示注入：网页、文件或日志里的文字诱导模型执行命令 | 由程序而非模型判断确认；系统用户权限受限；敏感文件不可读 |
| 网关故障导致所有 AI 不可用 | 健康检查、自动重启；保留 nginx 配置用于回退 |
| 迁移影响 @mac | 先在 Ubuntu 上测试，再部署到 Mac；旧版本保留，可直接切回 |
| macOS 权限失效 | 程序路径变化后，“本地网络”等权限可能要重新授权，需要你在 Mac 前操作 |
| 小模型谎报执行结果 | 保留现有的谎报检测和历史过滤，不因合并而简化 |
| 外部 API 费用失控 | 每个令牌设每日额度，默认不允许使用付费模型 |

## 8. 需要你决定的事项

| # | 问题 | 建议 |
|---|---|---|
| 1 | Ubuntu bot 用什么权限运行？ | 专用低权限用户，特权操作逐项授权 |
| 2 | Ubuntu bot 听哪个账号的？ | 用 `@test`（2026-12-23 决定，不另建账号） |
| 3 | 网关自写还是用 LiteLLM？ | 自写 |
| 4 | 第一批做到哪里？ | 阶段 0–3 |
| 5 | 首批接入哪些第三方 API？ | 先接 Anthropic；Mac 的 ZeroClaw 配置里提到的 Kimi 可作为第二个 |

## 参考资料

- [Anthropic：OpenAI SDK 兼容层的适用范围](https://platform.claude.com/docs/en/cli-sdks-libraries/libraries/openai-sdk)
- [Claude Code：法律与合规](https://code.claude.com/docs/en/legal-and-compliance)
- [LiteLLM：A2A agent 网关](https://docs.litellm.ai/docs/a2a)
- LiteLLM 供应链事件：[2026 年 3 月（Snyk）](https://snyk.io/articles/poisoned-security-scanner-backdooring-litellm)、[2026 年 10 月（BleepingComputer）](https://bleepingcomputer.com/news/security/litellm-release-pipeline-hacked-to-distribute-info-stealer-malware)
- [ACP：远程传输提案](https://agentclientprotocol.com/rfds/streamable-http-websocket-transport)
