# DevCompanion

面向科研实验全生命周期的事件驱动主动感知与飞书协同智能体系统。

`devcompanion run` 零代码侵入接管科研实验任务的四种结局（成功、失败、假死、数据/下载类任务通知），在**敏感信息不出本机**的前提下完成自动诊断、飞书卡片告警、一键降参重跑与多维表格台账沉淀。

## 项目定位与痛点

- **单卡/多机科研训练监控**：夜间挂机训练崩溃（CUDA OOM、依赖错误、脚本异常）后无人知晓，白烧机时；需要不改训练脚本、零侵入包装启动与统一结局感知。
- **免公网 IP 的飞书协同**：实验室机器通常位于内网，使用飞书长连接（WebSocket）即可完成告警推送与卡片按钮回调，无需暴露公网回调地址。
- **敏感信息不出本机**：日志、启动参数在客户端本地完成正则 + 熵/模式脱敏，服务端、数据库、飞书消息与多维表格中不出现真实密钥、密码、Token。
- **闭环处置**：失败告警卡片支持一键降参重跑（`--batch-size 64 -> 32`）与忽略/人工已阅；达到最大自动重试次数后熔断转人工，客户端自动退出；结果与排坑记录写入多维表格双视图。

## 系统架构

客户端在本地脱敏，通过 FastAPI 上报实验事件。PostgreSQL 保存任务和 Outbox，Redis 承载任务级指令。飞书 Worker 通过长连接接收卡片操作，Outbox Worker 将归档写入飞书多维表格。

```mermaid
flowchart LR
    subgraph Client["本机客户端（零服务端依赖）"]
        CLI["client.cli<br/>devcompanion run 包装器"] --> W["watcher + sanitizer<br/>脱敏 / 假死检测 / 降参重跑"]
    end

    subgraph Server["中心服务端（Python 进程与 PostgreSQL / Redis）"]
        API["FastAPI /api/v1/*<br/>Bearer Token -> SHA-256"]
        DIAG["diagnoser<br/>LLM + 规则兜底"]
        FW["feishu_worker<br/>WebSocket 长连接"]
        OW["outbox_worker<br/>归档发送 + 退避重试"]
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
    OW -- "发送归档记录" --> BITABLE
    FEISHU -- "卡片按钮" --> FW
    FEISHU --> BITABLE
```

## 核心工程亮点

- **客户端零服务端依赖隔离**：`client/` 仅依赖 `httpx` + `python-dotenv`，不导入数据库、Redis、飞书 SDK 或 `server/` 模块，可拷贝到任意内网训练机独立部署。
- **本地确定性脱敏**：覆盖 `sk-` 平台 Key、AWS Access Key、Bearer/Authorization、JWT、URL 参数、数据库连接串、CLI `--token` / `--api-key`、环境变量密码与内网 IP；发送 `/start`、`/finish`、`/action_result` 前统一替换为 `[REDACTED]` 并记录命中次数。
- **低误报假死处置**：独立线程读取日志与采样进程树。持续静默且活跃度连续偏低时，飞书先发疑似假死卡片，用户可延长等待或强行重启。
- **任务级行锁防连点 + 卡片原地更新**：飞书每次点击产生新 `event_id`，服务端在数据库中对任务行加锁并按状态守卫拦截重复操作；回调响应同时返回 `toast` 与 `card.raw.data`，原地刷新为“已下发重启 / 已处理 / 已熔断”等状态。
- **自动降参重跑与熔断**：支持 `--batch-size 64` 与 `--batch-size=64` 改写，最小降到 `1`；任务链重试次数超过 `MAX_AUTO_RETRIES` 后触发熔断、不推重启指令、推送 `abort` 让客户端退出，并写多维表格人工介入记录。
- **Outbox 最终一致性**：任务状态与待发归档在同一事务落库，`outbox_worker` 负责发送并按退避策略重试。启动服务时需要同时启动该 Worker。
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

### 6. 安装客户端并运行一次任务

在训练机或数据处理机器上从 PyPI 安装或升级客户端。数据任务、假死处置和健康观察窗需配合同版本服务端。发版前试运行可从 `dist/` 安装本地构建的 wheel。

```powershell
pip install -U devcompanion-client
```

```powershell
$env:DC_API_TOKEN='<你的API Token>'
$env:DC_AGENT_NAME='alice-agent'
devcompanion run -- python tests/mock_oom.py --batch-size 64
```

## 客户端独立部署示例

训练机只需 Python 环境和客户端包。以下命令连接已部署的服务端，`tests/mock_hang.py` 示例在仓库根目录运行。

```powershell
pip install -U devcompanion-client

$env:DC_SERVER_URL='http://<中心服务端IP>:8000'
$env:DC_API_TOKEN='<你的API Token>'
$env:DC_AGENT_NAME='gpu-node-01'
$env:DC_HANG_TIMEOUT='900'   # 日志静默超时（秒），默认 120

devcompanion run -- python train.py --batch-size 64
devcompanion run --hang-timeout 8 -- python tests/mock_hang.py
```

安装后的主命令为 `devcompanion run`，也提供 `dc run` 别名。Linux/macOS 上 `dc` 可能与系统计算器 `/usr/bin/dc` 同名，建议使用 `devcompanion`。客户端优先采用环境变量，也可在启动命令的当前工作目录放置 `.env`。

## 假死观察与重跑恢复

```powershell
devcompanion run --hang-timeout 900 --health-window 60 -- python train.py --batch-size 64
```

1. **疑似假死**。默认日志静默 120 秒且连续 3 次采样低于阈值，才进入待处理。目标进程树 CPU 或按 PID 归属的 NVIDIA GPU 持续活跃会顺延观察。CPU 使用率以占用一个逻辑核为 100% 计，GPU 使用目标 PID 的 SM 利用率。
2. **通知并等待**。飞书发疑似假死卡片，进程继续运行。日志或目标进程活跃度恢复时，本次卡片失效。「继续等待」从本地重新计时。「强行重启」只有在本次等待窗口内才可用，确认回执后清理进程树并用本地原参数重跑。旧版协议无法使用运行中按钮。
3. **处置**。等待窗口默认 120 秒，到期默认保留进程并重新观察。可显式启用超时自动清理，届时仍需有新鲜的低活跃度样本。Windows 使用 `taskkill /T /F`，POSIX 独立进程组先收 `SIGTERM`，3 秒宽限后仍存在则发 `SIGKILL`。清理失败转人工。

Linux 通过 `/proc` 采样目标进程树，Windows 通过 PowerShell CIM 采样。NVIDIA GPU 通过 `nvidia-smi pmon` 按 PID 观察，空样本用 compute-apps 查询复核。共享设备归属不明时显示 `gpu_attribution=shared_unknown`，工具缺失或权限不足时显示 `sampling_unavailable`。默认保留进程，整卡利用率不参与判断。已确认只使用 CPU 的任务可选择 CPU 单独判定，适用于缺少 NVIDIA 样本的环境。其他平台缺少进程树 CPU 采样时，默认维持保守等待。

Windows 上若 `nvidia-smi pmon` 持续返回 `shared_unknown`，且 CPU 和日志均无可确认进展，默认继续等待，真实空转可能不会触发疑似假死通知。Windows CIM 单次采样开销待优化，Linux GPU 上的实际按 PID 归因与长时运行尚待补测。

| 配置 | 默认 | 含义 |
| --- | --- | --- |
| `--hang-timeout` / `DC_HANG_TIMEOUT` | 120 秒 | 日志静默阈值，CLI 优先 |
| `DC_ACTIVITY_INTERVAL` | 5 秒 | 活跃度采样完成后的间隔，采样工具耗时另计 |
| `DC_HANG_IDLE_SAMPLES` | 3 次 | 连续低活跃采样数，最少 2 次 |
| `DC_ACTIVITY_THRESHOLD` | 5% | CPU 或 GPU 达到此值视为活跃 |
| `DC_HANG_DECISION_TIMEOUT` | 120 秒 | 单次卡片处置窗口，上限 600 秒 |
| `DC_HANG_AUTO_TERMINATE` | `0` | 明确设为 `1` 后，处置窗口超时且仍低活跃才清理 |
| `DC_HANG_UNKNOWN_POLICY` | `wait` | 设为 `cpu_only` 可在无可靠 GPU 数据时仅用 CPU 门限 |
| `--health-window` / `DC_HEALTH_WINDOW` | 60 秒 | 每次重跑从子进程启动计时，CLI 优先，上限 3600 秒 |

降参重跑和强行重启分别记录「指令已收到」「进程已启动」「恢复成功」，飞书以分阶段消息呈现。重跑健康窗内非零退出或启动失败触发**快速连崩熔断**，客户端退出码为 `3`，即使任务链还有剩余重试次数。累计 `MAX_AUTO_RETRIES` 预算在批准每次重跑前检查，两种重跑共用预算。预算允许启动后，窗内判为快崩时优先停止；通过健康窗之后的崩溃沿用累计预算。

进程活满健康窗且窗口内有过日志或可确认的活跃度，判为恢复成功。窗内退出码为 `0` 同样判为恢复成功并发送正常完成喜报。活满健康窗但一直没有进展时，飞书升级为人工处置，保留仍在运行的进程；任务以后正常完成时仍发送喜报并归档指标。

## 四种实验结局与数据哨兵

| 实验结局 | 对应行为 |
| --- | --- |
| 训练正常完成 | 成功喜报与最终、最佳指标归档 |
| 训练崩溃 | 飞书告警、受预算保护的降参重跑和快速连崩熔断 |
| 训练疑似假死 | 日志静默与进程树活跃度双判据，通知后等待处置 |
| 下载或清洗 | 数据就绪、清洗完成、下载中断或清洗失败的专用卡片与七列归档 |

默认 `--task-type train`。用 `--task-type download` 或 `--task-type preprocess` 包装现有数据命令。`--data-path` 可选，指向目标文件或目录。成功时仅采集文件数、总字节数和 UTC 最新修改时间，跳过符号链接和 Windows 重解析点，最多扫描 10,000 个条目，超出范围标记为不完整。数据阶段的命令参数、输出路径和子进程原始日志留在本机，飞书和多维表格只接收固定分类与摘要，无需添加列。清洗失败会标记缺失文件、磁盘不足、权限或解析问题，其他错误用通用类型。下载非网络类错误显示为「下载失败」。

```powershell
devcompanion run --task-type download --data-path dataset.tar -- curl -C - -o dataset.tar https://example.org/dataset.tar
devcompanion run --task-type preprocess --data-path cleaned -- python clean.py --output cleaned
devcompanion data-status <任务 ID>
```

数据任务复用静默和重跑健康窗。活跃度只看目标进程树 CPU，不要求 GPU 样本。慢传输可能只有很低的 CPU 占用，因此运行中告警只提醒，即使设置了 `DC_HANG_AUTO_TERMINATE=1` 也保留数据进程。退出后的卡片操作以原终端仍在轮询为前提，最长 10 分钟。重跑进入默认 60 秒健康窗，窗内快崩停止自动重试。数据任务的失败卡使用任务级指令，参数始终来自启动该任务的本地 argv。

| 外部工具 | 识别的显式模式 | 飞书续传条件 |
| --- | --- | --- |
| curl | `-C -`、`-C-`、`--continue-at -`、`--continue-at=-` | 单一 HTTP(S) URL，明确 `-o` / `--output` |
| wget | `-c`、`--continue` | 单一 HTTP(S) URL，明确 `-O` / `--output-document` |
| aria2c | `-c`、`--continue`、`--continue=true` | 单一 HTTP(S) URL，明确 `-o` / `--out`，目标无 `.aria2` 控制文件 |
| rsync | `--partial`、`--append-verify` | 保留本地工具能力，源端缺少统一的 HTTP 校验能力，需人工续传 |

自动续传还要求 `--data-path` 匹配显式输出文件、存在分片，并在首次启动前读到源文件长度及强 ETag 或 Last-Modified。支持直连、无需额外请求头和重定向的源。含附加认证选项、复杂参数、代理依赖或不支持 HTTP 范围请求的源应人工续传。卡片只在观察到满足初始条件的中断时显示「继续续传」。点击后复查源标识、分片和范围响应，校验失败（含 HTTP 416）转人工。续传命令在同目录的私有临时工作区处理分片，需要额外磁盘空间。完成后再次校验源标识、文件长度和原分片状态，通过后才替换原文件。源端元数据只能提供一致性检查，有可信发布校验和时仍应在本地核对。

`aria2c` 正常中断时通常会留下 `.aria2`。它记录已下载分块，分片长度可能包含预分配区域，无法证明前缀连续完整。检测到控制文件或无法确认其不存在时，卡片只提供忽略并提示人工续传。保留原数据分片和同目录的 `.aria2`，核对源标识和长度后，在本机重新执行原 `aria2c -c` 命令，完成后核对可信校验和。即使没有控制文件，也只对显式指定 `--no-conf=true --file-allocation=none --split=1 --max-connection-per-server=1` 的命令尝试远程续传，以限制并行写入和预分配。原生 `aria2c` 实际中断和恢复尚待补测。

未识别到续传模式的任务只提供重跑和忽略。原命令已经带续传参数时，点击「重跑」同样必须通过续传校验，未通过会保留分片、转人工。清洗或普通下载重跑会再执行原命令，请确保脚本可重复运行。

本地记录默认写入 Windows `%LOCALAPPDATA%/devcompanion/downloads` 或 POSIX `${XDG_STATE_HOME:-~/.local/state}/devcompanion/downloads`，可用 `DC_DATA_STATE_DIR` 指定目录。记录仅含任务 ID、工具类型、续传判定、分片大小和时间、可用的源长度及源标识摘要。原终端退出后，用 `devcompanion data-status <任务 ID>` 只读查看，再在本地核验源文件和分片，手动传入原命令及所需环境变量。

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

## 实验指标与多维表格双视图

客户端逐行扫描已脱敏的训练日志，只保留固定指标集合的最终值、最佳值和轮次状态。最终值是每项指标最近一次普通观测值。最佳值优先采用日志中最后一次显式 `best_*` 或同一行 `Best Epoch` 标注的指标，否则准确率、F1、AUC 取最大，损失、RMSE、MAE 取最小。同分保留首次观测。百分数除以 100。最佳指标逐项计算，可能来自不同轮次。

`best_epoch` 优先使用显式标注。纯自动推断时，按 `val_acc`、`val_loss`、`rmse`、`mae`、`f1`、`auc`、`acc`、`loss`、`train_acc`、`train_loss` 顺序选择有轮次的指标。单独的 `Best Epoch` 只指定轮次，同一行附带的指标才覆盖历史最值。已出现显式最佳指标但没有明确最佳轮次时，省略 `best_epoch`。XGBoost 日志使用原始迭代编号。成功喜报会分别显示最佳值和最终值。重复完成回执不会补发喜报。

保留现有七列，`Git版本` 沿用原有文本列。扩展指标默认关闭。需要独立筛选时，先在飞书表格中创建以下同名字段，再给网关和 Outbox Worker 设置 `BITABLE_EXPERIMENT_COLUMNS=1` 并重启。关闭开关后，待投递记录仍可按原有七列发送。关闭期间的指标保存在任务完成事件里，开启开关后为新任务写入扩展列。

| 类型 | 字段名 |
| --- | --- |
| 数字 | `final_val_acc`、`final_acc`、`final_train_acc`、`final_loss`、`final_val_loss`、`final_train_loss`、`final_rmse`、`final_mae`、`final_f1`、`final_auc`、`final_epoch` |
| 数字 | `best_val_acc`、`best_acc`、`best_train_acc`、`best_loss`、`best_val_loss`、`best_train_loss`、`best_rmse`、`best_mae`、`best_f1`、`best_auc`、`best_epoch` |
| 数字 | `batch_size`、`lr`、`epochs`、`seed` |
| 文本 | `model` |

- **实验结果对比表**。筛选「结局状态 = 成功」。建议展示任务名、时间、Git版本、model、batch_size、lr、seed、best_epoch 及对应最佳和最终指标。分类任务按 `best_val_acc` 降序，回归任务按 `best_rmse` 升序，再按时间降序。
- **排坑错题本**。筛选「结局状态不等于成功」，按时间降序，建议展示任务名、Git版本、启动参数、结局状态、核心指标与原因、处置动作。

独立运行 v3 指标基准可用 `python -B -m tests.eval_metrics`。完整离线套件也包含该基准。

## 测试与离线评测

```powershell
# 语法与导入检查
python -m py_compile (Get-ChildItem server, client, tests -Recurse -Filter *.py | ForEach-Object { $_.FullName })

# 离线单测和合成数据评测（禁用 dotenv 和业务网络连接）
python -B -m tests.run_offline

# Outbox 手动补发一次并查看统计
python -m server.outbox_worker --once
```

离线评测覆盖：至少 20 条多样化脱敏样本召回率、15 条故障规则诊断的 `error_type` / `recommended_action` 准确率、2 秒短超时假死检测响应延迟、重复点击拦截率与第 3 次重试熔断触发率。

PowerShell 5.1 真机验收步骤见 [发版前真机验收](tests/release_acceptance_ps51.md)。其中包含仅在本地回环地址工作的断线和源变化测试服务。

## 演示截图 / GIF

> 占位位：将实际运行录屏保存为 `docs/demo.gif`（展示飞书失败卡片、原地刷新与降参重跑），并在此替换为 `![DevCompanion 演示](docs/demo.gif)`。

## 常见问题（FAQ）

- **Windows PowerShell 终端看起来“卡住”**：Windows 控制台 QuickEdit 选中文本会暂停输出，按 `Enter` 或右键取消选中即可；可在终端属性中关闭“快速编辑模式”。后台守护进程请用独立终端窗口运行。
- **飞书没收到卡片 / 点击按钮没有反应**：检查应用是否已发布版本、是否开通 `im:message.p2p_msg:readonly` 与 `im:message:send_as_bot`、事件/回调是否使用长连接并订阅 `im.message.receive_v1`、`card.action.trigger`；确认 `feishu_worker` 已启动且飞书账号已发送 `bind <Token>`，并向 `tasks` 表写入 `failure_type` / 脱敏日志后排查。
- **多维表格没有记录**：确认 `bitable:app` 权限、应用已被添加为多维表格协作者、7 个列名完全一致；所有待发归档都写入 `bitable_outbox`，可执行 `python -m server.outbox_worker --once` 发送并查看统计。
- **Worker 和客户端升级**：同一个飞书应用只运行一个 `feishu_worker` 长连接。`outbox_worker` 可并行认领不同记录。远程操作要求客户端与网关一起升级，命令按任务发送且回执须带命令 ID。
- **Redis 6379 被本机其他 Redis 占用**：修改 `.env` 中 `REDIS_PORT` 并在启动 Docker/服务前保持环境变量一致即可，代码统一通过 `server/config.py` 读取，不硬编码端口。
- **长期静默的数据预处理**：可按实际时长增大 `--hang-timeout`，收到疑似假死卡片后可选择「继续等待」。
