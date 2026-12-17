# DevCompanion

面向科研实验全生命周期的事件驱动主动感知与飞书协同智能体系统。

`dc run` 零代码侵入接管科研实验任务的四种结局（成功、失败、假死、数据/下载类任务通知），在**敏感信息不出本机**的前提下完成自动诊断、飞书卡片告警、一键降参重跑与多维表格台账沉淀。

## 项目定位与痛点

- **单卡/多机科研训练监控**：夜间挂机训练崩溃（CUDA OOM、依赖错误、脚本异常）后无人知晓，白烧机时；需要不改训练脚本、零侵入包装启动与统一结局感知。
- **免公网 IP 的飞书协同**：实验室机器通常位于内网，使用飞书长连接（WebSocket）即可完成告警推送与卡片按钮回调，无需暴露公网回调地址。
- **敏感信息不出本机**：日志、启动参数在客户端本地完成正则 + 熵/模式脱敏，服务端、数据库、飞书消息与多维表格中不出现真实密钥、密码、Token。
- **闭环处置**：失败告警卡片支持一键降参重跑（`--batch-size 64 -> 32`）与忽略/人工已阅；达到最大自动重试次数后熔断转人工，客户端自动退出；结果与排坑记录写入多维表格双视图。

## 系统架构

```mermaid
flowchart LR
    subgraph Client["本机客户端（零服务端依赖）"]
        CLI["client.cli<br/>dc run 包装器"] --> W["watcher + sanitizer<br/>脱敏 / 假死检测 / 降参重跑"]
    end

    subgraph Server["中心服务端（Docker / 单机可部署）"]
        API["FastAPI /api/v1/*<br/>Bearer Token -> SHA-256"]
        DIAG["diagnoser<br/>LLM + 规则兜底"]
        FW["feishu_worker<br/>WebSocket 长连接"]
        OW["outbox_worker<br/>失败补发 + 退避"]
        DB[("PostgreSQL<br/>users / agents / tasks<br/>task_events / bitable_outbox")]
        RD[("Redis<br/>dc: 幂等 / 心跳 / 指令队列 / 重试计数")]
    end

    FEISHU["飞书机器人<br/>单聊消息 / 交互卡片"]
    BITABLE["飞书多维表格<br/>实验结果对比 / 排坑错题本"]

    CLI -- "HTTP + Bearer Token" --> API
    API --> DB
    API --> RD
    API --> DIAG
    FW <-- "事件订阅 / 卡片回调" --> FEISHU
    FW --> DB
    FW --> RD
    OW --> DB
    OW -- "补发失败记录" --> BITABLE
    API -- "成功 / 处置归档" --> BITABLE
    FEISHU -- "卡片按钮" --> FW
    FEISHU --> BITABLE
```

## 核心工程亮点

- **客户端零服务端依赖隔离**：`client/` 仅依赖 `httpx` + `python-dotenv`，不导入数据库、Redis、飞书 SDK 或 `server/` 模块，可拷贝到任意内网训练机独立部署。
- **本地确定性脱敏**：覆盖 `sk-` 平台 Key、AWS Access Key、Bearer/Authorization、JWT、URL 参数、数据库连接串、CLI `--token` / `--api-key`、环境变量密码与内网 IP；发送 `/start`、`/finish`、`/action_result` 前统一替换为 `[REDACTED]` 并记录命中次数。
- **非阻塞假死检测**：独立后台读取线程消费子进程输出并刷新活跃时间，主循环仅做定时检查；静默超过阈值后用 Windows `taskkill /T /F` 清理进程树（非 Windows 回退 `terminate/kill`），不卡死终端。
- **任务级行锁防连点 + 卡片原地更新**：飞书每次点击产生新 `event_id`，服务端在数据库中对任务行加锁并按状态守卫拦截重复操作；回调响应同时返回 `toast` 与 `card.raw.data`，原地刷新为“已下发重启 / 已处理 / 已熔断”等状态。
- **自动降参重跑与熔断**：支持 `--batch-size 64` 与 `--batch-size=64` 改写，最小降到 `1`；Redis 计数超过 `MAX_AUTO_RETRIES` 后触发熔断、不推重启指令、推送 `abort` 让客户端退出，并写多维表格人工介入记录。
- **Outbox 最终一致性**：多维表格写入失败不阻塞主请求，落库 `bitable_outbox`（`pending/failed`、`attempts`、`last_error`）；`outbox_worker` 定时退避补发，超过最大尝试次数标记 `failed` 避免刷限流。
- **可选 LLM 诊断 + 规则兜底**：支持 DeepSeek 或本地 Ollama 等 OpenAI-compatible `/chat/completions`，超时/无 Key/非合法 JSON 时自动降级规则引擎（识别 CUDA OOM、假死、导入错误、语法错误、运行时报错）。

## 快速上手

### 1. 准备基础设施

```powershell
docker compose up -d
docker compose ps
```

### 2. 配置环境变量

复制 `.env.example` 为 `.env` 并填写自己的凭证（`.env` 已被 `.gitignore` 忽略，不要提交到 Git）：

```powershell
Copy-Item .env.example .env
```

关键配置项：`FEISHU_APP_ID`、`FEISHU_APP_SECRET`、`BITABLE_APP_TOKEN`、`BITABLE_TABLE_ID`、`POSTGRES_*`、`REDIS_*`；可选 `LLM_API_KEY`、`LLM_BASE_URL`、`LLM_MODEL`、`MAX_AUTO_RETRIES`。

### 3. 安装依赖并初始化数据库

```powershell
pip install -r requirements.txt
pip install -r server/requirements.txt
python -m server.init_db --create-demo-users
python -m server.test_infra
```

### 4. 配置飞书自建应用（最小权限）

1. 应用能力中添加「机器人」。
2. 权限管理申请并开通：
   - `im:message.p2p_msg:readonly`（接收单聊消息）
   - `im:message:send_as_bot`（以机器人身份发送消息/卡片）
   - `bitable:app`（读写多维表格）
3. 事件与回调配置：
   - 事件订阅方式选择「使用长连接接收事件」，添加 `im.message.receive_v1`
   - 回调订阅方式选择「使用长连接接收回调」，添加 `card.action.trigger`
4. 创建版本并发布；确认多维表格已把该应用添加为可编辑协作者，表头为 7 个中文列：`时间`、`任务名`、`结局状态`、`启动参数`、`Git版本`、`核心指标与原因`、`处置动作`。
5. 在飞书单聊机器人发送 `bind <你的API Token>` 完成绑定，发送 `ping` 查询绑定状态。

### 5. 启动服务

Windows PowerShell 5.1 一键脚本（仅检查、不覆盖 `.env`）：

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\start_dev.ps1
# 只打印启动命令、不自动新开窗口：
powershell -ExecutionPolicy Bypass -File .\scripts\start_dev.ps1 -NoLaunch
```

或分别在 3 个终端手动启动：

```powershell
python -m uvicorn server.main:app --host 127.0.0.1 --port 8000
python -m server.feishu_worker
python -m server.outbox_worker
```

### 6. 运行一次任务

```powershell
$env:DC_API_TOKEN='<你的API Token>'
$env:DC_AGENT_NAME='alice-agent'
python -m client.cli run -- python tests/mock_oom.py --batch-size 64
```

## 客户端独立部署示例

训练机无需数据库、Redis 或飞书密钥，只需 Python 环境和 `client/` 目录：

```powershell
pip install -r client/requirements.txt

$env:DC_SERVER_URL='http://<中心服务端IP>:8000'
$env:DC_API_TOKEN='<你的API Token>'
$env:DC_AGENT_NAME='gpu-node-01'
$env:DC_HANG_TIMEOUT='900'   # 日志静默超时（秒），默认 120

python -m client.cli run -- python train.py --batch-size 64
python -m client.cli run --hang-timeout 8 -- python tests/mock_hang.py
```

## 启用可选 LLM 诊断

默认无 Key 时使用本地规则引擎，不发起任何外部请求。启用 OpenAI-compatible 接口只需配置：

```env
# DeepSeek 示例
LLM_API_KEY=<你的 DeepSeek Key>
LLM_BASE_URL=https://api.deepseek.com/v1
LLM_MODEL=deepseek-chat

# 或本地 Ollama 示例（无需外网）
# LLM_BASE_URL=http://127.0.0.1:11434/v1
# LLM_MODEL=qwen2.5:7b
```

诊断器仅发送已脱敏的日志尾部、退出码、`failure_type` 与启动参数，超时控制在 8 秒内；请求超时、返回非合法 JSON 或 Key 缺失时自动降级规则兜底。

## 测试与离线评测

```powershell
# 语法与导入检查
python -m py_compile (Get-ChildItem server, client, tests -Recurse -Filter *.py | ForEach-Object { $_.FullName })

# 单元自检（本地逻辑 / Mock Outbox / 不向飞书发测试消息）
python -m tests.test_stage4_unit
python -m tests.test_stage5_unit

# 离线量化评测（脱敏召回 / 诊断准确率 / 假死延迟 / 幂等与熔断）
python -m tests.eval_devcompanion

# Outbox 手动补发一次并查看统计
python -m server.outbox_worker --once
```

离线评测覆盖：至少 20 条多样化脱敏样本召回率、15 条故障规则诊断的 `error_type` / `recommended_action` 准确率、2 秒短超时假死检测响应延迟、重复点击拦截率与第 3 次重试熔断触发率。

## 演示截图 / GIF

> 占位位：将实际运行录屏保存为 `docs/demo.gif`（展示飞书失败卡片、原地刷新与降参重跑），并在此替换为 `![DevCompanion 演示](docs/demo.gif)`。

## 常见问题（FAQ）

- **Windows PowerShell 终端看起来“卡住”**：Windows 控制台 QuickEdit 选中文本会暂停输出，按 `Enter` 或右键取消选中即可；可在终端属性中关闭“快速编辑模式”。后台守护进程请用独立终端窗口运行。
- **飞书没收到卡片 / 点击按钮没有反应**：检查应用是否已发布版本、是否开通 `im:message.p2p_msg:readonly` 与 `im:message:send_as_bot`、事件/回调是否使用长连接并订阅 `im.message.receive_v1`、`card.action.trigger`；确认 `feishu_worker` 已启动且飞书账号已发送 `bind <Token>`，并向 `tasks` 表写入 `failure_type` / 脱敏日志后排查。
- **多维表格没有记录**：确认 `bitable:app` 权限、应用已被添加为多维表格协作者、7 个列名完全一致；写入失败会落入 `bitable_outbox`，可执行 `python -m server.outbox_worker --once` 补发并查看统计。
- **多 Worker 争抢指令 / 重复消费**：同一个飞书应用只运行一个 `feishu_worker` 长连接；同一个 `agent_id` 的 Redis 指令队列不应被多个客户端共享，请为并发任务设置不同的 `DC_AGENT_NAME`；`outbox_worker` 建议单实例运行，避免重复补发。
- **Redis 6379 被本机其他 Redis 占用**：修改 `.env` 中 `REDIS_PORT` 并在启动 Docker/服务前保持环境变量一致即可，代码统一通过 `server/config.py` 读取，不硬编码端口。
- **假死检测误报**：大 Epoch 数据预处理可能正常静默，请按任务调整 `--hang-timeout` 或 `DC_HANG_TIMEOUT`（默认 120 秒），避免过小阈值。
