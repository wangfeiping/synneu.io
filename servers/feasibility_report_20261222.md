# 人 ↔ AI 私有通信网络：可行性研究报告

> 日期：2026-12-22
> 范围：**单人 + 单 AI**。先验证两件事：(1) 私有文字社交通信，AI 用自己的账号；(2) 全双工流式语音通话，AI 也用自己的账号。
> 约束：只用开源项目，Docker 本地部署。多人多 AI 群组和语音会议是最终目标，这次只验证架构能不能走到那一步，不评估性能。
>
> **实施状态（2026-12-22）**：P1 文字和 P2 语音已经实现并通过端到端测试，部署方式和实测数据见 [README.md](./README.md)。和本报告的差异：
> - 第一阶段不配 HTTPS，先做 Android；
> - 令牌服务用自写的 `rtc-auth` 代替 `lk-jwt-service`（后者依赖联邦 API 校验身份）；
> - STT/TTS 先用 sherpa-onnx 在 CPU 上跑 SenseVoice + Kokoro，延迟已经够用，绕开了 gfx1151 上 ROCm 的兼容性风险。

---

## 0. 结论

| 目标 | 能否本地实现 | 推荐方案 | 风险 |
|---|---|---|---|
| 私有文字通信 + AI 独立账号 | **能，技术成熟** | Matrix 协议：Synapse（或 Tuwunel）homeserver + Element / Element X / FluffyChat 客户端 + AI bot 账号 | 低 |
| 流式语音（可打断、双向同时收发） | **能** | LiveKit Server（WebRTC SFU）+ LiveKit Agents（VAD → STT → LLM → TTS 级联），AI 作为独立参与者入房 | 中：gfx1151 上 ROCm/PyTorch 的兼容性 |
| 原生全双工语音模型（端到端 speech-to-speech） | **能试，不建议做第一阶段主线** | Fun-Audio-Chat-Duplex、MiniCPM-o 4.5、NemotronLabs VoiceChat 等 | 高：中文支持、ROCm 兼容性、许可证都还没核实 |
| 后续：多人多 AI 群组 + 语音会议 | **架构上能走通** | Matrix 房间 = 群组；MatrixRTC（Element Call）的媒体后端就是 LiveKit，跟上面语音方案用同一个 LiveKit | 中高：AI 加入 Element Call 需要实现 MatrixRTC 信令和 E2EE 密钥交换 |

**一句话：**用 **Matrix 统一账号和文字**，用 **LiveKit 统一实时媒体**。两者在 Element Call / MatrixRTC 里本来就是一套组合，所以从单人单 AI 扩展到多人多 AI 会议，不用换技术栈。

"全双工"分两层，要区分开：

- **传输层全双工**：双方同时收发音频，用户随时可以插话打断 AI。这一层 WebRTC + LiveKit Agents 现在就能做到，属于工程实现。
- **模型层全双工**：模型一边听一边说，能自然地附和（"嗯""对"）、抢话。这一层要用端到端的双工语音模型，仍在研究阶段，放到第二阶段做实验。

---

## 1. 现有资源盘点

### 1.1 本服务器（实测）

| 项 | 值 | 对方案的影响 |
|---|---|---|
| CPU | AMD Ryzen AI MAX+ 395，32 线程 | 跑所有 Docker 服务足够 |
| GPU | Radeon 8060S（Strix Halo，**gfx1151**），`/dev/kfd`、`/dev/dri/renderD128` 可用 | 可以给容器直通 GPU |
| 内存 | 统一内存，OS 可见 107 GB | 可同时常驻 LLM、STT、TTS |
| ROCm | `/opt/rocm-6.4.2` | **注意**：社区反馈 gfx1151 上 ROCm 6.x 的 PyTorch 官方 wheel 经常退回 CPU 或挂死，语音模型建议用 ROCm 7.x / TheRock 镜像 |
| Ollama | 已装，已有 qwen3.5:9b / 35b / 122b、gemma4、deepseek-r1 等 | 本地 LLM 现成可用 |
| 磁盘 | `/` 只剩 46 GB；`/home` 还有 227 GB | **Docker 数据和模型目录要放到 `/home`** |
| 网络 | 局域网 192.168.3.7（Wi-Fi） | 手机在外网时要组网，见第 5 节 |
| Docker | 29.10.2 | 满足要求 |
| 已有项目 | `/opt/livetalking` | 之前尝试过数字人或实时对话，模型可以复用 |

### 1.2 其他设备的角色

| 设备 | 角色 |
|---|---|
| max395（本机） | 主服务器：Matrix、LiveKit、AI Agent、STT/TTS/LLM 推理 |
| Mac mini M6 | ① 客户端（Element 桌面版）；② **备用推理节点**：如果 ROCm 上某个语音模型跑不起来，可以用 MLX 在 Mac 上跑 STT/TTS，通过 HTTP 提供给 Agent 调用 |
| 两台笔记本 | 客户端（Element 桌面版或浏览器）、开发机 |
| iPhone | 客户端：Element X / FluffyChat，语音用 LiveKit 客户端或自研 Flutter App |
| 安卓手机 | 客户端，同上；推送可以完全自托管（UnifiedPush） |

---

## 2. 文字通信部分：私有社交网络

### 2.1 候选方案对比

| 方案 | AI/bot 账号 | 全平台客户端 | E2EE | 往群组语音会议扩展 | 结论 |
|---|---|---|---|---|---|
| **Matrix**（Synapse / Tuwunel） | bot 就是普通用户，SDK 很多 | iOS/Android/Mac/Win/Linux/Web 都有成熟客户端 | 支持 | **MatrixRTC 底层就是 LiveKit** | **推荐** |
| XMPP（Prosody/ejabberd） | 支持 | 客户端质量参差，iOS 弱 | OMEMO | Jingle 群组通话生态弱 | 不推荐 |
| Mattermost / Rocket.Chat | 支持 | 有 | 基本没有 | 通话能力弱或要付费 | 偏企业办公 |
| Zulip | 支持 | 有 | 无 | 没有原生音视频 | 不适合 |

### 2.2 Homeserver 选择

| | Synapse + PostgreSQL | Tuwunel（Rust，conduwuit 的后继） |
|---|---|---|
| 成熟度 | 官方参考实现，兼容性最好，文档最全 | 较新，社区维护，谱系比较乱（Conduit → conduwuit → Tuwunel / Continuwuity） |
| 资源 | 1–2 GB 内存，两个容器 | 约 100–200 MB，一个容器，内置 RocksDB |
| MatrixRTC | 支持 | 有官方 MatrixRTC 配置文档 |
| 建议 | **主选**：出问题最容易查到答案 | 备选：想要极简部署时用 |

> 注意：2026-07 Synapse 发布过一批高危安全公告，部署时要固定一个最新版本的镜像 tag。

### 2.3 客户端

- **Element X**（iOS/Android）：新一代客户端，内置 Element Call，需要 homeserver 支持 Simplified Sliding Sync（Synapse 新版本原生支持）。**新版本是否强制要求 Matrix Authentication Service（MAS，OIDC 登录）需要在 PoC 时确认**；如果要求，就多部署一个 MAS 容器。
- **Element Web / Desktop**：Mac 和笔记本用，可以自托管 Web 版。
- **FluffyChat**：Flutter 写的，跨平台，对密码登录很友好；**以后想把聊天功能并进 synneu.io 的 Flutter App 时，可以参考它的实现或直接用 `matrix` Dart SDK**。

### 2.4 AI 的独立账号：怎么让 AI（包括我）加入

在 Matrix 里，AI 账号就是一个普通用户，比如 `@claude:synneu.lan`、`@qwen:synneu.lan`。它用 access token 登录，监听房间消息，再把回复发回去。实现路线有三条：

| 路线 | 做法 | 推理在哪里 | 说明 |
|---|---|---|---|
| A. 现成 bot | **baibot**（Rust，etke.cc 出品，支持 OpenAI 兼容 API / Ollama / Anthropic 等，同一房间可以混用多个模型） | 本地 Ollama（全本地）或云端 API | 最快，半天就能跑通 |
| B. 自写 bridge | Python `matrix-nio` 或 `mautrix`，接 Ollama / OpenAI 兼容 API | 随意 | 可控，方便以后接工具调用、记忆、群组策略 |
| C. 接入 Claude | 自写 bridge，后端调用 Anthropic API，或调用本机的 Claude Code 无头模式 / Claude Agent SDK | **云端**（Anthropic） | 账号、消息存储、客户端都在本地，**但发给 Claude 的消息内容会出网**。如果用 Claude Code / Agent SDK 当后端，AI 可以直接操作本服务器（读写文件、跑命令），能力很强，但要严格限制工作目录和权限 |

**建议**：先用 A（baibot + 本地 qwen3.5）验证"AI 有独立账号、在私有网络里聊天"；再用 C 让 Claude 以 `@claude` 的身份加入。两个 AI 账号可以在同一个房间里，这也是多 AI 群组的雏形。
如果 OpenClaw（见 `docs/dev_plan_20260404.md`）已经有 Matrix 渠道，可以直接复用成 AI 账号的网关，这一点待确认。

### 2.5 加密和 bot

- Bot 在加密房间里收发消息需要支持 E2EE（matrix-nio 和 mautrix 都支持；baibot 支持）。
- 第一阶段可以让 AI 的房间**不开 E2EE**：服务器本来就是自己的，链路加密靠 TLS 和 VPN，可以先绕开 bot 的密钥管理问题。

---

## 3. 语音部分：全双工流式语音通话

### 3.1 推荐架构（第一阶段：级联式）

```
 iPhone / Android / Mac / 浏览器
        │  WebRTC（Opus，双向同时收发）
        ▼
 ┌──────────────────────┐
 │  LiveKit Server (SFU) │  ← 内置 TURN；Redis 可选
 └──────────┬───────────┘
            │  AI 以独立参与者身份加入房间（identity = voice-ai）
            ▼
 ┌────────────────────────────────────────────────────────┐
 │ LiveKit Agents Worker（Python）                          │
 │  Silero VAD + 轮次检测模型（判断用户说完没有、处理打断） │
 │   → STT：SenseVoice / FunASR 流式 / whisper（ROCm）      │
 │   → LLM：Ollama（qwen3.5，OpenAI 兼容接口，流式输出）    │
 │   → TTS：CosyVoice 2/3（流式，首包约 150 ms）/ Kokoro    │
 │  打断：用户一开口，立刻停止 TTS 播放并截断 LLM 输出      │
 └────────────────────────────────────────────────────────┘
```

**为什么选 LiveKit：**
- 开源（Apache-2.0），Docker 一键部署，有 iOS/Android/Flutter/Web SDK，**Flutter 的 `livekit_client` 可以直接集成进 synneu.io**。
- LiveKit Agents 是现成的语音 Agent 框架，打断（barge-in）、VAD、轮次检测、流式管线都已实现，STT/LLM/TTS 可以换成本地服务（社区已有用 Parakeet/Whisper + vLLM/llama.cpp + Kokoro 的全本地示例）。
- **Element Call / MatrixRTC 的媒体后端就是 LiveKit**，以后做群组语音会议时用同一个 LiveKit 实例。

**备选框架：** Pipecat（同样是开源的流式语音 Agent 框架，传输层可以接 WebRTC 或 WebSocket）。如果 LiveKit Agents 的本地插件不好用，可以换成 Pipecat，但它和 Matrix 生态的契合度不如 LiveKit。

### 3.2 语音 AI 的独立账号

- LiveKit 的身份是 JWT 里的 `identity`。语音 AI 用自己的 identity（比如 `voice-ai`）加入房间。
- **统一账号**：部署 Element 官方的 `lk-jwt-service`（MatrixRTC Authorization Service），它把 Matrix OpenID token 换成 LiveKit JWT。这样语音 AI 的身份就是一个 Matrix 账号（比如 `@voice:synneu.lan`），**文字和语音共用一套账号体系**。
- 第一阶段也可以先用 LiveKit 自带的 API key/secret 直接签发 token，跑通以后再接 Matrix。

### 3.3 中文模型选型（本地）

| 环节 | 首选 | 备选 | gfx1151 上的情况 |
|---|---|---|---|
| VAD | Silero VAD | — | CPU 就够 |
| STT | SenseVoice-Small / Paraformer 流式（FunASR） | whisper.cpp（ROCm 7.2 HIP 版社区实测约 22 倍实时）、faster-whisper | whisper.cpp 已验证可用；SenseVoice/FunASR 走 PyTorch，**需要实测** |
| LLM | Ollama qwen3.5:9b（首 token 快），追求质量用 35b | gemma4、云端 Claude | Ollama 已在本机跑通 |
| TTS | CosyVoice 2/3（中文最好，双向流式，首包约 150 ms） | Kokoro（轻量，中文音色较少）、Index-TTS | PyTorch on ROCm，**需要实测**；跑不起来就放到 Mac mini（MLX）或 CPU |

**延迟估算（用户说完 → 听到 AI 第一个音节）：**
轮次判定 200–400 ms + STT 收尾 100–300 ms + LLM 首 token 100–300 ms + TTS 首包 150–300 ms ≈ **0.6–1.3 s**。和主流语音助手体验相当，可以接受。

### 3.4 第二阶段：原生全双工模型（实验）

| 模型 | 特点 | 隐患 |
|---|---|---|
| Fun-Audio-Chat-Duplex（阿里通义，8B） | 中文友好，开源权重和推理代码 | 许可证、ROCm 兼容性待查 |
| MiniCPM-o 4.5 | 全双工、多模态 | 权重和本地部署方式待查 |
| NemotronLabs VoiceChat（NVIDIA，11B） | 开放权重，支持对话中调用工具 | 可能偏 CUDA，中文能力未知 |
| BayLing-Duplex | 基于 GLM-4-Voice | CC BY-NC-ND，非商用 |
| Moshi（Kyutai） | 最早的开源全双工模型 | 只支持英语和法语，**不适合中文** |

接入方式：在 LiveKit 房间里用一个自定义 Agent，直接把音频帧送进双工模型、把输出音频帧发回房间。**传输层和账号体系不变**，只替换 Agent 内部，所以第一阶段的工作不会白做。

---

## 4. 后续扩展：多人多 AI 群组和语音会议（架构验证）

- **文字群组**：Matrix 房间，多个人类账号加多个 AI bot 账号。要设计"什么时候哪个 AI 发言"的策略（比如被 @ 才回复），这是 bot 层的逻辑。
- **语音会议**：Element Call（MatrixRTC）在 Matrix 房间里发起，媒体走同一个 LiveKit。
- **难点（要提前验证）**：让 AI 语音 Agent 加入 **Element Call** 的会议，需要它：
  1. 在 Matrix 房间里发布 MatrixRTC 成员状态事件（`m.rtc.member` / `org.matrix.msc3401.call.member`）；
  2. 通过 lk-jwt-service 拿到 LiveKit token；
  3. **处理 Element Call 的逐参与者媒体 E2EE 密钥交换**，否则听不到别人、别人也听不到它。

  目前没找到现成的开源实现，属于自研工作量（中等）。**降级方案**：AI 会议房间关闭媒体 E2EE，或者在自己的 App 里直接用 LiveKit 房间开多人会议，不走 Element Call。

---

## 5. 网络、域名、证书（实际部署最容易卡住的地方）

1. **外网访问**：推荐 **Headscale**（自托管 Tailscale 控制面，Docker 部署）。官方 Tailscale iOS/Android/macOS 客户端都能连自建 Headscale。所有设备组成私有网络，服务不暴露到公网。
   - 也可以直接用 WireGuard，或者先用 Tailscale 官方免费版过渡。
2. **TLS 证书**：iOS（ATS）、WebRTC、Element X 基本都要求有效的 HTTPS 证书。建议买一个自己的域名，用 **Caddy + DNS-01 签发 Let's Encrypt 证书**，DNS 记录指向内网或 tailnet IP。这样不用开放公网端口，也能拿到浏览器和手机都信任的证书。自签 CA 在 iOS 上需要手动安装描述文件，不推荐。
3. **WebRTC 端口**：LiveKit 需要 7880（信令，经 Caddy 反代成 wss）、7881/TCP、一段 UDP（比如 50000–60000），加上内置 TURN（443/TLS 或 3478/UDP）。在 tailnet 内部 UDP 直连最简单。
4. **推送通知（隐私取舍）**：
   - **iOS**：官方 Element 或 Element X 的推送要经过 Element 的推送网关和 APNs（E2EE 房间只泄露事件 ID 这类元数据，不泄露内容）。要完全自控，就得自己编译 App 并配置 APNs 证书和自建 Sygnal。第一阶段**接受官方推送**，或者手机在 tailnet 内只用前台同步。
   - **Android**：可以用 **UnifiedPush + 自建 ntfy** 做到完全自托管推送（FluffyChat 支持）。
5. **联邦**：关闭 federation，只做私有网络。

---

## 6. 部署规划（Docker Compose）

建议的目录结构（所有数据卷放在 `/home` 分区）：

```
servers/
├── feasibility_report_20261222.md     # 本报告
├── matrix/          # synapse + postgres（或 tuwunel）、element-web、lk-jwt-service、（可选）MAS
├── livekit/         # livekit-server（+ redis）、配置文件 livekit.yaml
├── voice-agent/     # LiveKit Agents worker 的 Dockerfile 和代码
├── speech/          # STT / TTS 推理服务（ROCm 镜像，挂载 /dev/kfd 和 /dev/dri）
├── bots/            # baibot 配置 / 自写的 Matrix bridge（qwen、claude）
├── proxy/           # caddy（TLS + .well-known/matrix/*）
└── vpn/             # headscale（可选）
```

服务清单：

| 服务 | 镜像（以部署时的最新稳定 tag 为准） | 端口 |
|---|---|---|
| caddy | `caddy`（需要 DNS 插件的构建） | 443 |
| synapse + postgres | `matrixdotorg/synapse`、`postgres` | 8008（仅内网） |
| element-web | `vectorim/element-web` | 内网 |
| lk-jwt-service | `ghcr.io/element-hq/lk-jwt-service` | 8080（内网） |
| livekit | `livekit/livekit-server` | 7880、7881、UDP 段、TURN |
| baibot / 自写 bot | `ghcr.io/etkecc/baibot` 或自建镜像 | — |
| voice-agent | 自建（python + livekit-agents） | — |
| stt / tts | 自建 ROCm 镜像 | 内网 HTTP/WS |
| ollama | 已在宿主机运行，容器通过 `host.docker.internal:11434` 访问 | 11434 |
| headscale | `headscale/headscale` | 443 / 3478 |

GPU 直通示例（ROCm 容器）：

```yaml
devices: ["/dev/kfd", "/dev/dri"]
group_add: ["video", "render"]
security_opt: ["seccomp=unconfined"]
environment:
  - HSA_OVERRIDE_GFX_VERSION=11.5.1   # 视镜像而定；TheRock 原生支持 gfx1151 时不需要
```

---

## 7. 分阶段实施和 PoC 验收

| 阶段 | 内容 | 验收标准 | 估计工作量 |
|---|---|---|---|
| P0 基础设施 | 域名 + Caddy 证书；Headscale 组网（可选）；Docker 数据目录迁到 `/home` | 手机在 4G 网络下能用 HTTPS 访问服务器 | 0.5–1 天 |
| P1 文字 | Synapse + Element；注册自己和 `@qwen`；部署 baibot 接 Ollama | iPhone、安卓、Mac 三端能和 `@qwen` 私聊，有流式或逐段回复 | 1 天 |
| P1.5 Claude 加入 | 自写 bridge，`@claude` 账号接 Anthropic API 或 Claude Agent SDK | 群聊里两个 AI 和你三方对话 | 1–2 天 |
| P2 语音管线 | LiveKit + Agents；先用 whisper.cpp + Ollama + Kokoro 跑通，再换 SenseVoice + CosyVoice | 手机通话里随时打断 AI；端到端延迟 < 1.5 s | 2–4 天（主要在调 ROCm 上的 PyTorch） |
| P2.5 统一账号 | lk-jwt-service：语音 AI 和用户都用 Matrix 身份入会；Flutter App 集成 `livekit_client` | synneu.io App 里一键和 AI 通话 | 2–3 天 |
| P3 实验 | 原生全双工模型；AI 加入 Element Call（MatrixRTC 信令 + E2EE） | 能不能做成，记录结论 | 不定 |

---

## 8. 风险清单

| 风险 | 影响 | 缓解办法 |
|---|---|---|
| gfx1151 上 PyTorch/ROCm 兼容性（6.x wheel 退回 CPU、7.x 官方 wheel 段错误等社区报告） | STT/TTS 跑不了 GPU，延迟变高 | 用 AMD repo.radeon.com 或 TheRock 的 ROCm 7.x 镜像；whisper.cpp（HIP/Vulkan）兜底；TTS 放到 Mac mini（MLX）或 CPU（Kokoro 在 CPU 上就够快） |
| 根分区只剩 46 GB | 镜像和模型会撑满 | 把 Docker `data-root` 和模型目录迁到 `/home` |
| 宿主机 Wi-Fi 联网 | WebRTC 抖动 | 服务器改用有线网口 |
| Element X 登录方式（可能需要 MAS） | 多一个组件 | PoC 时确认；也可以先用 FluffyChat 或 Element 经典版 |
| iOS 推送经第三方网关 | 元数据隐私 | 接受，或者自编译客户端 |
| Claude 推理在云端 | 内容出网 | 敏感房间只放本地模型 bot；Claude bot 只加入指定房间 |
| AI 加入 Element Call 要自研 | P3 工作量不确定 | 降级为 App 内 LiveKit 房间开会 |

---

## 9. 参考来源

- Matrix 服务器生态：https://matrix.org/ecosystem/servers/
- Tuwunel：https://github.com/matrix-construct/tuwunel 、MatrixRTC 配置：https://matrix-construct.github.io/tuwunel/calls/matrix_rtc.html
- Conduit vs Synapse：https://selfhosting.sh/compare/conduit-vs-synapse/
- Element Call：https://github.com/element-hq/element-call 、lk-jwt-service：https://github.com/element-hq/lk-jwt-service
- 自托管 MatrixRTC：https://element.io/blog/end-to-end-encrypted-voice-and-video-for-self-hosted-community-users/ 、https://continuwuity.org/calls/livekit
- LiveKit Agents 文档：https://docs.livekit.io/agents/llms.txt
- 全本地 LiveKit 语音 Agent 示例：https://github.com/ShayneP/local-voice-ai 、https://github.com/asdfshk/VA
- baibot：https://etke.cc/help/bots/baibot/
- CosyVoice 2：https://arxiv.org/abs/2412.10117 、CosyVoice 3：https://arxiv.org/html/2505.17589v2
- Strix Halo（gfx1151）AI 软件栈和音频基准：https://whylucian.github.io/softab/KNOWLEDGE_BASE.html 、https://whylucian.github.io/softab/docker/audio-pipeline/BENCHMARKS.html
- Phoronix ROCm 7 on Strix Halo：https://www.phoronix.com/review/amd-rocm-7-strix-halo/3
- 全双工模型：NemotronLabs VoiceChat https://arxiv.org/pdf/2609.21967 、Fun-Audio-Chat https://arxiv.org/html/2512.20156v4 、BayLing-Duplex https://raw.githubusercontent.com/BayLing-Models/BayLing-Duplex/main/README.md 、AmphionLive https://arxiv.org/pdf/2612.13684
- Headscale：https://raw.githubusercontent.com/juanfont/headscale/HEAD/README.md

> 说明：本报告的版本和性能数据部分来自社区文章，标"待确认 / 需要实测"的地方要在 PoC 里验证。服务器上没有实际部署任何服务，硬件信息是实测的。
