# synneu 私有通信网络：服务端

人与 AI 的私有通信网络，第一阶段：**单人 + 单 AI 的文字聊天和全双工语音通话**，全部用 Docker 部署在本地服务器（max395）上。
方案选型见 [feasibility_report_20261222.md](./feasibility_report_20261222.md)。客户端是现有 Flutter App 里的“私有通信网络”入口（`lib/features/im/`）。

```
 Android App (synneu)                       max395 (docker compose)
 ┌─────────────────────┐   HTTP :8008   ┌──────────────┐   ┌──────────┐
 │ 私有通信网络         │ ─────────────▶ │ Synapse      │──▶│ Postgres │
 │  · 会话列表/聊天     │                │ (Matrix)     │   └──────────┘
 │  · 语音通话          │                └──────┬───────┘
 └──┬──────────────┬───┘                       │ 同步 / 发消息
    │ HTTP :8090   │ WebRTC                     ▼
    │ (取令牌)     │ :7880 / :7881 / UDP 50000-50100
    ▼              ▼                     ┌──────────────┐   ┌───────────────┐
 ┌──────────┐  ┌──────────────┐         │ qwen-bot      │──▶│ Ollama (宿主机) │
 │ rtc-auth │  │ LiveKit SFU  │◀────────│ @qwen         │   │ qwen3.5:9b     │
 └──────────┘  └──────┬───────┘         ├──────────────┤   └───────────────┘
   Matrix 账号         │ 派发             │ claude-bot    │──▶ Anthropic API（可选）
   → LiveKit 令牌      ▼                  │ @claude       │
               ┌──────────────┐         └──────────────┘
               │ voice-agent  │──▶ speech（SenseVoice STT + Kokoro TTS，CPU）
               │ @voice       │──▶ Ollama
               └──────────────┘
```

## 账号体系

所有身份都是 Matrix 账号，server_name 为 `synneu.io`：

| 账号 | 角色 | 实现 |
|---|---|---|
| `@<你>:synneu.io` | 你自己（管理员） | App 登录 |
| `@qwen:synneu.io` | 文字 AI（本地千问） | `ai-bot/`，BACKEND=openai → Ollama |
| `@claude:synneu.io` | 文字 AI（Claude） | `ai-bot/`，BACKEND=anthropic（需要 API key，默认不启动） |
| `@voice:synneu.io` | 语音 AI | `voice-agent/`，在 LiveKit 房间里的身份也是 `@voice:synneu.io` |

- **私聊**：AI 对每条消息都回复。**群聊**：只有被提到（`@qwen`、`千问`）时才回复。AI 之间不会互相触发，除非被明确提到。
- **语音通话**：在任意会话里点电话图标即可通话。rtc-auth 用你的 Matrix 身份签发 LiveKit 令牌，并把 `@voice` 派发进通话。通话的文字记录会以 `@voice` 的身份写回这个 Matrix 房间。

## 服务清单

| 服务 | 端口 | 说明 |
|---|---|---|
| synapse + postgres | 8008 | Matrix homeserver。关闭联邦、关闭开放注册 |
| livekit | 7880 / 7881 TCP / 50000–50100 UDP | WebRTC SFU，host 网络 |
| rtc-auth | 8090 | Matrix access token → LiveKit 令牌（作用同 lk-jwt-service） |
| speech | 127.0.0.1:8091 | OpenAI 兼容 `/v1/audio/transcriptions`、`/v1/audio/speech`（sherpa-onnx CPU） |
| voice-agent | — | LiveKit Agents：Silero VAD → SenseVoice → qwen3.5 → Kokoro，支持打断 |
| qwen-bot | — | Matrix 文字 AI，流式输出（编辑消息） |
| claude-bot | — | profile `claude` |
| element | 8088 | profile `web`，桌面浏览器客户端（可选，见下文“限制”） |

## 部署

前提：Docker（含 compose 插件）；宿主机上 Ollama 已运行并拉取了 `qwen3.5:9b`。

```bash
cd servers
./scripts/init.sh                       # 生成 .env（随机密钥）、Synapse/LiveKit 配置，下载语音模型（约 530MB）
docker compose up -d --build            # 启动全部服务
./scripts/create-users.sh <你的用户名>   # 创建你的账号（管理员）和 qwen/claude/voice 三个 AI 账号
```

启用 Claude：在 `.env` 里填 `ANTHROPIC_API_KEY`，然后执行 `docker compose --profile claude up -d`。

### 验证

```bash
docker compose ps                        # 所有服务 Up / healthy
# 端到端测试：文字聊天 + 语音通话（需要 pip install livekit httpx numpy）
python scripts/e2e_test.py --user <用户名> --password <密码>
```

2026-12-22 在 max395 上的实测结果：

| 项 | 结果 |
|---|---|
| 文字：发消息 → 千问开始回复（流式） | 约 0.35–0.5 s（新建会话后的第一条约 5 s：bot 刚入房） |
| 语音：用户说完 → 听到 AI 回答 | 约 1.6–2.0 s |
| 其中：断句 + 转写 | 约 0.4 s（VAD 静音 0.35 s + STT 50–100 ms） |
| 其中：LLM 首 token | 约 0.29 s（qwen3.5:9b，关闭思考） |
| 其中：TTS 首包 | 约 0.28 s（Kokoro，CPU） |
| 打断 | AI 说话时用户开口，AI 立即停止（记录里标“被打断”） |

### 手机连接

1. 手机和服务器在同一局域网（当前服务器地址 `192.168.3.7`，**建议在路由器上做 DHCP 固定**）。
2. App 首页右上角“私有通信网络”图标 → 登录（服务器地址默认 `http://192.168.3.7:8008`，令牌服务默认 `http://192.168.3.7:8090`）。
3. 右下角按钮 → 和千问聊天；右上角电话图标 → 和语音助手通话。
4. 如果手机连不上，检查服务器防火墙是否放行 TCP 8008、8090、7880、7881 和 UDP 50000–50100：
   ```bash
   sudo ufw allow 8008,8090,7880,7881/tcp && sudo ufw allow 50000:50100/udp
   ```

## 调优

| 参数 | 位置 | 默认 | 说明 |
|---|---|---|---|
| `VAD_MIN_SILENCE` | voice-agent 环境变量 | 0.35 | 静音多久算说完。调小响应更快，但容易把句中停顿当成说完 |
| `ENDPOINT_MIN_DELAY` | voice-agent 环境变量 | 0.2 | 判定说完后再等多久 |
| `VOICE_LLM_MODEL` / `QWEN_MODEL` | .env | qwen3.5:9b | 换更大的模型（如 35b）质量更好，但首 token 更慢 |
| `TTS_SPEAKER_ID` | .env | 50 | Kokoro 说话人：3–57 中文女声，58–102 中文男声（`curl localhost:8091/voices`） |

## 当前阶段的限制（已知，后续处理）

- **没有 HTTPS**：所有流量是局域网明文 HTTP/WS（WebRTC 媒体本身有 DTLS-SRTP 加密）。所以：
  - 目前只支持 **Android**（App 里加了 `network_security_config` 允许明文）；iOS 要等 HTTPS 配好；
  - Element Web 的加密模块需要安全上下文，只能在 `http://localhost:8088` 使用（本机或 `ssh -L 8088:localhost:8088`）。
- **不开端到端加密（E2EE）**：新房间默认不加密，bot 和 App 都不处理 Olm/Megolm。服务器在自己手里，链路靠局域网或 VPN 保护。
- **只能局域网访问**：外网访问要等组网（Headscale/Tailscale）或 HTTPS 配好。
- **没有推送通知**：App 在前台时同步消息。
- 语音 AI 目前只在通话发起时派发。多人通话时 AI 会回应所有人，还没做按发言人区分。

## 下一步

1. synneu.io 域名 + Caddy（DNS-01 证书）→ HTTPS；然后 iOS 客户端、Element X 就能用。
2. Headscale 组网，手机在外网也能用。
3. 群组语音会议：多人进同一个 LiveKit 房间；AI 只在被叫到名字时才回应。
4. 语音模型换 GPU（CosyVoice 等），只要提供同样的 OpenAI 兼容接口，替换 `speech` 服务即可。

## 目录

```
servers/
├── docker-compose.yml
├── .env.example            # init.sh 据此生成 .env（不进 git）
├── scripts/
│   ├── init.sh             # 首次初始化
│   ├── create-users.sh     # 创建账号
│   └── e2e_test.py         # 端到端测试
├── rtc-auth/               # Matrix → LiveKit 令牌
├── speech/                 # 本地 STT/TTS（OpenAI 兼容）
├── voice-agent/            # 语音 AI（LiveKit Agents）
├── ai-bot/                 # 文字 AI（Matrix bot，qwen / claude 共用）
├── livekit/  element/      # 生成的配置（不进 git）
└── data/                   # 数据库、媒体、模型、bot 状态（不进 git）
```
