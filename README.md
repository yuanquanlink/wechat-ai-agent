# WeChat AI Agent MVP (5-Layer Architecture)

[![CI](https://github.com/yuanquanlink/wechat-ai-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/yuanquanlink/wechat-ai-agent/actions/workflows/ci.yml) [![Stars](https://img.shields.io/github/stars/yuanquanlink/wechat-ai-agent?style=flat-square&color=f59e0b)](https://github.com/yuanquanlink/wechat-ai-agent/stargazers) [![License: MIT](https://img.shields.io/badge/License-MIT-22c55e?style=flat-square)](LICENSE) [![Issues](https://img.shields.io/github/issues/yuanquanlink/wechat-ai-agent?style=flat-square&color=3b82f6)](https://github.com/yuanquanlink/wechat-ai-agent/issues) [![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?style=flat-square&logo=python&logoColor=white)]() [![Docker](https://img.shields.io/badge/Docker-Ready-2496ED?style=flat-square&logo=docker&logoColor=white)]()

## Architecture Overview

```mermaid
flowchart LR
    U[WeChat / Webhook] --> B[Layer 3: Message Bridge<br/>HMAC · Dedup · Debounce]
    B --> P[Layer 1: Persona<br/>personal.md]
    B --> M[SQLite Memory<br/>Turns · Summary · Top-K]
    B --> L[Layer 2: LLM Brain<br/>DeepSeek / OpenAI / Gemini]
    L <--> T[Layer 4: Tools<br/>Time · Math · Web · Memory]
    L --> H[Layer 5: Human-like Delay<br/>Length & Style Control]
    H --> U
```


> Production-minded **WeChat AI Agent MVP** built with **Python, FastAPI/Webhook, SQLite, Docker, and OpenAI-compatible LLMs** (DeepSeek / OpenAI / Gemini).
> Features persona isolation, HMAC-SHA256 webhook verification, atomic message deduplication, debounce merging, tool calling, long-term memory, and a local Mock mode requiring zero API keys.

> **Security note**: All secrets, `.env`, local databases, and logs are excluded. Copy `.env.example` to `.env` before running.

---

# 微信 AI 机器人 MVP（Python + Webhook + SQLite + OpenAI 兼容大模型）

按照 **5 层架构** 打造的最小可行性微信 AI 私人机器人，支持本地命令行 Mock 对话、Web 控制台可视化调试，以及真实 Webhook + OpenAI / Gemini 兼容大模型接入。

## 五层架构说明

1. **人格层（`personal.md`）**：独立存放身份、说话风格、边界与关键场景 Few-Shot 示例，保存即生效，避免“客服腔”。
2. **大脑层（`app/llm.py`）**：调用 OpenAI 兼容格式接口（支持 OpenAI、Gemini OpenAI 兼容端点、DeepSeek、OneAPI 等），内置指数退避重试；每次仅拼接 `personal.md` + 历史摘要 + 关键词命中的 Top-K 长期记忆 + 最近 N 轮对话。
3. **消息层（`app/bridge.py`）**：
   - Webhook 验签（支持 `X-Webhook-Signature: sha256=...` HMAC-SHA256 与微信 `signature/timestamp/nonce` SHA1 校验）
   - 基于 SQLite `msg_id` 原子去重
   - 同用户连发消息防抖合并（Debounce，把短时间连发的几条合成一个语义回合再回复）
   - 群聊 `@` / 点名过滤（未点名不抢话）
   - 出站回复失败自动重试
4. **工具层（`app/tools.py`）**：内置当前时间查询、安全数学计算、网页链接摘要读取、长期记忆检索与写入，事实类先查再答。
5. **活人感层（`app/llm.py` & `app/bridge.py`）**：可配自然延迟、按输入篇幅匹配长度、被纠正时更新印象、不盲目反问。

---

## 目录结构

```text
.
├── .env                  # 本地运行配置（已默认开启 MOCK_LLM=true）
├── .env.example          # 配置模板
├── personal.md           # 人格设定文件
├── requirements.txt      # Python 依赖
├── cli_chat.py           # 第 1 步：本地命令行 Mock 对话入口
├── app/
│   ├── config.py         # .env 配置加载
│   ├── logger.py         # 控制台 + logs/bot.log 轮转日志
│   ├── persona.py        # personal.md 读写
│   ├── memory.py         # SQLite 去重、最近对话、摘要、长期记忆检索
│   ├── tools.py          # 工具层（时间、计算、读链接、记/查记忆）
│   ├── llm.py            # 大脑层（OpenAI 兼容接口 + 重试 + 本地 Mock）
│   ├── bridge.py         # 消息层（验签、去重、连发合并、出站重试）
│   ├── server.py         # FastAPI Webhook 与 Web 控制台后端
│   └── static/index.html # Web 控制台与微信对话模拟器
└── tests/
    └── test_bot.py       # 自动化测试
```

---

## 第一步：安装依赖并跑通本地 Mock 模式

### 1. 安装依赖

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

### 2. 命令行直接聊天（CLI Mock 模式）

默认 `.env` 中 `MOCK_LLM=true`，**无需任何 API Key** 即可先跑通全链路（记忆写入 SQLite、工具调用、连发合并、人格加载）：

```powershell
python cli_chat.py
```

内置调试命令：
- `/user wx_002`：切换模拟微信号，验证不同用户记忆隔离
- `/memory`：查看当前用户的 SQLite 摘要与长期记忆
- `/remember 我对花生过敏`：手动写入一条长期记忆
- `/burst`：模拟用户连发多条消息，合并为一个语义回合回复
- `/persona`：查看当前 `personal.md`
- `/reset`：清空当前用户记忆

### 3. 启动 Web 控制台（可选，推荐调试用）

```powershell
uvicorn app.server:app --host 127.0.0.1 --port 8000 --reload
```

浏览器访问 `http://127.0.0.1:8000`，即可：
- 在网页里模拟微信私聊 / 群聊（含 `@小满` 开关）
- 一键测试 **连发消息合并** 与 **重复 `msg_id` 去重**
- 实时查看每个用户的 SQLite 长期记忆与历史摘要
- 在线修改 `personal.md` 并即时生效、查看 `logs/bot.log`

---

## 第二步：接入真实大模型 API 与微信云端通道

### 1. 修改 `.env` 接入大模型

将 `.env` 中的 `MOCK_LLM` 改为 `false`，并填写你的 Key：

**接入 DeepSeek（推荐，性价比高且原生兼容 OpenAI 工具调用）：**
```env
MOCK_LLM=false
LLM_BASE_URL=https://api.deepseek.com/v1
LLM_API_KEY=sk-你的DeepSeek_Key
LLM_MODEL=deepseek-chat
```

**接入 OpenAI / 中转站：**
```env
MOCK_LLM=false
LLM_BASE_URL=https://api.openai.com/v1
LLM_API_KEY=sk-你的真实Key
LLM_MODEL=gpt-4o-mini
```

**接入 Google Gemini（OpenAI 兼容端点）：**
```env
MOCK_LLM=false
LLM_BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai
LLM_API_KEY=你的Gemini_API_Key
LLM_MODEL=gemini-2.5-flash
```

### 2. 接入微信消息桥（Webhook）

1. 在 `.env` 中设置强随机密钥：
   ```env
   VERIFY_SIGNATURE=true
   WEBHOOK_SECRET=换成你的高强度随机密钥
   ```
2. 如果你的云端微信通道提供主动发消息回调地址，配置：
   ```env
   WECHAT_BRIDGE_SEND_URL=https://你的微信通道网关/send
   WECHAT_BRIDGE_TOKEN=你的通道Token
   ```
   > 若通道直接读取 Webhook 响应（同步模式），可将 `DEBOUNCE_SECONDS=0`；若希望连发合并（推荐 2 秒），则通过 `WECHAT_BRIDGE_SEND_URL` 异步推回微信。

3. 本地一键跑完 **Webhook 全链路模拟联调**（验签 + 去重 + 群聊过滤 + 连发 3 条合并）：
   先启动服务（`uvicorn app.server:app --host 127.0.0.1 --port 8000`），再在另一个终端运行：
   ```powershell
   .venv\Scripts\python.exe simulate_webhook.py
   ```
   也可以用 `check_llm.py` 单独检测大模型 Key 与工具调用连通性：
   ```powershell
   .venv\Scripts\python.exe check_llm.py
   ```

---

## 第三步：运行自动化测试与生产部署

### 运行测试

```powershell
.venv\Scripts\python.exe -m pytest -v
```

### 方式 1：Docker / docker-compose 一键部署（推荐）

项目根目录已提供 [Dockerfile](Dockerfile)、[docker-compose.yml](docker-compose.yml) 与 [.dockerignore](.dockerignore)，持久化挂载 `./data`（SQLite）、`./logs`（日志）和 `./personal.md`（人格）：

```bash
# 1. 确认 .env 已填好生产密钥（MOCK_LLM=false、LLM_API_KEY、WEBHOOK_SECRET）
docker compose up -d --build

# 2. 查看运行状态与日志
docker compose ps
docker compose logs -f wechat-bot
```

### 方式 2：Ubuntu 云服务器原生部署（systemd + Nginx HTTPS）

1. 上传代码到 `/opt/wechat-bot`，创建虚拟环境并安装依赖：
   ```bash
   python3 -m venv /opt/wechat-bot/.venv
   /opt/wechat-bot/.venv/bin/pip install -r /opt/wechat-bot/requirements.txt
   ```
2. 复制并启用 [deploy/wechat-bot.service](deploy/wechat-bot.service)：
   ```bash
   sudo cp /opt/wechat-bot/deploy/wechat-bot.service /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl enable --now wechat-bot
   sudo systemctl status wechat-bot
   ```
3. 配置 [deploy/nginx-wechat-bot.conf](deploy/nginx-wechat-bot.conf) 并使用 `certbot --nginx` 启用 HTTPS，将 `https://你的域名/webhook/wechat` 填到微信云端通道后台。

### 方式 3：本地 Windows 挂机 + 内网穿透测试

如果暂时没有云服务器，可本机运行 `uvicorn app.server:app --host 127.0.0.1 --port 8000`，再用 `cloudflared tunnel --url http://127.0.0.1:8000` 或 `ngrok http 8000` 获取临时公网 HTTPS 地址填给云端通道测试。

### 安全与扩展检查清单

- 确保 `.env` 未提交到 Git（已在 `.gitignore` 与 `.dockerignore` 中排除）。
- 生产环境必须开启 `VERIFY_SIGNATURE=true` 并设置高强度随机 `WEBHOOK_SECRET`。
- 当前防抖队列在内存且使用 SQLite，部署时务必保持 **`--workers 1`**；若将来需多实例扩展，可将防抖队列迁移到 Redis。
- 定期备份 `data/bot_memory.db` 与 `personal.md`。

---

## 开发历程

- 2026-10-29 至 11-01：前身「微信私人助理与群管家」本地原型，完成消息处理核心、DeepSeek 对话、可视化工作台和个人号离线适配。
- 2026-12-14：当前五层架构的微信 AI 机器人 MVP，当天从核心、联调部署到网关适配、出站队列和个人微信桥逐步完成。
- 2026-12-22：公开发布并加入测试 CI。

- [开发历程](docs/development-history.md)

**设计文档**

- [架构设计整理](docs/design/architecture.md)

**验证记录**

- [测试记录摘要](docs/verification/test-coverage.md)

**有意思的小部分**

- [连发合并与消息去重](docs/parts/debounce-and-dedup.md)
- [出站队列与崩溃恢复](docs/parts/outbox-recovery.md)
- [前身：微信私人助理与群管家（2026-10-29 至 11-01）](docs/parts/predecessor.md)
