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

| 逻辑模型名 | 当前对应 |
|---|---|
| `chat-default` | 本地 `QWEN_MODEL` |
| `voice-chat` | 本地 `VOICE_LLM_MODEL` |
| `vision` | 本地 qwen3-vl |
| `claude` | Anthropic `CLAUDE_MODEL`（付费） |
| `stt` / `tts` | 本地 SenseVoice / Kokoro |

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
```
