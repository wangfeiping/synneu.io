# synneu.io

一个 App，两件事：**用 Git 管理的多模态笔记**，和**自己部署的“人与 AI”私有通信网络**。

- **笔记**：文字或语音输入，存成 Markdown 文件，直接在手机上提交、推送、拉取 Git 仓库；可以朗读。
- **私有通信网络**：和 AI、和真人聊天、打语音电话。AI 是网络里的普通成员：有的只聊天，有的能操作自己所在的电脑（命令行、浏览器、鼠标），通话时还能看到它的屏幕。
- **数据在自己手里**：消息、通话和默认使用的模型都在自己的服务器上。

App 用 Flutter 开发，服务端用 Docker Compose 部署。笔记面向 Android 和 iOS；私有通信网络目前只支持 Android。

## 架构

```mermaid
flowchart TB
    subgraph phone["手机 App（Flutter）"]
        im["私有通信网络<br/>聊天、通话、屏幕"]
        notes["笔记<br/>Git 项目、朗读"]
    end
    git[("Git 远程仓库")]

    subgraph comm["通信服务（Ubuntu 服务器）"]
        tls["HTTPS 入口<br/>nginx，私有证书"]
        matrix["Synapse<br/>账号、文字消息"]
        auth["rtc-auth<br/>通话令牌、联系人"]
        livekit["LiveKit<br/>语音、屏幕画面"]
    end

    subgraph bots["AI 成员"]
        chat["@qwen @voice<br/>只聊天"]
        subgraph operators["电脑操作助手机器人"]
            ubuntu["@ubuntu<br/>操作 Ubuntu"]
            mac["@mac<br/>操作 Mac mini"]
        end
    end

    gateway["model-gateway<br/>AI 统一入口"]

    subgraph models["本地模型（Ubuntu 服务器）"]
        llm["聊天、看图<br/>Reflex4 或千问"]
        speech["语音识别、合成<br/>SenseVoice<br/>Kokoro"]
        omni["全双工语音<br/>MiniCPM-o"]
    end

    notes <--> git
    im -->|"HTTPS / WSS"| tls
    im <-->|"WebRTC 音视频"| livekit
    tls --> matrix & auth & livekit
    comm <-->|"消息、通话、屏幕"| bots
    bots --> gateway
    gateway --> models
```

除了 @mac 运行在 Mac mini 上，其余服务和 AI 都在同一台 Ubuntu 服务器上。

- **文字**走 Matrix，**通话**走 LiveKit。打电话时，rtc-auth 核对 Matrix 账号后发放通话令牌，并叫对应的 AI 来接听。
- **所有 bot 都通过 model-gateway 调用模型**，换模型只改配置。
- **能操作电脑的 AI 只听指定账号**。有风险的命令和每一次鼠标点击，都要你确认后才执行。

App 里还有一个独立的 **OpenClaw** 入口，用来连接你自己的 OpenClaw 网关，和上图的服务无关。

## 目录

```text
lib/
├── app/                 路由、主题
└── features/
    ├── project/         Git 项目：创建、提交、推送、拉取
    ├── note/            笔记的浏览和编辑
    ├── voice/           录音、语音转文字
    ├── tts/             离线朗读（sherpa-onnx）
    ├── im/              私有通信网络：聊天、联系人、通话
    └── openclaw/        OpenClaw 网关客户端
servers/
├── docker-compose.yml   全部服务
├── rtc-auth/            通话令牌、联系人
├── model-gateway/       AI 统一入口
├── bot/                 所有 AI 成员（一套代码，按配置运行）
├── speech/              语音识别、语音合成
├── duplex-ai/           全双工语音（可选）
├── tls/                 HTTPS 入口配置
└── scripts/             初始化、签发证书、打包 App、测试
docs/                    编译指南和早期开发计划
```

## 开始使用

**只用笔记**：

```bash
flutter pub get
flutter run
```

**连同私有通信网络**：先部署服务端，再打包 App。前提条件和模型下载见 [servers/README.md](servers/README.md)。

```bash
cd servers
./scripts/init.sh                          # 生成 .env、证书和各服务配置，下载语音模型
docker compose up -d --build
./scripts/create-users.sh                  # 创建账号
NO_TEST_ACCOUNT=1 ./scripts/build-apk.sh   # 打包 Android App
```

服务器地址、密码和密钥都只写在 `servers/.env` 里，不进代码仓库。

## 文档

| 文档 | 内容 |
|---|---|
| [servers/README.md](servers/README.md) | 部署、账号、端口、HTTPS、调优、已知限制 |
| [servers/bot/README.md](servers/bot/README.md) | AI 成员和操作电脑的安全规则；部署 [@mac](servers/bot/deploy/macos.md)、[@ubuntu](servers/bot/deploy/ubuntu.md) |
| [servers/model-gateway/README.md](servers/model-gateway/README.md) | 模型网关的接口和配置 |
| [docs/QUICK_GUIDE.md](docs/QUICK_GUIDE.md) | App 的编译、测试和调试 |

## 许可证

[GPL-3.0](LICENSE)
