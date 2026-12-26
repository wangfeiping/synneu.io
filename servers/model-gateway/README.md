# model-gateway：统一 AI 网关

项目里所有 AI 调用都经过这里。调用方只需要知道网关地址、自己的令牌和**逻辑模型名**，不接触供应商密钥，也不关心模型跑在哪里。

## 接口

地址 `http://<服务器>:50004/v1`，鉴权 `Authorization: Bearer <令牌>`。

| 接口 | 用途 |
|---|---|
| `GET /models` | 当前令牌可用的模型 |
| `GET /usage` | 当前令牌今天的用量和付费额度 |
| `POST /chat/completions` | **默认接口**（OpenAI 格式）：聊天、工具调用、图片、流式 |
| `POST /messages` | Anthropic 原生格式，需要提示缓存等 Claude 专有功能时用 |
| `POST /embeddings` | 向量（还没有配置模型） |
| `POST /audio/transcriptions`、`/audio/speech` | 语音识别、语音合成（流式） |
| `WS /duplex` | 全双工语音，鉴权后原样转发给 omni。同时只能一路，正忙返回 409 |

## agent 接口

agent 有会话、会执行工具、会停下来等确认，所以不放在聊天接口里：

| 接口 | 用途 |
|---|---|
| `GET /agents` | 当前令牌可用的 agent、所在主机、是否在线 |
| `POST /agents/{id}/sessions` | 新建会话，返回 `{"id": …}` |
| `POST /sessions/{sid}/turns` | `{"input": "文字"}`，流式返回事件（SSE），轮次编号在响应头 `X-Turn-Id` |
| `GET /sessions/{sid}/turns/{tid 或 latest}?after=N` | 断线后从第 N 个事件之后接着读（只保留最近一轮） |
| `POST /sessions/{sid}/cancel` | 中断当前一轮 |
| `DELETE /sessions/{sid}` | 关闭会话 |

事件：`text.delta`、`tool.started`、`tool.finished`、`permission.pending`、`permission.resolved`、`done`、`error`。

| agent | 说明 |
|---|---|
| `mac.zeroclaw` | Mac 上的 ZeroClaw（本地模型） |
| `mac.claude` | Mac 上的 Claude Code，用**你本人**的登录运行官方 `claude` 程序。**只能授权给你自己的令牌（`GATEWAY_TOKEN_PERSONAL`）**；要给别人用，先改用 API 密钥 |
| `ubuntu.local` | @ubuntu 的本地模型和工具 |

- 各主机上的 bot 主动连接网关登记 agent（`WS /agents/connect`，需要 `agent_host` 权限），网关不主动连接主机。
- **没有“批准”接口。** 需要确认的操作由那台主机直接发到你最近和它的 bot 私聊的房间，你回复「确认 编号」才执行。网关被攻破也批准不了。
- 任务在主机上执行，不受客户端断线、网关重启影响，重连后补发缺少的事件。主机上的 bot 重启则会话丢失。

命令行使用：`python scripts/agent.py`（列出）、`python scripts/agent.py mac.claude "……"`。

## 模型名

| 逻辑模型名 | 当前对应 |
|---|---|
| `chat-default` | 本地 `QWEN_MODEL` |
| `voice-chat` | 本地 `VOICE_LLM_MODEL` |
| `duplex` | 本地 omni（MiniCPM-o 4.5），只用于 `WS /duplex` |
| `vision` | 本地 qwen3-vl |
| `claude` | Anthropic `CLAUDE_MODEL`（付费） |
| `stt` | 本地 SenseVoice |
| `tts` | `TTS_MODEL` 指定的模型：`kokoro` 或 `qwen-tts` |

## 配置（`config.yaml`）

- **换模型**：改 `models`，调用方不用动。
- **加第三方供应商**：提供 OpenAI 兼容接口的，在 `providers` 里加一段 `type: openai`、`base_url`、`api_key: ${变量}`、`paid: true`，
  再在 `models` 里登记，并在 `docker-compose.yml` 里把密钥变量传给网关。
- **加调用方**：在 `clients` 里加一项（令牌变量、允许的模型、优先级、每日付费额度），令牌放 `.env`。

改完执行 `docker compose up -d --build model-gateway`。

## 规则

- 调用方只能用 `clients.models` 列出的模型；付费模型默认额度为 0，用完当天返回 429。额度在请求前检查，所以最后一次请求可能略微超出。
- 本地模型出错就直接报错，**不会**自动改用外部模型，聊天内容不会意外发给第三方。
- 本地 LLM 同时最多处理 3 个请求，其中 1 个名额留给实时语音；排队时实时语音优先。
- 只记录调用方、模型、用量、耗时、状态（`data/model-gateway/usage.db`，保留 90 天），不记录内容。
- 只监听本机和局域网 IPv4，公网访问不到。

## 调用 Claude 时的格式差异

用官方 SDK 调用原生 Messages API，网关负责转换：

- 忽略 `temperature`、`top_p`（当前的 Claude 模型不接受）；`reasoning_effort` 换成 `effort`，`none` 按 `low` 处理（不能完全关闭思考）；
- 不能强制调用工具，`tool_choice: required` 按 `auto` 处理；
- 多步工具调用时，思考内容由网关暂存在内存里，下一步自动带回；网关重启后，正在进行的那一次会缺少思考内容；
- 请求被安全分类器拒绝时，由 Anthropic 自动换模型继续（`fallbacks: default`）；仍被拒绝则 `finish_reason` 为 `content_filter`。

## 测试

```bash
pip install -r requirements.txt pytest
python -m pytest tests        # 用模拟的上游服务，不访问外网
python ../scripts/e2e_agents.py --help   # 用真实 agent 测试
```
