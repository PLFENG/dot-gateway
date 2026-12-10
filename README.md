# Dot Gateway

[中文](#中文) · [English](#english)

把网页版 ChatGPT 的 `dot` 会话封装成一个**本地 HTTP 网关**，让任意 AI Agent（Claude Code、Cursor、Trae、Codex 等）通过标准 OpenAI / Anthropic 协议调用它，并支持让云端模型**回调本机执行工具**（文件读写、进程、命令行、技能、MCP）。

它不依赖官方付费 API，也不需要单独申请密钥——用你自己的网页账号登录态即可。

---

## 中文

### ⚠️ 实验性声明

这是一个**实验性（experimental）项目**，不是官方产品，也不是官方 API：

- 它依赖网页版服务的登录态与内部接口，这些接口**可能随时变更**，变更后会失效，需要跟进修正。
- 请只用于你**自己拥有并合法使用**的账号，遵守对应服务条款，控制调用频率。
- 项目作者不对账号状态、额度消耗或任何后果负责；使用时请自行评估风险。

### ✨ 特性

- **免费（Free）**：走账号自带的网页额度，不调用付费 API，无需单独付费密钥。
- **不接码（No SMS verification）**：不需要手机号或短信验证码注册/验证，直接用你浏览器里已有的网页登录态（Cookie 或 AccessToken）导入即可。
- **本地工具调用（Local tool calling）**：云端模型通过 `dynamicTools` 回调本机执行工具——文件读写、进程管理、命令行、技能库（SKILL.md）、MCP 服务器，让云端"大脑"操作本机。
- **多协议兼容**：OpenAI `/v1/chat/completions`、`/v1/responses`，Anthropic `/v1/messages`，MCP stdio 适配器。
- **多通道**：`aeon`（ASB 云线程）、`webdot`（网页 WSS）、房间文本、桥接网关，可按额度/能力切换。
- **便携分发**：内置 Python + Electron + 运行库，整文件夹复制到任意 Windows 新设备即可运行，无需安装环境。

### 🏗️ 架构

```
AI Agent (Claude Code / Cursor / Codex / ...)
        │  OpenAI / Anthropic 协议
        ▼
dot_agent_gateway.py  (本机 HTTP 网关 127.0.0.1:8765)
        │  网页登录态 Cookie + Bearer JWT
        ▼
网页版 dot / aeon_child 云线程  ──dynamicTools──▶  本机工具执行环
                                                   (fs / shell / process / skills / MCP)
```

### 🚀 快速开始

#### 方式 A：源码运行

需要 Python 3.11+（依赖：`websocket-client`、`python-docx`、`pypdf`、`lxml`）：

```bash
pip install websocket-client python-docx pypdf lxml
cp gateway_config.example.json gateway_config.json
python dot_agent_gateway.py --config gateway_config.json
```

打开桌面界面（可选）：

```bash
cd desktop
npm install
npm start
```

#### 方式 B：便携包（推荐给新设备）

```bash
python build_portable.py
```

生成的 `dist/DotGatewayPortable/` 内置了 Python、Electron、VC++ 运行库和全部依赖，双击 `启动Dot网关桌面端.bat` 即可，可整体复制到任意路径/任意 Windows 设备。

#### 首次导入凭证

1. 打开桌面界面右上角「设置」页
2. 在「订阅凭证导入」中粘贴网页版 AccessToken 或 Cookie，点击导入
3. 网关自动拉取账号、房间、套餐与可用模型，写入 `jwt_current.txt` / `gateway_config.json`
4. 回到「概览」页，模型列表即为当前账号可用模型

> 凭证只保存在你本机，不会随仓库或分发包提供，也不会上传到任何地方。

### 📡 HTTP API

默认监听 `127.0.0.1:8765`，鉴权用 `gateway_config.json` 里的 `api_key`（请求头 `Authorization: Bearer <api_key>`）。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/health` | 健康检查（未导入凭证时返回 503） |
| GET | `/v1/models` | 可用模型列表 |
| POST | `/v1/chat/completions` | OpenAI 聊天协议，支持多轮、流式、`<通道>:<模型>` 直通 |
| POST | `/v1/responses` | OpenAI Responses API 门面 |
| POST | `/v1/messages` | Anthropic Messages 协议（Claude Code 等） |
| POST | `/v1/agent` | dot 当大脑，多轮工具调用（`-agent` 后缀启用本机工具） |
| POST | `/v1/aeon` | aeon_child 云线程 + dynamicTools 本机执行 |
| POST | `/v1/webdot` | 网页 dot WSS + native 工具，支持图片/文档输入 |
| POST | `/v1/auth/import` | 导入 AccessToken / Cookie |
| POST | `/v1/send` / `/v1/task` | 只发送 / 发送并等待回复 |
| POST | `/v1/local/read\|write\|list\|sysinfo\|open` | 本机文件与系统操作 |

完整接口说明见 `dot_agent_gateway.py` 顶部注释。

### 🔧 配置

复制 `gateway_config.example.json` 为 `gateway_config.json` 后按需修改：

- `listen`：监听地址，默认 `127.0.0.1:8765`
- `api_key`：本地调用鉴权密钥
- `proxy`：业务代理，默认空（直连）
- `agent_backend`：`webdot`（默认）或 `room`
- `skills_dirs`：技能目录（留空则扫描常见位置）
- `mcp_servers`：MCP 服务器表
- `allow_shell` / `allow_roots`：本机工具权限控制

### 📸 功能截图

> 以下截图中的房间 ID、API Key、线程 ID 等敏感字段已打码。

| 概览：网关状态 / 可用模型 / 健康检查 | 日志：aeon 通道与本机工具调用 |
|---|---|
| ![概览](docs/screenshots/01-overview.png) | ![日志](docs/screenshots/02-log.png) |

| 模型下拉：通道直通模型名 | 外部客户端接入：对话与工具调用 |
|---|---|
| ![模型列表](docs/screenshots/03-models.png) | ![外部客户端](docs/screenshots/04-external-client.png) |

### 🔐 安全说明

- 网关默认只监听 `127.0.0.1`，仅本机可访问；请勿暴露到公网。
- `allow_roots: ["*"]` + `allow_shell: true` 表示本机工具可全盘读写、执行命令——这是"本地工具调用"能力的必要权限，请了解其含义后再开启。
- 仓库中**不含任何真实凭证**：`gateway_config.example.json` 为占位模板，`cookies.txt` / `jwt_current.txt` 需你自己导入生成；截图中的房间号、API Key、线程 ID 均已打码。

### 📁 项目结构

```
dot_agent_gateway.py      主网关（HTTP 服务 + 各通道 + 本机工具环）
dot_bridge_gateway.py     零依赖消息桥接网关
dot_gateway_mcp.py        MCP stdio 适配器
build_portable.py         便携分发包构建脚本
desktop/                  Electron 桌面端源码
gateway_config.example.json  配置模板（无凭证）
```

### 🤝 贡献

欢迎提交 Issue 和 PR。接口变更、新通道、bug 修复都欢迎。提交前请确保不夹带任何真实凭证。

---

## English

A **local HTTP gateway** that wraps the web `dot` session, letting any AI agent (Claude Code, Cursor, Trae, Codex, ...) call it via standard OpenAI / Anthropic protocols — and lets the cloud model **call back into your machine to run tools** (file I/O, processes, shell, skills, MCP).

No paid API key required — it runs on your own web account session.

### ⚠️ Experimental

This is an **experimental**, unofficial project. It relies on web-session internals that may change at any time. Use only with accounts you own and are entitled to use, respect the service terms, and keep call rates reasonable. The author is not responsible for account state, quota usage, or any consequences.

### Features

- **Free** — uses your account's existing web quota, no paid API.
- **No SMS verification** — no phone number or SMS code; import the Cookie/AccessToken already in your browser.
- **Local tool calling** — the cloud model calls back via `dynamicTools` to run file I/O, shell, processes, skills and MCP on your machine.
- **Multi-protocol** — OpenAI `/v1/chat/completions`, `/v1/responses`, Anthropic `/v1/messages`, MCP stdio.
- **Portable** — bundles Python + Electron + VC++ runtime; copy the folder to any new Windows device and run.

### Quick start

```bash
pip install websocket-client python-docx pypdf lxml
cp gateway_config.example.json gateway_config.json
python dot_agent_gateway.py --config gateway_config.json
```

Or build the portable bundle: `python build_portable.py`, then double-click `启动Dot网关桌面端.bat`.

On first run, import your AccessToken/Cookie in the desktop app's Settings page. Credentials stay on your machine and are never included in this repo.

### Security

- Listens on `127.0.0.1` only — do not expose it publicly.
- `allow_roots: ["*"]` + `allow_shell: true` grant full local file/shell access, required for local tool calling. Understand this before enabling.
- No real credentials are included in this repository.

### License

MIT — see [LICENSE](LICENSE).
