# @mac：在 Mac mini 上运行

配置 `profiles/mac.yaml`，以 **`@mac:synneu.io`** 的身份加入私有通信网络，用**文字或语音**操作这台 Mac 的终端和应用。
Mac 上不跑大模型：模型、语音识别和合成都经过 Ubuntu 上的 model-gateway。总体结构和安全规则见 [`../README.md`](../README.md)。

也可以完全不用 Ubuntu，只用 Gemini API（测试中，2026-12-26）：在 Mac 上安装 [`../../macos`](../../macos/README.md)（Matrix、LiveKit、rtc-auth）和
[`../../model-gateway/deploy/install-macos.sh`](../../model-gateway/deploy/install-macos.sh)（网关），`.env` 里三个地址都改成 `127.0.0.1`，并设置：

- `VISION_MODEL=vision`；
- `VOICE_LIVE_MODEL=gemini-4-live`：通话由 Gemini Live 直接听和说，要做的事转给 ZeroClaw（`voice/live_agent.py`）。任务在后台做，期间可以继续说话；
  说“停”或挂断都会停下任务。ZeroClaw 的结果原文也会发到聊天里，和 AI 转述的可以对照。

| launchd 服务 | 程序 | 作用 |
|---|---|---|
| `io.synneu.macbot.text` | `main.py` | 文字 |
| `io.synneu.macbot.voice` | `python -m voice.agent start` | 语音（agent_name `mac-ai`） |
| `io.synneu.macbot.display` | `python -m tools.display` | 显示器（物理优先，没有时用虚拟显示器） |
| `io.synneu.mouse` | `~/Applications/Synneu Mouse.app` | 替 bot 操作鼠标，权限只给它（源码 `deploy/mouse/mouse.c`，改了源码要重新授权） |
| `io.synneu.zeroclaw` | `zeroclaw daemon` | `BRAIN=zeroclaw` 时的大脑 |
| `io.synneu.claude-cli` | `scripts/claude_cli_keeper.sh` | `CLAUDE_CLI_AUTOSTART=1` 时保持一个 Claude Code 会话 |

> 为什么不用 Docker：Docker 在 macOS 上运行在 Linux 虚拟机里，控制不了宿主机的终端、应用和屏幕。所以用 Python 虚拟环境原生运行，由 launchd 开机自启。

## 能做什么（`BRAIN=local` 时的工具）

| 工具 | 说明 | 是否需要确认（默认 risky 模式） |
|---|---|---|
| `run_shell` | 在 zsh 里执行命令 | 白名单内的只读命令（`ls`、`df`、`git status`、`ps`…，参数也要在允许范围内）直接执行，涉及密钥 / 密码文件的**拒绝**，**其余都要确认**（规则见 `policy/shell.py`） |
| `open_app` / `open_url` | 打开应用 / 网址 | 否 |
| `quit_app` | 退出应用 | **是** |
| `run_applescript` | 控制应用、输入文字、按键 | **是** |
| `list_apps` / `system_status` | 运行中的应用、系统状态 | 否 |
| `screenshot` | 截屏发到聊天里；可让视觉模型描述屏幕内容 | 否 |
| `mouse_move` / `mouse_scroll` | 移动鼠标、滚动 | 否 |
| `mouse_click` / `mouse_drag` | 单击、双击、右键、拖动；先发标出位置的截图 | **是，每次** |
| `open_apps` | 列出开着的应用和窗口数 | 否 |
| `type_text` / `menu_click` | 把文字或整张表粘贴到指定位置；按路径点菜单，例如“插入 > 图表 > 二维柱形图”；前面写上应用名称会先把它切到最前面，例如“日历 > 退出” | **是，每次** |
| `list_media` | 列出“影片”文件夹里的视频、音频、图片和时长 | 否 |
| `make_video` | 用 Final Cut Pro 做视频项目：片段、字幕、转场、配乐一次排好（导入 FCPXML，放在资源库 `~/Movies/synneu.fcpbundle`） | **是，每次** |
| `find_news` | 找最近一天的新闻视频（YouTube 搜索，或 TikTok 新闻账号）和报道（Google 新闻），返回标题、来源、时间、网址 | 否 |
| `capture_news` | 在 Safari 打开一条新闻，等广告过去后录一段（带系统声音，静音时也有），没有视频就截图；存到 `~/Movies/简报素材`。要登录、同意条款时停下 | 否 |
| `read_table` | 读出 Numbers 表格的内容和公式 | 否 |
| `resize_cells` | 调整 Numbers 的列宽、行高；可以接着说“再宽一点” | **是，每次** |
| `scroll_table` | Numbers 精确滚动几行、几列 | 否 |
| `set_volume` / `notify` | 调音量、发系统通知 | 否 |

示例：“看看磁盘还剩多少空间”、“打开 Safari 访问 github.com”、“截个图看看屏幕上有什么”、“把音量调到 30”、“在 ~/code 里 git pull 一下”（需要确认）。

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

2. **Mac 上**：把 `servers/bot/` 目录拷贝到 Mac（或 clone 整个仓库），然后：
   ```bash
   cd servers/bot
   cp deploy/mac.env.example .env   # 填写 MATRIX_PASSWORD、GATEWAY_TOKEN、LIVEKIT_API_SECRET、ALLOWED_USERS
   ./deploy/install-macos.sh        # 安装 uv/Python 3.12/依赖，注册 launchd 服务并启动
   tail -f ~/Library/Logs/synneu/*.log
   ```
   卸载：`./deploy/install-macos.sh uninstall`。

   更新代码（在 Ubuntu 的 `servers/` 下）：
   ```bash
   rsync -a --exclude .env --exclude .venv --exclude state --exclude __pycache__ --exclude tests bot/ macmini:synneu/bot/
   ssh macmini 'cd ~/synneu/bot && PATH=$HOME/.local/bin:$PATH ./deploy/install-macos.sh'
   ```
   只重启 display / text / voice；ZeroClaw 在配置变化时才重启，正在运行的 Claude Code 会话不受影响。

3. **macOS 权限**（首次使用相关功能时系统会弹窗；也可以在“系统设置 → 隐私与安全性”里手动添加 `.venv/bin/python`）：
   | 权限 | 用于 |
   |---|---|
   | **本地网络（Local Network）** | **必需**：连接 Ubuntu 上的 Matrix / LiveKit / 模型网关。macOS 15+ 不授予时日志里是 `No route to host`（通过 SSH 手动运行不受限制，所以手动测试正常而 launchd 服务连不上）。授予后执行 `launchctl kickstart -k gui/$(id -u)/io.synneu.macbot.text`（voice 同理）重启 |
   | 自动化（Automation）→ 终端 | `run_shell` 在“终端”窗口里执行命令（能看到命令和输出，需要时可以在窗口里输入密码）；未授权时退回后台执行。`.env` 设 `SHOW_TERMINAL=off` 可关闭 |
   | 自动化（Automation）→ Numbers | 直接读写 Numbers（`read_table`、`type_text` 填单元格、`resize_cells`），写完读回来核对；未授权时改用鼠标，`read_table` 不可用 |
   | 自动化（Automation）→ System Events 等 | AppleScript 控制其他应用、`quit_app`、`list_apps`、`system_status` 里的“最前面的应用” |
   | 辅助功能（Accessibility；macOS 27 改名为“系统与App保护覆盖”） | 允许 **Synneu Mouse**：`mouse_*` 操作鼠标。macOS 27：点 ＋ → 最近请求里的 Synneu Mouse → **覆盖系统保护**（不要点“选取App”，那样只能控制指定的 App）。不要允许 `sshd-keygen-wrapper`。允许 `python3.12`（可选）：System Events 输入文字和按键 |
   | 屏幕录制（Screen Recording，“录屏与系统录音”） | `screenshot`、通话中“看屏幕”。允许后重启：`launchctl kickstart -k gui/$(id -u)/io.synneu.macbot.voice`（text 同理） |
   | 完全磁盘访问（可选） | 读取“文稿”“桌面”等受保护目录 |

## 鼠标

说“用鼠标点一下 XX”“把 A 拖到 B”。规则见 [`../README.md`](../README.md#安全)。Mac 锁屏时不能用。

`BRAIN=zeroclaw` 时，鼠标和截图工具由文字服务经本机 MCP（`127.0.0.1:42618`，要令牌）提供，截图发到你最近私聊 @mac 的会话。
`install-macos.sh` 会生成 `DESKTOP_MCP_TOKEN` 并在 `~/.zeroclaw/config.toml` 里登记（`deploy/zeroclaw_desktop.py`，原文件备份为 `config.toml.bak-desktop`）；
点击和拖动写在 `always_ask` 里，不要删掉，也不要加进 `auto_approve`，否则点击不再确认。

## 显示器（物理优先，没有时用虚拟显示器）

`tools/display.py` 作为 launchd 服务 `io.synneu.macbot.display` 常驻，每 2 秒检查一次：

| 情况 | 处理 |
|---|---|
| 接了物理显示器 | 以物理显示器为目标，并保证它是**主显示器**（菜单栏所在、新窗口默认打开的屏幕）；如果之前创建过虚拟显示器则释放 |
| 物理显示器休眠（节能，仍然连着） | 不切换；`open_app` / `open_url` / `run_applescript` / `screenshot` 前先唤醒它，让你看到操作、截图不是黑的 |
| 没有物理显示器（拔线、关电源、切换输入，持续 6 秒以上） | 创建一个 1920×1080 的虚拟显示器作为主显示器，应用照常打开、截图照常可用；可以用 macOS“屏幕共享”远程看它 |
| 同时有物理和其他虚拟显示器（如屏幕共享） | 仍以物理显示器为主显示器；`open_app` / `open_url` 打开后把跑到其他屏幕上的窗口挪回目标显示器（需要“辅助功能”权限） |

- 区分方法：物理显示器有 EDID（厂商号非 0）并报告实际尺寸；虚拟显示器尺寸为 0。例外：没接显示器时 macOS 自己生成的虚拟屏幕也报告尺寸，按厂商号 / 型号（`unkn` / `virt`）识别为虚拟。
- `screenshot` 只截主显示器；`system_status` 会列出显示器及目标。
- 查看：`.venv/bin/python -m tools.display status`；日志 `~/Library/Logs/synneu/io.synneu.macbot.display.log`。
- 不想要虚拟显示器：`.env` 里设 `VIRTUAL_DISPLAY=off`；分辨率用 `VIRTUAL_DISPLAY_SIZE=2560x1440` 修改。
- 虚拟显示器用 CoreGraphics 的 `CGVirtualDisplay`（DeskPad、BetterDisplay 同款机制），服务停止即消失。

## 使用

- App →“新聊天”→ **Mac mini**：文字指令。
- 在和 Mac mini 的会话里点 📞：rtc-auth 看到房间里有 `@mac`，会派发 `mac-ai`，用语音操作 Mac。通话记录、执行的命令、截图都会写回这个会话。
- **看屏幕**：通话中点 App 的“看屏幕”，或说“给我看屏幕 / 关掉屏幕”，实时查看主显示器的画面（最高 1080p、每秒 12 帧，可全屏、双指放大）。
  只能看，不能在画面上点，要点什么就告诉 AI；默认关闭，挂断或断线就停，断线恢复后 App 会自动重新打开；只有 `ALLOWED_USERS` 里的账号收得到画面。
  看屏幕期间显示器保持点亮；Mac 已锁屏时只能看到锁屏界面，AI 会提醒先解锁。
  首次使用时 macOS 还会弹出“python3.12 正在请求绕过系统…直接访问屏幕和音频”，点“允许”；系统以后可能再次询问。
  打开、停止都会写进会话和 `state/audit.jsonl`。画面会带出屏幕上的一切（通知、密码、聊天），看的时候请留意。
  `.env` 里 `SCREEN_SHARE=off` 关闭这个功能；`SCREEN_SHARE=test` 传测试图案，不需要屏幕录制权限，用来检查链路。
- **电脑声音**：看屏幕时点“电脑声音”，在手机上听这台 Mac 正在播放的声音（Mac 静音时也有），默认关闭；AI 说话时自动调低，关掉画面时一起停。
  通知音等电脑上的所有声音都会传过来。外放时 AI 可能把视频里的话当成你说的：戴耳机，或者先把麦克风静音。现在只有 Mac 支持。
- 群聊里 `@mac` 才会回应。

## 配置项

见 `mac.env.example`。常用的几项：

| 变量 | 默认 | 说明 |
|---|---|---|
| `ALLOWED_USERS` | — | **必填**，允许下指令的账号：`@test:synneu.io` |
| `LLM_MODEL` | chat-default | 逻辑模型名；换 `qwen3.5:35b` 工具调用更可靠，但更慢 |
| `VISION_MODEL` | vision | 截图描述 |
| `CONFIRM_MODE` | risky | risky / always / never（都不确认，仅测试用；文字和语音都生效） |
| `WORK_DIR` | ~ | 终端命令的工作目录 |

## 测试

```bash
# 在 Mac 上（或任何能访问服务器的机器）：
.venv/bin/python scripts/e2e_operator.py --user test --password <密码> --gateway-token <MODEL_GATEWAY_TOKEN>
# --only text / --only voice 只跑一部分，两部分可以同时运行；BRAIN=zeroclaw 时加 --zeroclaw
# Mac 上同时只能稳定接听一通电话，不要并行跑多个语音测试
```

加 `--only screen` 只测通话中“看屏幕”。

依次验证：只读命令直接执行 → 写文件要求确认 →「确认」后执行 →「取消」后不执行 → 语音通话派发 mac-ai → 语音提问后它调用终端并用语音回答。

2026-12-23 在 Mac mini 上（`BRAIN=zeroclaw`）文字、语音、Claude Code 转发全部通过；`BRAIN=local` 时的打开应用、AppleScript、截图还没有在真实 Mac 上实测。

注意：测试会用 `@test` 私聊 @mac，之后 Claude Code 的通知会发到测试房间；在你自己的会话里给 @mac 发一条消息即可改回来。

## 直接和 Claude Code 对话（@claude-code）

联系人 **Claude Code**：文字和电话都直接接到常驻的 claude 会话（`CLAUDE_CLI_AUTOSTART=1` 的 `claude-cli`），不经过 @mac 和 ZeroClaw。和终端、手机 Claude App（Remote Control）里是同一个对话。

- 文字：发什么就送什么，可以多行，也可以用 `/clear`、`/compact` 等命令。Claude 提问或要确认时回复数字，`esc` 取消；「停」中断。这时发其他文字不会送进去，免得回车选中默认的“同意”。
- 电话：Gemini Live 负责听和说（要设置 `VOICE_LIVE_MODEL`），把话转给 Claude，再转述回答；完整回答发到聊天里。批准说“确认 / 取消”，选项说“第几个”。挂断不会中断 Claude。
- 在终端或 Claude App 里说的，回答也会发到这里；这个会话不再转发给 @mac，其他 tmux 会话照旧。
- 它能做什么由 claude 自己的权限模式决定（现在是 auto，大多数操作不问），`CONFIRM_MODE` 管不到。只听 `ALLOWED_USERS`。

安装：在 `server/` 运行 `install.sh` 建好账号后，把 `deploy/claude-code.env.example` 复制为 `bot/.env.claude-code`（权限 600），填上 `server/.env` 的 `CLAUDE_BOT_PASSWORD`，再运行 `install-macos.sh`。
服务是 `io.synneu.claudebot.text` 和 `io.synneu.claudebot.voice`，状态在 `state/claude-code/`。

## 在 tmux 里运行的 Claude Code

bot 可以转发 tmux 里 claude 的提问、确认和每轮的回答，你在聊天里直接回复（不经过模型，直接送进对应的会话）。

- 启动会话：`scripts/claude_session.sh claude-xxx [目录]`（目录默认 `~/claude-work/claude-xxx`；会话名以 `claude` 开头）。
  在 Mac 上查看：`tmux attach -t claude-xxx`（离开但保持运行：Ctrl-b 再按 d）。
- 通知发到你最近和 @mac 私聊的房间：
  - `🔔 claude「claude-xxx」：…`：需要确认或在提问，附带选项。回复数字（如 `1`）选择，`esc` 取消；
  - `✅ claude「claude-xxx」：…`：claude 完成了一轮，附带它的回答。
- 给 claude 发话：`claude-xxx：要说的话`；只有一个会话或刚收到过通知时，可以简写为 `claude：要说的话`。
- 原理：`agents/claude_hook.py` 注册为 Claude Code 的 hooks（`install-macos.sh` 会自动注册；`python agents/claude_hook.py uninstall` 移除），
  事件写入 `state/claude-events.jsonl`，文字 bot 读取后发到聊天；不在 tmux 里运行的 claude（如 `claude -p`）不会触发通知。
- Claude Code 用 Mac 上 `~/.claude_token`（`claude setup-token` 生成的长期令牌，由 `~/.zshenv` 读取）登录，仅限本人使用。
