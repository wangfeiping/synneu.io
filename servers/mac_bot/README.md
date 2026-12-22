# mac_bot：在 Mac mini 上运行的 AI 成员

`mac_bot` 以 **`@mac:synneu.io`** 的身份加入 synneu 私有通信网络。你可以用**文字或语音**让它操作这台 Mac 的**终端和应用**。它不在 Mac 上跑大模型：理解指令（LLM）、语音识别、语音合成都通过**模型网关**调用 Ubuntu 服务器（max395）上的本地模型。

```
 手机 App ──文字──▶ Synapse ◀──同步──┐
          ──语音──▶ LiveKit ◀──派发──┤          Mac mini（macOS 原生运行）
                                      │   ┌──────────────────────────────────┐
                                      └──▶│ matrix_bot.py   文字（@mac）       │
                                          │ voice_agent.py  语音（mac-ai）     │
                                          │ display.py      显示器（物理优先） │
                                          │   └─ mac_tools.py：终端 / 应用 /     │
                                          │      AppleScript / 截图 / 系统状态   │
                                          └──────────────┬───────────────────┘
                                                         │ HTTP + 令牌
                                          Ubuntu:50004 model-gateway
                                            ├─ /v1/chat/completions → Ollama（qwen3.5、qwen3-vl）
                                            └─ /v1/audio/*          → speech（SenseVoice / Kokoro）
```

> 为什么不用 Docker：Docker 在 macOS 上运行在 Linux 虚拟机里，控制不了宿主机的终端、应用和屏幕。所以 mac_bot 用 Python 虚拟环境原生运行，由 launchd 开机自启。

## 能做什么

| 工具 | 说明 | 是否需要确认（默认 risky 模式） |
|---|---|---|
| `run_shell` | 在 zsh 里执行命令 | 白名单内的只读命令（`ls`、`df`、`git status`、`ps`…，参数也要在允许范围内）直接执行，涉及密钥 / 密码文件的**拒绝**，**其余都要确认**（规则见 `shell_policy.py`） |
| `open_app` / `open_url` | 打开应用 / 网址 | 否 |
| `quit_app` | 退出应用 | **是** |
| `run_applescript` | 控制应用、输入文字、按键 | **是** |
| `list_apps` / `system_status` | 运行中的应用、系统状态 | 否 |
| `screenshot` | 截屏发到聊天里；可让视觉模型 `qwen3-vl` 描述屏幕内容 | 否 |
| `set_volume` / `notify` | 调音量、发系统通知 | 否 |

示例：“看看磁盘还剩多少空间”、“打开 Safari 访问 github.com”、“截个图看看屏幕上有什么”、“把音量调到 30”、“在 ~/code 里 git pull 一下”（需要确认）。

## 安全

- **`ALLOWED_USERS` 为空时拒绝启动**。
- **只听指定账号的**：`.env` 里的 `ALLOWED_USERS` 列出的账号才能下指令；其他人发的消息、打来的电话会被拒绝，其他账号发出的邀请也不接受。
- **确认由程序判断，不由 LLM 判断**：
  - 文字：bot 发出“⚠️ 需要确认：…”，你回复「确认」才执行，回复「取消」放弃；发其他内容视为放弃。
  - 语音：AI 复述要做的操作并询问；只有在它提出确认**之后**、你**最新说的一句话**里明确同意（且不含“不/别/取消”），操作才会执行。
- **防止模型谎报**：模型没调用工具却声称“已执行”时，程序会纠正它，要求它真正调用工具（本地小模型偶尔会出现这种幻觉）。
- 模型网关要求令牌，只开放推理接口；Ollama 的模型管理接口（拉取、删除）不开放。
- 用 ZeroClaw 时，模型只说“我来看看”却没有调用工具，程序会自动提醒它一次。
- `CONFIRM_MODE=always` 可以让所有操作都需要确认。

## 安装（在 Mac mini 上）

1. **服务器端**（Ubuntu，已完成的可跳过）：
   ```bash
   cd servers
   ./scripts/init.sh                      # 生成 MAC_BOT_PASSWORD、MODEL_GATEWAY_TOKEN
   docker compose up -d                   # 包含 model-gateway（50004）
   ./scripts/create-users.sh <你的用户名>  # 创建 @mac 账号
   grep -E 'MAC_BOT_PASSWORD|MODEL_GATEWAY_TOKEN|LIVEKIT_API' .env   # 下一步要用
   ```
   防火墙需要放行 TCP 50000–50100（Mac 访问 Matrix、LiveKit 和网关）。

2. **Mac 上**：把 `servers/mac_bot/` 目录拷贝到 Mac（或 clone 整个仓库），然后：
   ```bash
   cd servers/mac_bot
   cp .env.example .env    # 填写 MATRIX_PASSWORD、GATEWAY_TOKEN、LIVEKIT_API_SECRET、ALLOWED_USERS
   ./scripts/install.sh    # 安装 uv/Python 3.12/依赖，注册三个 launchd 服务（display/text/voice）并启动
   tail -f ~/Library/Logs/synneu/*.log
   ```
   卸载：`./scripts/install.sh uninstall`。

3. **macOS 权限**（首次使用相关功能时系统会弹窗；也可以在“系统设置 → 隐私与安全性”里手动添加 `.venv/bin/python`）：
   | 权限 | 用于 |
   |---|---|
   | **本地网络（Local Network）** | **必需**：连接 Ubuntu 上的 Matrix / LiveKit / 模型网关。macOS 15+ 不授予时日志里是 `No route to host`（通过 SSH 手动运行不受限制，所以手动测试正常而 launchd 服务连不上）。授予后执行 `launchctl kickstart -k gui/$(id -u)/io.synneu.macbot.text`（voice 同理）重启 |
   | 自动化（Automation）→ 终端 | `run_shell` 在“终端”窗口里执行命令（能看到命令和输出，需要时可以在窗口里输入密码）；未授权时退回后台执行。`.env` 设 `SHOW_TERMINAL=off` 可关闭 |
   | 自动化（Automation）→ System Events 等 | AppleScript 控制其他应用、`quit_app`、`list_apps`、`system_status` 里的“最前面的应用” |
   | 辅助功能（Accessibility） | System Events 输入文字和按键 |
   | 屏幕录制（Screen Recording） | `screenshot` |
   | 完全磁盘访问（可选） | 读取“文稿”“桌面”等受保护目录 |

## 显示器（物理优先，没有时用虚拟显示器）

`display.py` 作为 launchd 服务 `io.synneu.macbot.display` 常驻，每 2 秒检查一次：

| 情况 | 处理 |
|---|---|
| 接了物理显示器 | 以物理显示器为目标，并保证它是**主显示器**（菜单栏所在、新窗口默认打开的屏幕）；如果之前创建过虚拟显示器则释放 |
| 物理显示器休眠（节能，仍然连着） | 不切换；`open_app` / `open_url` / `run_applescript` / `screenshot` 前先唤醒它，让你看到操作、截图不是黑的 |
| 没有物理显示器（拔线、关电源、切换输入，持续 6 秒以上） | 创建一个 1920×1080 的虚拟显示器作为主显示器，应用照常打开、截图照常可用；可以用 macOS“屏幕共享”远程看它 |
| 同时有物理和其他虚拟显示器（如屏幕共享） | 仍以物理显示器为主显示器；`open_app` / `open_url` 打开后把跑到其他屏幕上的窗口挪回目标显示器（需要“辅助功能”权限） |

- 区分方法：物理显示器有 EDID（厂商号非 0）并报告实际尺寸；虚拟显示器尺寸为 0。
- `screenshot` 只截主显示器；`system_status` 会列出显示器及目标。
- 查看：`.venv/bin/python display.py status`；日志 `~/Library/Logs/synneu/io.synneu.macbot.display.log`。
- 不想要虚拟显示器：`.env` 里设 `VIRTUAL_DISPLAY=off`；分辨率用 `VIRTUAL_DISPLAY_SIZE=2560x1440` 修改。
- 虚拟显示器用 CoreGraphics 的 `CGVirtualDisplay`（DeskPad、BetterDisplay 同款机制），服务停止即消失。

## 使用

- App →“新聊天”→ **Mac mini**：文字指令。
- 在和 Mac mini 的会话里点 📞：rtc-auth 看到房间里有 `@mac`，会派发 `mac-ai`，用语音操作 Mac。通话记录、执行的命令、截图都会写回这个会话。
- 群聊里 `@mac` 才会回应。

## 配置项

见 `.env.example`。常用的几项：

| 变量 | 默认 | 说明 |
|---|---|---|
| `ALLOWED_USERS` | — | **必填**，允许下指令的账号 |
| `LLM_MODEL` | qwen3.5:9b | 换 `qwen3.5:35b` 工具调用更可靠，但更慢 |
| `VISION_MODEL` | qwen3-vl:32b | 截图描述；留空则只发截图 |
| `CONFIRM_MODE` | risky | risky / always / never |
| `WORK_DIR` | ~ | 终端命令的工作目录 |

## 测试

```bash
# 在 Mac 上（或任何能访问服务器的机器）：
.venv/bin/python scripts/e2e_test.py --user <用户用户名> --password <密码> --gateway-token <MODEL_GATEWAY_TOKEN>
# --only text / --only voice 只跑一部分，两部分可以同时运行；BRAIN=zeroclaw 时加 --zeroclaw
# Mac 上同时只能稳定接听一通电话，不要并行跑多个语音测试
PYTHONPATH=. python -m pytest tests   # 命令风险判断等单元测试（需要 pip install pytest）
```

依次验证：只读命令直接执行 → 写文件要求确认 →「确认」后执行 →「取消」后不执行 → 语音通话派发 mac-ai → 语音提问后它调用终端并用语音回答。

2026-12-22 在 Ubuntu 上模拟运行（macOS 专属工具返回“仅支持 macOS”），以上测试全部通过；在真实 Mac 上的打开应用、AppleScript、截图功能还没有实测。

## 在 tmux 里运行的 Claude Code

mac_bot 可以转发 tmux 里 claude 的提问、确认和每轮的回答，你在聊天里直接回复（不经过模型，直接送进对应的会话）。

- 启动会话：`scripts/claude_session.sh claude-xxx [目录]`（目录默认 `~/claude-work/claude-xxx`；会话名以 `claude` 开头）。
  在 Mac 上查看：`tmux attach -t claude-xxx`（离开但保持运行：Ctrl-b 再按 d）。
- 通知发到你最近和 @mac 私聊的房间：
  - `🔔 claude「claude-xxx」：…`：需要确认或在提问，附带选项。回复数字（如 `1`）选择，`esc` 取消；
  - `✅ claude「claude-xxx」：…`：claude 完成了一轮，附带它的回答。
- 给 claude 发话：`claude-xxx：要说的话`；只有一个会话或刚收到过通知时，可以简写为 `claude：要说的话`。
- 原理：`claude_hook.py` 注册为 Claude Code 的 hooks（`install.sh` 会自动注册；`python claude_hook.py uninstall` 移除），
  事件写入 `state/claude-events.jsonl`，文字 bot 读取后发到聊天；不在 tmux 里运行的 claude（如 `claude -p`）不会触发通知。
- Claude Code 用 Mac 上 `~/.claude_token`（`claude setup-token` 生成的长期令牌，由 `~/.zshenv` 读取）登录，仅限本人使用。
