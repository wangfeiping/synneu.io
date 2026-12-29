# bot：私有通信网络里的 AI 成员

一套代码，按 `profiles/<名字>.yaml` 运行成不同的 bot。**代码合并，进程和权限不合并**：每个 bot 有自己的 Matrix 账号、网关令牌和运行环境。

| 配置 | 账号 | 运行在 | 能做什么 |
|---|---|---|---|
| `qwen` | @qwen | Ubuntu 容器 | 只聊天（本地千问） |
| `claude` | @claude | Ubuntu 容器 | 只聊天（Claude API，付费，有每日额度） |
| `voice` | @voice | Ubuntu 容器 | 只聊天（语音通话） |
| `ubuntu` | @ubuntu | Ubuntu 本机，专用低权限用户 | 操作服务器（文字、语音），见 [`deploy/ubuntu.md`](./deploy/ubuntu.md) |
| `mac` | @mac | Mac mini 原生 | 操作 Mac、转发 Claude Code、语音，见 [`deploy/macos.md`](./deploy/macos.md) |
| `claude-code` | @claude-code | Mac mini 原生 | 直接和 Mac 上常驻的 Claude Code 对话（文字、语音），见 [`deploy/macos.md`](./deploy/macos.md) |

```
main.py             启动文字端（BOT_PROFILE 指定配置）；语音端是 python -m voice.agent start
core/               配置、Matrix、网关调用、主循环和聊天
policy/             shell：命令风险判断（safe 直接执行 / confirm 要确认 / deny 拒绝）；audit：审计日志
tools/              工具：common（登记、判断、执行）、macos、linux、display、screen_capture（连续采集屏幕）、desktop（@ubuntu 的浏览器和应用）、
                    pointer（鼠标，两个 bot 共用）、locate（看截图找位置）、verify（操作前后看画面确认）
desktop/            @ubuntu 的虚拟桌面服务（单独的系统用户运行）
agents/             操作本机：host_operator（工具循环和确认）、ZeroClaw、desktop_mcp（给 ZeroClaw 用的鼠标和截图工具）、Claude Code；connector / runners：把本机 agent 提供给网关
voice/              语音端（LiveKit Agents）：agent（通话流程，所有配置共用）、operator_agents（通话中操作本机）、screen_share（通话中看屏幕）
profiles/           各 bot 的配置
deploy/             部署脚本和说明
```

## 安全

- 能不能操作本机只看配置里的 `tools` / `brain` / `claude_code` / `agents`。都没有就是只聊天的 bot；它的镜像里**没有** `tools/`、`agents/`、`policy/`，配置写错也操作不了任何东西。
- 能操作本机但 `allowed_users` 为空、`confirm` 或 `brain` 写错、有不认识的配置项时，**拒绝启动**。
- **只听 `allowed_users` 里的账号**（现在是 `@test`）：其他人的消息、电话和邀请都不接受。
- 命令按参数级白名单判断（`policy/shell.py`）：认识的只读命令直接执行；指向密钥、密码文件的拒绝，确认了也不执行；其余都要确认。
- **确认由程序判断，不由模型判断**：
  - 文字：bot 发出“⚠️ 需要确认：…”，你回复「确认」才执行，回复「取消」放弃；发其他内容视为放弃。
  - 语音：只有在 AI 提出确认**之后**、你**最新说的一句话**里明确同意（且不含“不/别/取消”）才执行。
  - 标为 `high` 的操作（如 @ubuntu 的命令）只接受文字确认。
- 用户写明命令时（“在终端执行：…”）按原样执行，不经过模型。
- **测试阶段可以关掉确认**：在 `.env` 里设 `CONFIRM_MODE=never`，文字和语音里的操作都直接执行（包括鼠标点击：找到位置后马上点，不用先移动），仍写审计日志，`decision` 为 `auto`。能登录允许账号的人就能直接操作这台机器，测试完改回 `risky`。
- 经网关 `/v1/agents` 来的请求（不受上面的设置影响）同样要你在聊天里确认，而且必须带编号（「确认 7K2M」），避免和聊天里的其他确认混淆。
- **操作界面优先用鼠标**：能操作电脑的 bot 都按 `core/rules.py` 的规则，点按钮、开关窗口先用鼠标，试两次不行才改用命令等方式；查询信息、处理文件、打字不用鼠标。
  ZeroClaw 读的是它自己的 `AGENTS.md`，由 `deploy/zeroclaw_desktop.py` 写入。@mac 会先把目标窗口切到最前面，窗口的红黄绿按钮按窗口位置和颜色准确定位，不靠模型看图。
- **操作界面前后，程序自动看屏幕画面确认**（`tools/verify.py`，和要不要用户确认无关）：
  - 点击前放大那个位置，让视觉模型核对是不是要点的东西，不是就重找一次，还不是就不点；看不到画面时不操作；
  - 操作后比较前后画面：没有变化就告诉 AI 没有生效，有变化再判断是不是想要的结果。AI 按这个结果回答；
  - ZeroClaw 自己用命令操作界面（`osascript`、`open` 等）时，只能在做完后要求它看一次截图；查询和文件类命令不看画面。
- **鼠标点击和拖动每次都要确认**，移动和滚动不用。AI 只说要点什么，程序用聊天模型看截图找到位置，先把鼠标移过去，把画了红圈的截图发给你，你确认后才点。
  - 模型可能找错位置：确认前请看清红圈。很小的字、没有文字的图标容易错（实测 1280×800 的网页约九成准，1920×1080 的小字明显更差）。
  - 点击前会核对那个位置的画面；变了就不点，重新找、重新确认。一次确认只点一次，5 分钟内有效。
- ZeroClaw 会截断长命令，这时确认提示会注明看不到后半段。
- 「停」中断本房间正在执行的命令，连同它的子进程。
- 每个操作都写审计日志（`STATE_DIR/audit.jsonl`，Linux 上另写系统日志）。命令拿不到 bot 自己的密码和令牌。
- 模型没调用工具却声称“已执行”，或报出这台电脑的数据（如“磁盘还剩 128G”）时，程序会要求它真正调用工具并更正。
  语音里编造的话可能已经念出口，以聊天里的 🔧 执行记录为准：没有 🔧 就没有真正查过。

## 回应规则

私聊（房间里只有一个真人）每条都回应；群聊里被提到（@账号、显示名）才回应；不回应其他 AI，除非它明确提到自己。用户删除会话后（房间里没有真人了），bot 自己也退出。

## 加一个 bot

1. 新建 `profiles/<名字>.yaml`（可用的配置项见 `core/settings.py` 的 `KEYS`）；
2. 在 `model-gateway/config.yaml` 的 `clients` 里加一项，令牌放 `.env`；
3. 创建 Matrix 账号（`scripts/create-users.sh`），把用户名加进各配置的 `other_bots`（默认值在 `core/settings.py`）；
4. 要接听通话的，在配置里写 `voice.agent_name`，并加进 `docker-compose.yml` 里 rtc-auth 的 `VOICE_AGENTS`；
5. 在 `rtc-auth/ai-users.json` 里写上名称和说明，App 的联系人里就会归到 AI；
6. 只聊天的在 `docker-compose.yml` 里仿照 `qwen-bot` 加一个服务，并在 `Dockerfile` 里复制它的配置；要操作本机的必须直接运行在那台机器上。

## 测试

```bash
pip install -r requirements-operator.txt pytest
python -m pytest tests                   # 单元测试，不连接任何服务
python scripts/e2e_operator.py --help    # 端到端测试 @mac / @ubuntu
```
