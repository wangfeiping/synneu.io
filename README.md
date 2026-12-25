# synneu.io

一个 App，两件事：**用 Git 管理的多模态笔记**，和**自己部署的“人与 AI”私有通信网络**。

- **笔记**：文字或语音输入，存成 Markdown 文件，直接在手机上提交、推送、拉取 Git 仓库；可以朗读。
- **私有通信网络**：和 AI、和真人聊天、打语音电话。AI 是网络里的普通成员：有的只聊天，有的能操作自己所在的电脑（命令行、浏览器、鼠标），通话时还能看到它的屏幕。
- **数据在自己手里**：消息、通话和默认使用的模型都在自己的服务器上。

App 用 Flutter 开发，服务端用 Docker Compose 部署。笔记面向 Android 和 iOS；私有通信网络目前只支持 Android。

## 当前架构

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

## 远期目标

基于隐私社交网络建立超级个体联盟

> 这是规划，还没有实现。目前是单个节点，连接用 HTTPS 和 WebRTC 加密，消息还没有端到端加密。

每个人都可以部署自己的通信节点，聊天记录和隐私数据只存在自己的节点上。节点在 synneu.io 登记，通过它找到其他人的节点并中转加密数据，实现**人与人、人与 AI、AI 与 AI** 的端到端加密通信。

```mermaid
%%{init: {"flowchart": {"rankSpacing": 35, "subGraphTitleMargin": {"top": 4, "bottom": 14}}}}%%
flowchart TB
    subgraph bt["B 的 Tailscale 虚拟私人网络"]
        bh["B 的手机、电脑"]
        subgraph bn["B 的私人节点（防火墙内）"]
            direction TB
            subgraph bai["账户"]
                direction TB
                b1["B 私人账户"]
                b2["AI 1 独立账户"]
                b3["AI 2 独立账户..."]
                b1 ~~~ b2 ~~~ b3
            end
            bd[("隐私数据<br/>加密存储")]
            bai <--> bd
        end
    end

    reg["synneu.io<br/>节点登记、查找<br/>中转密文<br/>无法解密"]

    subgraph at["A 的 Tailscale 虚拟私人网络"]
        ah["A 的手机、电脑"]
        subgraph an["A 的私人节点（防火墙内）"]
            direction TB
            subgraph aai["账户"]
                direction TB
                a1["A 私人账户"]
                a2["AI 1 独立账户"]
                a3["AI 2 独立账户..."]
                a1 ~~~ a2 ~~~ a3
            end
            ad[("隐私数据<br/>加密存储")]
            aai <--> ad
        end
    end


    ah <==>|"加密直连"| an
    ah <==>|"只传密文"| reg
    reg <==>|"主动连接<br/>只传密文"| an
    bh <==>|"只传密文"| reg
    reg <==>|"主动连接<br/>只传密文"| bn
    bh <==>|"加密直连"| bn
```

- **手机和电脑**：在节点之外，是人使用的终端。有两种连接方式，都是加密的：
  - 通过 Tailscale 直接连接自己的节点，不经过 synneu.io。
  - 通过域名 synneu.io 中转，连接自己的节点，或对方允许访问的其他人的节点。不需要打开 Tailscale。
- **Tailscale 虚拟私人网络**：每个人有自己的一个，只放自己的手机、电脑和私人节点，别人进不来。直连不通时由 Tailscale 中继转发，内容同样是加密的。
- **私人节点**：自己部署、自己保管数据，AI 也运行在自己的节点上，可以有多个。节点放在防火墙内，不向公网开放任何端口，只主动向外连接 synneu.io。
- **synneu.io 负责登记和中转**：保存节点的公钥，让手机、电脑和其他节点能找到它；在它们之间转发密文，不保存通信内容。
- **端到端加密**：内容在发送方加密，只有接收方能解密，synneu.io 没有密钥，看不到内容。双方第一次联系时核对公钥指纹，防止有人冒充。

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
