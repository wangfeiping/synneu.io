# synneu 私有通信网络：服务端

人与 AI 的私有通信网络，第一阶段：**单人 + 单 AI 的文字聊天和全双工语音通话**，全部用 Docker 部署在本地服务器（max395）上。
方案选型见 [feasibility_report_20261222.md](./feasibility_report_20261222.md)。客户端是现有 Flutter App 里的“私有通信网络”入口（`lib/features/im/`）。

```
 Android App (synneu)                       max395 (docker compose)
 ┌─────────────────────┐   HTTPS :50010 ┌──────────────┐   ┌──────────┐
 │ 私有通信网络         │ ─────────────▶ │ Synapse      │──▶│ Postgres │
 │  · 会话列表/聊天     │                │ (Matrix)     │   └──────────┘
 │  · 语音通话          │                └──────┬───────┘
 └──┬──────────────┬───┘                       │ 同步 / 发消息
    │ HTTPS :50011 │ WebRTC                     ▼
    │ (取令牌)     │ :50012 / :50003 / UDP 50000-50100
    ▼              ▼                     ┌──────────────┐   ┌───────────────┐
 ┌──────────┐  ┌──────────────┐         │ qwen-bot      │──▶│ model-gateway │
 │ rtc-auth │  │ LiveKit SFU  │◀────────│ @qwen         │   │ （见下）        │
 └──────────┘  └──────┬───────┘         ├──────────────┤   └───────────────┘
   Matrix 账号         │ 派发             │ claude-bot    │──▶ model-gateway
   → LiveKit 令牌      ▼                  │ @claude       │
               ┌──────────────┐         └──────────────┘
               │ voice-agent  │──▶ model-gateway ─┬▶ Ollama（宿主机，qwen3.5）
               │ @voice       │                   ├▶ speech（SenseVoice + Kokoro，CPU）
               └──────────────┘                   └▶ Anthropic API（可选）
```

## 账号体系

所有身份都是 Matrix 账号，server_name 为 `synneu.io`：

| 账号 | 角色 | 实现 |
|---|---|---|
| `@test:synneu.io` | 账号（普通用户），密码见 `.env` 的 `TEST_PASSWORD` | App 登录页一键登录，或手动输入。能指挥 @mac、@ubuntu。默认打包会把密码内置进 APK，能提取出来，所以 **APK 不要外传** |
| `@qwen:synneu.io` | 文字 AI（本地千问） | [`bot/`](./bot/README.md)，模型 `chat-default` |
| `@claude:synneu.io` | 文字 AI（Claude） | [`bot/`](./bot/README.md)，模型 `claude`（需要 API key，默认不启动） |
| `@voice:synneu.io` | 语音 AI（只聊天） | [`bot/`](./bot/README.md)，服务名 `voice-agent`，在 LiveKit 房间里的身份也是 `@voice:synneu.io` |
| `@ubuntu:synneu.io` | 操作这台服务器的 AI（文字 + 语音，命令行、浏览器、桌面应用） | [`bot/`](./bot/deploy/ubuntu.md)，systemd 服务，专用低权限用户 |
| `@claude-code:synneu.io` | 直接和 Mac mini 上常驻的 Claude Code 对话（文字 + 语音） | [`bot/`](./bot/deploy/macos.md)，在 Mac 上运行，识别和合成用本机的模型网关 |
| `@mac:synneu.io` | 操作 Mac mini 的 AI（文字 + 语音） | [`bot/`](./bot/deploy/macos.md)，在 Mac 上原生运行 |

- **私聊**：AI 对每条消息都回复。**群聊**：只有被提到（`@qwen`、`千问`）时才回复。AI 之间不会互相触发，除非被明确提到。
- **会话**：和同一个人（或 AI）始终只有一个会话。App 按房间成员判断对方是谁；如果已有多个房间，合并成一条显示，新消息都发到最早建的那个房间。打电话时自动加入的 `@voice` 不算第三个人；新建群组只邀请一个人时，直接打开和 TA 的会话。
- **删除会话**：在列表中左滑或长按，或在聊天页菜单里选“删除会话”。只影响自己（退出房间，看不到以前的记录，不能恢复），对方仍保留记录。AI 发现房间里没有真人了会自己退出；`@mac` 的 Claude 通知和确认改发到上一个还在用的私聊。
- **联系人**：App 不内置名单，列表和搜索都来自服务器（rtc-auth 的 `GET /v1/users?q=`，需要登录）。名单就是 homeserver 上的账号，用 `create-users.sh` 新建后几秒内就能搜到，停用后自动消失。
  名字取自 Matrix 显示名；哪些账号是 AI、它们的说明写在 [`rtc-auth/ai-users.json`](./rtc-auth/ai-users.json)（改后 `docker compose up -d --build rtc-auth`）。
  rtc-auth 用只读数据库账号 `directory` 查询，只能读用户 ID、状态和显示名，读不到密码、令牌和聊天内容（[`directory-role.sql`](./rtc-auth/directory-role.sql)）。
  **测试阶段所有账号互相可见，可以直接聊天和通话**；App 会自动接受私聊邀请。加好友以后再做。
- **和真人通话**：联系人或会话里点电话图标，对方的 App 响铃（锁屏时亮屏显示，也可以在通知上接听、拒接），45 秒没接自动取消。通话结束后在会话里留一条记录。
  App 要在运行并保持连接才会响铃（目前没有推送服务）；双方都要用支持来电的新版 App。
  实现：双方通过 Matrix 房间里的 `io.synneu.call` 事件联络（`invite` / `accept` / `reject` / `cancel` / `hangup`，同一个 `call_id`），声音走同一个 LiveKit 房间，不派发 AI。
- **和 AI 通话**：在和 AI 的会话或群组里点电话图标。rtc-auth 用你的 Matrix 身份签发 LiveKit 令牌，并按房间成员派发语音 AI：房间里有 `@mac` 就由它接听，有 `@ubuntu` 或 `@claude-code` 就由它接听（三者只接 `@test` 的电话），否则由 `@voice` 接听。通话的文字记录会以接听者的身份写回这个 Matrix 房间。

## 服务清单

| 服务 | 端口 | 说明 |
|---|---|---|
| synapse + postgres | 50000 | Matrix homeserver。关闭联邦、关闭开放注册 |
| livekit | 50002 信令 / 50003 ICE-TCP / UDP 50000–50100 | WebRTC SFU，host 网络 |
| rtc-auth | 50001 | Matrix access token → LiveKit 令牌（作用同 lk-jwt-service）；用户目录（App 的联系人） |
| directory-role | — | 建立用户目录用的只读数据库账号，执行一次就退出 |
| speech | 127.0.0.1:8091 | OpenAI 兼容 `/v1/audio/transcriptions`、`/v1/audio/speech`（sherpa-onnx CPU）。词典里没有的英文词由 `speech/words.py` 换成念得出来的写法，品牌名的音标加在 `speech/brands.txt`；不支持日语合成 |
| voice-agent | — | `bot/` 的 `voice` 配置，LiveKit Agents：Silero VAD → SenseVoice → qwen3.5 → Kokoro，支持打断 |
| qwen-bot | — | Matrix 文字 AI，流式输出（编辑消息） |
| claude-bot | — | profile `claude` |
| element | 50005 | profile `web`，桌面浏览器客户端（可选，见下文“限制”） |
| model-gateway | 50004（仅本机和局域网 IPv4） | **所有 AI 和 agent 调用的统一入口**，见 [`model-gateway/`](./model-gateway/README.md) |
| omni | 127.0.0.1:9060 | profile `duplex`：真全双工语音模型 MiniCPM-o 4.5（llama.cpp-omni，AMD GPU），只由 model-gateway 访问 |
| duplex-agent | 50006 | profile `duplex`：把 LiveKit 通话经 model-gateway 桥接到 omni，rtc-auth 调用（需密钥） |

## 部署

前提：Docker（含 compose 插件）；宿主机上 Ollama 已运行并拉取了 `qwen3.5:9b`。

```bash
cd servers
./scripts/init.sh                       # 生成 .env（随机密钥）、Synapse/LiveKit 配置，下载语音模型（约 530MB）
docker compose up -d --build            # 启动全部服务
./scripts/create-users.sh                # 创建账号 test 和 qwen/claude/voice/mac/ubuntu 五个 AI 账号
./scripts/build-apk.sh                   # 构建安卓 APK（内置 test 账号），输出 build/app/outputs/flutter-apk/
```

> `@test` 的密码会打包进 APK（能从安装包里提取出来），而这个账号能指挥 @mac 和 @ubuntu：**拿到 APK 的人就能操作这两台机器**。APK 只装在自己的设备上；
> 要发给别人，用 `NO_TEST_ACCOUNT=1 ./scripts/build-apk.sh` 构建不含账号的 APK。以前发出去过的话，先修改 `@test` 的密码。

启用 Claude：在 `.env` 里填 `ANTHROPIC_API_KEY`（只有 model-gateway 会读取），然后执行 `docker compose --profile claude up -d`。@claude 每天的 token 上限是 `CLAUDE_TOKENS_PER_DAY`。

### 验证

```bash
docker compose ps                        # 所有服务 Up / healthy
# 端到端测试：文字聊天 + 语音通话（需要 pip install livekit httpx numpy）
python scripts/e2e_test.py --user <用户名> --password <密码> --gateway-token <MODEL_GATEWAY_TOKEN>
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

### 端口与公网访问（IPv6）

局域网和公网用同一套端口，都在 **50000–50100**（TCP 和 UDP 各一段），路由器 / 防火墙只需放行这一段。

| 端口 | 服务 |
|---|---|
| TCP 50000 | Matrix（文字、登录） |
| TCP 50001 | rtc-auth（通话令牌） |
| TCP 50002 | LiveKit 信令 |
| TCP 50003 | LiveKit ICE/TCP 备用通道（UDP 不通时用） |
| TCP 50004 | model-gateway（需令牌）。只监听本机和 `GATEWAY_BIND`（默认 `PUBLIC_HOST`）、`TAILSCALE_HOST`，**不监听 IPv6**，公网访问不到 |
| TCP 50005 | Element Web（profile `web`） |
| TCP 50006 | duplex-agent（rtc-auth 调用，需密钥） |
| TCP 50010 / 50011 / 50012 | 上面 50000 / 50001 / 50002 的 HTTPS / WSS 入口，App 用这三个（见下面“HTTPS”） |
| UDP 50000–50100 | LiveKit 媒体 |

只在本机 127.0.0.1 监听、不对外的：speech 8091、qwen-tts 8093、omni 9060、Ollama 11434、语音端健康检查 50007（@voice）和 50008（@ubuntu；Mac mini 上是 @mac）。容器内部端口（synapse 8008、rtc-auth 8090）不占用宿主机端口。

- 路由器（SoftBank）的 IPv6 过滤：方向 WAN→LAN、动作许可、目的地址填本机 IPv6，TCP 和 UDP 各一条 50000–50100。
- App 默认服务器在打包时决定：`.env` 的 `SYNNEU_SERVER_HOST`（IPv4 / IPv6 / 域名；同名的 shell 环境变量优先），
  留空时用 `PUBLIC_HOST`。`./scripts/build-apk.sh` 会给 IPv6 加方括号，生成 `https://[IPv6]:50010` 和 `:50011`。
- **保持连接**：登录后 App 运行一个前台服务（通知栏“正在保持连接”），锁屏后继续同步；换网络时立即重连。会多用一些电，可在右上角菜单关掉“锁屏后保持连接”。
- **录屏录通话声音**：Android 默认不让录屏录到通话声音。需要时在 `.env` 设 `TEST_FEATURES=true` 并重新打包，再到 App 右上角菜单打开“允许录屏录到通话声音”（默认关；配置为 `false` 或没配置时不显示这个开关；本次启动后打过电话的，要完全退出 App 再打开才生效）。生效时通话页会显示“录屏可录到对方声音”。只能录到对方的声音；打开期间听筒和蓝牙耳机的通话通道不起作用，外放时回声可能变大，不录屏时请关掉。
- **局域网备用地址**：手机锁屏久了可能丢失 Wi-Fi 的 IPv6（系统漏收路由器通告，`errno 101`）。默认地址连不上时，App 自动改用 `PUBLIC_HOST`，能连上后再切回。
  换用前先让 rtc-auth 用 `.env` 的 `SERVER_IDENTITY_KEY` 证明身份（`/v1/identity`），避免在别处的 Wi-Fi 上把登录凭据发给别人的设备。换这个密钥后要重新打包。
- **通话不断线**：在家打电话优先走局域网 IPv4，不受手机丢失 IPv6 影响。通话中换网络（如出门从 Wi-Fi 切到流量）时，App 改用能连上的地址重连，3 分钟内恢复都能接着聊。
  每通电话有唯一的 ID（`call_id`），重连时带同一个 ID，回到同一个 AI，之前的内容它都记得；挂断后重拨是新的 ID、新的通话。
  AI 的等待时间（`livekit.yaml` 的 `departure_timeout`、duplex-agent 的 `RECONNECT_GRACE`，200 秒）要比 App 的重连时限（3 分钟）长。
- rtc-auth 返回的 LiveKit 地址跟随 App 访问它时用的主机名（局域网 IP、公网 IPv6、域名都适用）。
- 公网 IPv4（SoftBank，IPv4 over IPv6）实测外部连接全部被拒，目前只能走 IPv6。
- 运营商分配的 IPv6 前缀可能会变；变了要改 `SYNNEU_SERVER_HOST`、运行 `./scripts/tls.sh` 换证书、重新打包，并更新路由器规则。长期方案是域名 + 公共证书。
- 测试：`python scripts/e2e_test.py ...`（默认连 `.env` 的 `PUBLIC_HOST`），或加 `--host "[IPv6]"`
- **地址都从 `.env` 读**：服务器地址、服务之间互相访问的地址、各模型服务的地址，见 `.env.example` 开头的“地址”一段。仓库里不写真实地址；改完运行 `docker compose up -d`。监听端口是固定的（路由器规则和 App 都依赖它们）。

### 用 Tailscale 在外面访问

不需要在路由器上开放端口。服务器和手机都装 Tailscale，登录同一个账号：

```bash
sudo ./scripts/install-tailscale.sh     # 注册为系统服务，开机启动，不需要登录桌面；Mac 见脚本开头的说明
./scripts/init.sh                       # 把本机的 Tailscale 地址写进 .env 的 TAILSCALE_HOST
./scripts/tls.sh                        # 证书加上这个地址
docker compose up -d --build livekit model-gateway   # LiveKit、model-gateway 用上新地址
./scripts/build-apk.sh                  # 先把 .env 的 SYNNEU_SERVER_HOST 设成 Tailscale 地址：App 默认走 Tailscale，在家没开 Tailscale 时自动改用局域网
```

- 不重新打包也行：在 App 登录页的“服务器地址”里填 `https://<Tailscale 地址>:50010` 和 `:50011`。已登录的要先退出，App 不会自动换地址。
- 已有的 `livekit/livekit.yaml` 不会被 `init.sh` 改写：在 `node_ip` 下面加上 `advertise_internal_ip: true` 和 `ips: {excludes: ["172.16.0.0/12"]}`，否则能登录、但通话接不通。
- Mac mini 的 `bot/.env` 也可以用 `TAILSCALE_HOST` 连服务器。
- 在管理后台给服务器关闭密钥过期（Disable key expiry），否则约 180 天后掉线。

### HTTPS（私有证书）

没有域名，所以用自己签发的证书：

```bash
./scripts/tls.sh             # 生成根证书和服务器证书（init.sh 会自动运行）；没有变化时什么都不做
docker compose up -d tls     # nginx：50010 / 50011 / 50012
./scripts/build-apk.sh       # 有证书时自动用 HTTPS，并把根证书打包进 App
```

- App 启动时把根证书加入信任（`lib/features/im/data/private_ca.dart`），其余校验照常：别人签发的证书、地址不符的证书都会被拒绝。
- 根证书里没有 IP 地址，可以公开。**`data/tls/ca/ca.key` 是签名密钥，不能泄露**：拿到它的人可以冒充服务器。它不挂进容器，也不入库（`data/` 已忽略）。请另外备份：丢了就要重新生成并重新打包 App。
- 服务器地址变了，或证书剩余不到 60 天：重新运行 `tls.sh`（新地址写进 `.env` 的 `SYNNEU_SERVER_HOST`，或用命令行参数传入），它会让 nginx 重新加载。证书有效期约 10 年。
- 用旧版 App（明文）登录过的手机，装新包后自动改用 HTTPS 地址，不用重新登录。
- 旧的明文端口 50000–50002 还开着：本机的 bot 和 Mac mini 在用，旧版 App 也在用。**所有手机都换成新包后，应该让它们只在本机和局域网监听**，否则公网上仍有明文入口。
- 浏览器、iOS、第三方 Matrix 客户端不信任这个根证书；要用它们，还是要等域名 + 公共证书。
- 检查：`curl --cacert data/tls/ca/ca.crt https://<PUBLIC_HOST>:50010/health`

### 真全双工语音（可选）

通话有两种模式，App 里点电话图标时选择：

| | 标准语音（默认） | 真全双工（实验） |
|---|---|---|
| 原理 | VAD 断句 → SenseVoice → qwen3.5 → Kokoro | 端到端语音模型 MiniCPM-o 4.5，每秒判断一次“听”还是“说” |
| 什么时候开口 | 检测到你说完（静音 0.35 s） | 模型自己决定；可以边听边说、自然插话 |
| 延迟（说完 → 听到） | 约 1.6–2.0 s | 约 3 s（按 1 秒一段处理，结构性延迟） |
| 能调用工具（如操作 Mac） | 能 | 不能 |
| 并发 | 多路 | 一路（GPU 上一个模型实例；忙时提示稍后再试） |

```bash
./scripts/download-duplex-models.sh                 # 约 9.5 GB，到 data/models/MiniCPM-o-4_5-gguf
docker compose --profile duplex up -d --build       # 首次编译 llama.cpp-omni（HIP）约 10 分钟，镜像约 42 GB
python scripts/e2e_duplex_test.py --user test --password <密码> --gateway-token <MODEL_GATEWAY_TOKEN>   # 单独运行，不要和其他占用 GPU 的测试同时跑
```

- `duplex-ai/omni/Dockerfile` 编译 [llama.cpp-omni](https://github.com/tc-mb/llama.cpp-omni)（固定提交 465f441）并打上 `rocm-igpu.patch`：让集成显卡（ggml 里是 IGPU 类型）也能用 GPU，补上 Linux 下缺失的 CoreML 空实现。别的显卡改 `GPU_TARGETS`。
- 只用 omni 的 WebSocket `/backend` 接口；它的 HTTP `/v1/stream/*` 接口在全双工模式下会卡死。
- 纯数字静音会让模型一直不开口，duplex-agent 给每段输入加了极小的底噪（真实麦克风本来就有）。
- 插话：模型自己经常不肯停（实测连说 49 秒不理会“请暂停”）。duplex-agent 检测到 AI 说话时用户持续开口 ≥ 0.5 s（`BARGE_IN_SECONDS`），
  立即停播，并在用户说完前每段都带 `force_listen`。补丁让 omni 的 WS `force_listen` 走引擎自己的强制聆听（在上下文里写入 listen 标记），
  否则模型会在用户说完后接着讲被打断的内容。实测：说“等一下，请暂停一下” → AI 约 0.5 s 内停播，随后回答“好的，我停下来了。”
- 字幕和通话记录：AI 的话来自模型自己的文字输出；你的话由 duplex-agent 用能量 VAD 切段后交给 SenseVoice 转写。
- 2026-12-22 实测（max395，Q4_K_M）：模型每段“听”约 90 ms、“说”约 200 ms，语音合成 RTF 0.15–0.27，实时运行；e2e 测试两问两答都正确，说完后约 3 s 开口。

### 手机连接

1. 手机和服务器在同一局域网（地址是 `.env` 的 `PUBLIC_HOST`，**建议在路由器上做 DHCP 固定**）。
2. App 首页右上角“私有通信网络”图标 → 点“使用测试账号（test）登录”，或输入自己的账号（服务器地址和令牌服务地址在打包时从 `.env` 写入；没有写入时要在登录页填写）。
3. 右下角按钮 → 联系人：搜索用户，点名字聊天，点电话图标通话；右上角电话图标 → 选择“标准语音”或“真全双工（实验）”后和语音助手通话。
4. 如果手机连不上，检查服务器防火墙是否放行 TCP 和 UDP 50000–50100：
   ```bash
   sudo ufw allow 50000:50100/tcp && sudo ufw allow 50000:50100/udp
   ```

## 调优

| 参数 | 位置 | 默认 | 说明 |
|---|---|---|---|
| `VAD_MIN_SILENCE` | voice-agent 环境变量 | 0.35 | 静音多久算说完。调小响应更快，但容易把句中停顿当成说完 |
| `ENDPOINT_MIN_DELAY` | voice-agent 环境变量 | 0.2 | 判定说完后再等多久 |
| `VOICE_LLM_MODEL` / `QWEN_MODEL` | .env | qwen3.5:9b | 语音助手 / 文字聊天的模型，见下面“更换聊天模型”|
| `TTS_SPEAKER_ID` | .env | 50 | Kokoro 说话人：3–57 中文女声，58–102 中文男声（`curl localhost:8091/voices`） |

### 更换合成语音的模型

默认用 Kokoro（CPU，中英，不能念日语）。也可以换成 Qwen3-TTS 1.7B（Apache 2.0，中英日韩等 10 种语言，跑在显卡上）：

```bash
./scripts/download-qwen-tts.sh    # 约 2.3 GB，存到 data/models/qwen3-tts
# .env 里改成 TTS_MODEL=qwen-tts
docker compose --profile qwen-tts up -d --build qwen-tts model-gateway
```

换回 Kokoro：`.env` 改成 `TTS_MODEL=kokoro`，运行 `docker compose up -d model-gateway`，再 `docker compose stop qwen-tts` 释放显存。bot 都不用动。

- 开口约 0.3 秒；和聊天模型同时用显卡时约 0.4 秒，聊天的生成速度会慢约 20%。
- 音色模仿 `model-gateway/voices/default.wav`（几秒清楚的人声），换音色就换这个文件并重建网关。只能用本人同意的声音。
- 低延迟靠 `qwen-tts/stream.patch`，升级 llama.cpp 时要重新确认，见 `qwen-tts/Dockerfile`。

### 更换聊天模型

默认用 Ollama 的 `qwen3.5:9b`。也可以换成 APUS Reflex4（35B MoE，Apache 2.0，能看图），由 Docker 里的 llama.cpp 运行：

```bash
./scripts/download-reflex.sh      # 约 36 GB，存到 data/models/reflex4
# .env 里改成（VOICE_* 是语音助手用的，可以只换其中一组）：
#   CHAT_PROVIDER=reflex
#   QWEN_MODEL=reflex4
#   VOICE_LLM_PROVIDER=reflex
#   VOICE_LLM_MODEL=reflex4
docker compose --profile reflex up -d reflex model-gateway
```

换回千问：把这四项改回 `ollama` / `qwen3.5:9b`，运行 `docker compose up -d model-gateway`，再 `docker compose stop reflex` 释放内存。

本机（Ryzen AI MAX+ 395，2026-12-24）同一组小测试的结果，两者都关闭思考：

| | qwen3.5:9b | Reflex4 Q4_K_M |
|---|---|---|
| 短问题首字（中位数） | 0.20 s | 0.14 s |
| 生成速度 | 约 34 token/s | 约 64 token/s |
| 工具调用（5 题） | 5 对 | 5 对 |

- 占用约 40 GB 显存 / 内存且常驻。不要同时使用 `vision`（`qwen3-vl:32b`）等大模型，会耗尽内存。
- 每路对话的上下文上限是 32K token，同时处理 2 路。
- 如果宿主机的 `video`、`render` 组号不是 44、992，在 `.env` 里设置 `VIDEO_GID`、`RENDER_GID`（`getent group video render`）。
- 这里只用它的普通对话能力；官方介绍的“快决策”和千万token长记忆需要官方自带的运行程序，没有接入。

## 当前阶段的限制（已知，后续处理）

- **HTTPS 用的是私有证书**（WebRTC 媒体本身有 DTLS-SRTP 加密），明文端口也还开着，见上面“HTTPS”。所以：
  - 目前只支持 **Android**；iOS 要等域名和公共证书；
  - Element Web 的加密模块需要安全上下文，只能在 `http://localhost:50005` 使用（本机或 `ssh -L 50005:localhost:50005`）。
- **不开端到端加密（E2EE）**：新房间默认不加密，bot 和 App 都不处理 Olm/Megolm。服务器在自己手里，链路靠 HTTPS、局域网保护。
- **只能局域网访问**：外网访问要等组网（Headscale/Tailscale）或 HTTPS 配好。
- **没有推送通知**：App 运行时（包括锁屏后）同步消息，但新消息不弹通知。
- 真全双工模式同一时间只能一路通话，不能调用工具；还没在真机上测过（回声消除由手机 WebRTC 负责，外放时可能被自己的声音打断）。
- 语音 AI 目前只在通话发起时派发。多人通话时 AI 会回应所有人，还没做按发言人区分。

## 下一步

1. synneu.io 域名 + Caddy（DNS-01 证书）→ HTTPS；然后 iOS 客户端、Element X 就能用。
2. Headscale 组网，手机在外网也能用。
3. 群组语音会议：多人进同一个 LiveKit 房间；AI 只在被叫到名字时才回应。
4. 语音模型换 GPU（CosyVoice 等），只要提供同样的 OpenAI 兼容接口，在 `model-gateway/config.yaml` 里改 `stt` / `tts` 的供应商即可。

## 目录

```
servers/
├── docker-compose.yml
├── .env.example            # init.sh 据此生成 .env（不进 git）
├── scripts/
│   ├── init.sh             # 首次初始化
│   ├── create-users.sh     # 创建账号
│   ├── download-duplex-models.sh  # 下载真全双工模型
│   ├── download-reflex.sh  # 下载 Reflex4 模型（可选）
│   ├── e2e_test.py         # 端到端测试
│   ├── e2e_duplex_test.py  # 真全双工端到端测试
│   ├── e2e_agents.py       # agent 接口端到端测试
│   ├── e2e_rooms.py        # 联调脚本共用：测试结束时删除测试建的房间
│   └── agent.py            # 命令行使用各主机上的 agent
├── rtc-auth/               # Matrix → LiveKit 令牌；用户目录（ai-users.json：AI 的名称和说明）
├── qwen-tts/               # 可选的合成语音 Qwen3-TTS（llama.cpp + 补丁）
├── speech/                 # 本地 STT/TTS（OpenAI 兼容）
├── duplex-ai/              # 真全双工：omni（模型服务 Dockerfile + 补丁）、agent（LiveKit 桥接）
├── bot/                    # AI 成员：qwen / claude / voice（容器）、ubuntu（本机 systemd）、mac（Mac mini 原生运行）
├── model-gateway/          # 统一 AI 网关（鉴权、路由、格式转换、额度、记录）
├── livekit/  element/      # 生成的配置（不进 git）
└── data/                   # 数据库、媒体、模型、bot 状态（不进 git）
```
