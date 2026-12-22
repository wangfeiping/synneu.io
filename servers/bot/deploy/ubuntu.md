# @ubuntu：在运行本项目的服务器上运行

配置 `profiles/ubuntu.yaml`，账号 `@ubuntu:synneu.io`。在聊天或通话里查看这台服务器的状态，经你确认后执行操作。
这台机器存放全部密钥和数据，所以 bot 用**专用低权限用户 + systemd 沙箱**运行，不在容器里，也不用你的账号。

## 安装 / 更新

```bash
cd servers
./scripts/init.sh                          # .env 里补上 UBUNTU_BOT_*、GATEWAY_TOKEN_UBUNTU
docker compose up -d model-gateway
./scripts/create-users.sh                  # 创建 @ubuntu
sudo ./bot/deploy/install-ubuntu.sh        # 安装，结束时自动检查权限；更新代码后重新运行即可
```

卸载：`sudo ./bot/deploy/install-ubuntu.sh uninstall`（保留 `/var/lib/synneu-bot`、`/var/lib/synneu-bot-voice` 和系统用户）。

| 服务 | 系统用户 | 用途 |
|---|---|---|
| `synneu-bot` | `synneu-bot` | 文字，并向网关提供 `ubuntu.local` |
| `synneu-bot-voice` | `synneu-voice` | 接听 `@test` 的通话 |

| 位置 | 内容 | bot 的权限 |
|---|---|---|
| `/opt/synneu-bot` | 程序和 Python 环境 | 只读 |
| `/etc/synneu-bot/env`、`voice.env` | 密码和令牌，由 systemd 传给进程 | 读不到 |
| `/var/lib/synneu-bot` | 家目录、状态、命令的工作目录 | 可写（唯一的） |
| `/usr/local/lib/synneu-bot/op` | 以 root 执行的固定操作 | 只能触发 |

## 能做什么

| 工具 | 说明 | 确认 |
|---|---|---|
| `system_status` | 负载、内存、磁盘、GPU、启动失败的服务 | 否 |
| `service_status` / `service_logs` | 各容器和 Ollama 的状态、最近日志 | 否 |
| `restart_service` | 重启某个服务（不含 postgres） | **要** |
| `run_shell` | 执行命令；只读命令直接执行 | 其余**要，而且只接受文字确认**，通话里提出会请你改用文字 |

只听 `.env` 里 `TEST_USER`（`@test`）的。它的密码默认会打包进 APK，**拿到 APK 的人就能指挥 @ubuntu**，所以 APK 不要外传。

## 权限边界

- 通话端单独用一个系统用户：它有 LiveKit 密钥，能冒充任何人打电话（包括以 `@test` 身份打给 @mac），文字端执行的命令读不到它。
- 系统用户 `synneu-bot` 不属于任何其他组；安装脚本发现它在别的组里会拒绝继续。
- 沙箱里看不到 `/home`（包括 `servers/.env` 和 `data/`）和 docker；系统目录只读；不能提升权限，`sudo` 无效。
- 需要 root 的操作写死在 `deploy/ubuntu/op` 里（状态、日志、重启名单内的服务）。polkit 只允许 bot **启动** `synneu-op@<操作>` 这一种单元。
  要增加操作：同时改 `op`、`tools/linux.py`，必要时改 polkit 规则，然后重新安装。
- bot 执行的命令拿不到它自己的密码和令牌。
- 它能访问网络，包括本机没有鉴权的端口（如 Ollama 11434）。这类命令（`curl` 等）都需要你确认，确认前请看清命令。

## 审计

谁、何时、文字还是语音、执行了什么、是否确认、结果摘要：

```bash
sudo journalctl -t synneu-bot-audit        # bot 只能追加，不能修改
```

`/var/lib/synneu-bot/state/audit.jsonl` 是同样内容的副本，bot 自己可写，以系统日志为准。
运行日志：`journalctl -u synneu-bot -u synneu-bot-voice -f`。

## 测试

```bash
python bot/scripts/e2e_operator.py --bot ubuntu --only text --user test --password <密码>
python bot/scripts/e2e_operator.py --bot ubuntu --only security --other <另一个账号>:<密码> --user test --password <密码>
python bot/scripts/e2e_operator.py --bot ubuntu --only voice --gateway-token <MODEL_GATEWAY_TOKEN> --user test --password <密码>
# 语音测试共用显卡，逐个运行。--other 用来验证其他账号会被拒绝，可用 scripts/create-users.sh <用户名> 创建
```
