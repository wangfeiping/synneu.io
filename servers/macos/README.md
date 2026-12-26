# 在 Mac 上运行通信服务（不用 Docker）

Matrix（Synapse + SQLite）、LiveKit、rtc-auth 和 HTTPS 入口（Caddy），由 launchd 开机自启。不依赖其他机器，和 docker-compose.yml 那套是两个独立的服务器：账号、聊天记录互不相通。

```bash
# 在有根证书签名密钥（data/tls/ca/ca.key）的机器上：
./scripts/tls-mac.sh <ssh 主机> <Mac 的局域网 IPv4>...     # 签发证书；IP 变了要重新运行
rsync -a macos/ <ssh 主机>:synneu/server/
rsync -a --exclude .venv --exclude __pycache__ rtc-auth <ssh 主机>:synneu/server/
# 在 Mac 上（第一次要编译 Synapse 和 LiveKit，需要 Xcode 命令行工具和 uv）：
cd ~/synneu/server && ./install.sh
```

App 登录页展开“服务器地址”，填 `https://<Mac 的 IP>:50010` 和 `https://<Mac 的 IP>:50011`。用户名和密码是 Mac 上 `~/synneu/server/.env` 的 `TEST_USER`、`TEST_PASSWORD`。

| 端口 | 用途 | 谁能访问 |
|---|---|---|
| 50010–50012 TCP | HTTPS：Matrix、rtc-auth、LiveKit 信令 | 局域网（只监听 IPv4） |
| 50020–50100 UDP | 通话的声音和画面 | 局域网（只用 IPv4） |
| 50000–50002 TCP | 上面三项的明文端口 | 只有本机 |

Mac 有公网 IPv6 地址，监听 IPv6 就等于对互联网开放，所以这里都只用 IPv4。

- 在外面用（Tailscale）：先 `./build.sh tailscale`，再 `sudo ./install-tailscale.sh`（在 `scripts/` 里，要一起传过来），它是系统服务，不登录桌面也会启动。然后用 `tls-mac.sh` 重新签证书（带上局域网和 Tailscale 两个地址），运行 `./install.sh`。手机打开 Tailscale，App 里填 Tailscale 地址；在家也可以一直用这个地址。
- IP 变了：重新签证书，改 `.env` 的 `LAN_IP`，再运行 `./install.sh`。最好在路由器上固定 IP。
- 数据在 `data/`，密钥在 `.env`，日志在 `~/Library/Logs/synneu/`。`build/` 只在编译时用，可以删掉。
- 停用：`./install.sh uninstall`（数据保留）。
