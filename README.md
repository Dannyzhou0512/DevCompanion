<h1 align="center">DevCompanion</h1>

<p align="center">零代码侵入接管科研实验，敏感日志和参数先在本机脱敏，用手机飞书看训练与数据任务的结果和告警，并远程处置异常。</p>

<p align="center">
  <a href="https://pypi.org/project/devcompanion-client/"><img alt="PyPI 版本" src="https://img.shields.io/pypi/v/devcompanion-client"></a>
  <a href="https://github.com/Dannyzhou0512/DevCompanion/releases"><img alt="GitHub Release" src="https://img.shields.io/github/v/release/Dannyzhou0512/DevCompanion"></a>
  <a href="https://pypi.org/project/devcompanion-client/"><img alt="Python 3.10+" src="https://img.shields.io/badge/Python-3.10%2B-3776AB"></a>
  <a href="https://github.com/Dannyzhou0512/DevCompanion/blob/main/LICENSE"><img alt="MIT License" src="https://img.shields.io/badge/License-MIT-555555"></a>
</p>

<p align="center">
  <a href="#快速开始">快速开始</a> · <a href="#服务端部署">服务端部署</a> · <a href="#系统架构">系统架构</a> · <a href="#实验台账">实验台账</a> · <a href="#排障与验收">排障与验收</a>
</p>

## 一行上手

```sh
pip install -U devcompanion-client
devcompanion run -- python train.py --batch-size 64
```

需要 Python 3.10+、可达的 DevCompanion 服务端，以及管理员发放的 API Token。首次接收飞书卡片前，请先完成[账号绑定](#快速开始)。`devcompanion` 是主命令。`dc` 是别名，在 Linux/macOS 上可能与系统工具 `/usr/bin/dc` 同名。

<!--
## 效果展示

仅截取飞书卡片本体、勿含隐私信息。补齐以下四张截图后再取消整段注释。

<table>
<tr><td><img src="docs/images/card-success.png" alt="训练成功"></td><td><img src="docs/images/card-oom.png" alt="显存不足"></td></tr>
<tr><td><img src="docs/images/card-hang.png" alt="疑似假死"></td><td><img src="docs/images/card-data.png" alt="数据就绪"></td></tr>
</table>
-->

## 四种结局统一接管

| 任务结局 | 飞书反馈与处置 |
| --- | --- |
| 训练成功 | 发送喜报，展示耗时、Git 短版本，以及日志中的最佳指标与最终指标。 |
| 训练崩溃 | 发送脱敏告警。符合条件的 CUDA OOM 可降低 `--batch-size` 后重跑，快速连崩或用完重试预算时熔断。 |
| 疑似假死 | 日志静默且目标进程树持续低活跃时先告警，可在卡片上继续等待或强行重启。默认保留进程。 |
| 数据・下载・清洗 | 数据就绪或清洗完成时报告文件摘要。下载中断可在校验通过后续传，清洗失败可重跑或忽略。 |

## 为什么是 DevCompanion？

- **零代码侵入**。原命令放在 `devcompanion run --` 后，训练和数据脚本照常在本机运行。
- **极简客户端**。训练机只需 Python、`httpx` 和 `python-dotenv`。
- **免公网 IP**。飞书事件与按钮回调使用 WebSocket 长连接，无需向公网开放回调地址。训练机需能访问网关。
- **台账自动沉淀**。任务状态与待发记录一起落库，飞书多维表格可配置实验对比和故障复盘视图。

## 系统架构

客户端在本机监控进程树和日志，脱敏后向 FastAPI 上报。PostgreSQL 保存任务与 Outbox，Redis 保存任务级指令。飞书 Worker 通过长连接接收卡片操作，Outbox Worker 将归档写入多维表格。

![DevCompanion 三列架构图](https://raw.githubusercontent.com/Dannyzhou0512/DevCompanion/main/docs/images/architecture.png)

## 快速开始

**团队已部署服务端时**，向管理员领取网关地址和 API Token。在与团队机器人**私聊**时发送 `bind <你的API Token>`，再发送 `ping` 确认绑定。用同一个 Token 配置训练机。

```powershell
$env:DC_SERVER_URL = 'https://devcompanion.example.org'
$dcSecret = Read-Host 'DevCompanion API Token' -AsSecureString
$env:DC_API_TOKEN = ([System.Net.NetworkCredential]::new('', $dcSecret)).Password
$dcSecret.Dispose()
Remove-Variable dcSecret

devcompanion run -- python train.py --batch-size 64
```

保持客户端进程运行，才能接收飞书处置指令。使用仓库源码时，可从仓库根目录执行 `python -m client.cli run -- python tests/mock_success.py` 验证成功喜报。新版运行中卡片操作需要客户端和服务端都支持对应协议，建议同步升级。

```powershell
devcompanion run --hang-timeout 900 --health-window 60 -- python train.py --batch-size 64
devcompanion run --task-type download --data-path dataset.tar -- curl.exe -C - -o dataset.tar https://example.org/dataset.tar
devcompanion run --task-type preprocess --data-path cleaned -- python clean.py --output cleaned
devcompanion data-status '终端显示的任务 ID'
```

下载示例使用 `curl.exe` 以避开 PowerShell 5.1 的 `curl` 别名。在 Linux/macOS 上使用 `curl`。

<details>
<summary>CLI 命令与参数</summary>

| 命令或参数 | 含义与默认值 |
| --- | --- |
| `devcompanion run [选项] -- <命令及参数>` | 在本机运行并监控子进程。`--` 后是原始 argv。 |
| `devcompanion data-status <任务 ID>` | 只读查看本地下载恢复记录，无需连接网关或设置 Token。 |
| `-h` / `--help` | 主命令、`run` 和 `data-status` 均支持，无需 Token。 |
| `--task-type {train,download,preprocess}` | 默认 `train`。 |
| `--data-path <路径>` | 默认未设置，可指定数据任务的输出文件或目录。远程续传时须与显式输出文件匹配。 |
| `--hang-timeout <秒>` | 静默阈值，默认取 `DC_HANG_TIMEOUT` 或 120 秒。可用正小数。 |
| `--health-window <秒>` | 重跑健康观察窗，默认取 `DC_HEALTH_WINDOW` 或 60 秒。可用正小数，上限 3600 秒。 |

四个运行选项均接受「选项 值」和「选项=值」两种写法。

</details>

<details>
<summary>客户端环境变量</summary>

客户端读取当前工作目录的 `.env`，已设置的进程环境变量优先。

| 变量 | 默认值 | 用途 |
| --- | --- | --- |
| `DC_SERVER_URL` | `http://127.0.0.1:8000` | 网关地址。远程部署时使用训练机可达的地址。 |
| `DC_API_TOKEN` | 必填 | 管理员分配的 Token，只接受可见 ASCII 字符且不能含空白。 |
| `DC_AGENT_NAME` | 主机名 | Agent 的显示名称。 |
| `DC_HANG_TIMEOUT` | 120 秒 | 日志静默阈值，CLI 优先。 |
| `DC_ACTIVITY_INTERVAL` | 5 秒 | 两次采样间隔，采样耗时另计，上限 60 秒。 |
| `DC_HANG_IDLE_SAMPLES` | 3 次 | 连续低活跃样本数，范围 2–60 次。 |
| `DC_ACTIVITY_THRESHOLD` | 5% | CPU 或目标 PID 的 GPU 活跃阈值，上限 100%。CPU 占满一个逻辑核记为 100%。 |
| `DC_HANG_DECISION_TIMEOUT` | 120 秒 | 疑似假死处置窗口，上限 600 秒。 |
| `DC_HANG_AUTO_TERMINATE` | 关闭 | 训练任务设为 `1` 后，处置窗口到期且仍有新鲜低活跃样本才清理。数据任务只提醒。 |
| `DC_HANG_UNKNOWN_POLICY` | 保守等待（`wait`） | 确定任务只用 CPU 时可设为 `cpu_only`。 |
| `DC_HEALTH_WINDOW` | 60 秒 | 重跑健康观察窗，CLI 优先，上限 3600 秒。 |
| `DC_DATA_STATE_DIR` | 用户级目录 | Windows 优先 `%LOCALAPPDATA%/devcompanion/downloads`。POSIX 使用 `$XDG_STATE_HOME/devcompanion/downloads` 或 `~/.local/state/devcompanion/downloads`。 |

</details>

## 服务端部署

以下命令从仓库根目录执行。Docker Compose 启动 PostgreSQL 和 Redis。网关、飞书 Worker 和 Outbox Worker 分别作为 Python 进程运行。等数据库和 Redis 就绪后再初始化。

### 1. 配置并初始化

参考 [`.env.example`](.env.example) 填写自己的数据库密码、飞书应用凭据和多维表格标识。首次部署可用 `Copy-Item .env.example .env` 创建配置文件，已有部署沿用自己的配置。将 `.env` 留在本机。

```powershell
docker compose up -d
docker compose ps
python -m pip install -r requirements.txt -r server/requirements.txt
python -m server.init_db --create-demo-users
python -m server.test_infra
```

首次创建演示账号时，初始化终端仅显示一次明文 Token，请当场保存并通过私下渠道分发。再次运行会跳过已有演示账号。已有可用账号时，可用 `python -m server.init_db` 创建或确认数据表。

### 2. 启动服务并绑定飞书

在三个独立终端分别执行以下命令。

```powershell
python -m uvicorn server.main:app --host 127.0.0.1 --port 8000
python -m server.feishu_worker
python -m server.outbox_worker
```

`127.0.0.1` 适合同机试用。远程训练机应连接可达的内网网关或 HTTPS 反向代理。也可运行 [PowerShell 5.1 启动脚本](scripts/start_dev.ps1)，加入 `-NoLaunch` 仅打印启动命令。

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\start_dev.ps1 -NoLaunch
```

在飞书开放平台创建自建应用、启用机器人并发布应用版本。使用者在机器人私聊中发送 `bind <你的API Token>`，再用 `ping` 确认。部署者还需完成下列权限和订阅配置。

<details>
<summary>飞书应用权限与事件订阅</summary>

- `im:message.p2p_msg:readonly` 用于接收单聊消息，`im:message:send_as_bot` 用于发送消息和卡片。
- 事件订阅选择长连接，添加 `im.message.receive_v1`。卡片回调选择长连接，添加 `card.action.trigger`。如果控制台要求先建立长连接再保存订阅，先启动飞书 Worker。
- 使用归档时开通 `bitable:app`，把应用添加为多维表格的可编辑协作者。发布应用版本，并确认使用者在应用可用范围内。
- 同一个飞书应用按单个 `feishu_worker` 长连接部署。Outbox Worker 可并行认领不同记录。

</details>

<details>
<summary>服务端环境变量与可选 LLM</summary>

| 变量 | 默认值或用途 |
| --- | --- |
| `FEISHU_APP_ID`、`FEISHU_APP_SECRET` | 默认空。飞书自建应用凭据。 |
| `BITABLE_APP_TOKEN`、`BITABLE_TABLE_ID` | 默认空。目标多维表格和数据表标识。 |
| `BITABLE_EXPERIMENT_COLUMNS` | 默认关闭。创建扩展列后设为 `1` 或 `true`。 |
| `POSTGRES_USER` | `dc_admin` |
| `POSTGRES_PASSWORD` | 默认空。与 Compose 或现有数据库配置一致。 |
| `POSTGRES_DB` | `devcompanion` |
| `POSTGRES_HOST`、`POSTGRES_PORT` | `127.0.0.1`、`5432` |
| `REDIS_HOST`、`REDIS_PORT` | `127.0.0.1`、`6379` |
| `REDIS_PASSWORD` | 默认空。与 Compose 或现有 Redis 配置一致。 |
| `REDIS_DB` | `0` |
| `MAX_AUTO_RETRIES` | `2`。同一任务链的重跑预算，最小为 `0`。 |
| `LLM_API_KEY` | 默认空，走服务端规则诊断。配置后才调用模型。无需鉴权的本地 Ollama 可使用本地占位值。 |
| `LLM_BASE_URL` | `https://api.deepseek.com/v1`。可换成兼容接口，如 `http://127.0.0.1:11434/v1`。 |
| `LLM_MODEL` | `deepseek-chat`。本地服务应填写已安装的模型名。 |

可选模型接收有界、已脱敏的日志尾部和诊断上下文。HTTP 超时参数为 8 秒，调用或解析失败时回退规则诊断。支持 `PYTHON_DOTENV_DISABLED` 的 python-dotenv 版本可用该库级开关跳过 dotenv 加载。

</details>

## 实验台账

在飞书多维表格创建七个同名文本字段。`时间` 按 `YYYY-MM-DD HH:MM:SS` 字符串写入。

| 时间 | 任务名 | 结局状态 | 启动参数 | Git版本 | 核心指标与原因 | 处置动作 |
| --- | --- | --- | --- | --- | --- | --- |
| 文本 | 文本 | 文本 | 文本 | 文本 | 文本 | 文本 |

- **实验结果对比表**。筛选「结局状态 = 成功」，展示任务名、时间、Git版本、最佳和最终指标。启用扩展列后，分类实验可按 `best_val_acc` 降序，回归实验可按 `best_rmse` 升序。
- **排坑错题本**。筛选「结局状态不等于成功」，按时间降序，展示启动参数、核心指标与原因、处置动作。只看异常时，再排除「数据就绪」「清洗完成」等数据阶段成功状态。

<details>
<summary>扩展指标列与取值规则</summary>

需要独立筛选指标时，先创建下表中的字段，再给网关和 Outbox Worker 设置 `BITABLE_EXPERIMENT_COLUMNS=1` 并重启。开关关闭时，待发记录按原有七列投递，指标仍保存在完成事件中。开启后，新任务会写扩展列。

| 类型 | 字段名 |
| --- | --- |
| 数字 | `final_val_acc`、`final_acc`、`final_train_acc`、`final_loss`、`final_val_loss`、`final_train_loss`、`final_rmse`、`final_mae`、`final_f1`、`final_auc`、`final_epoch` |
| 数字 | `best_val_acc`、`best_acc`、`best_train_acc`、`best_loss`、`best_val_loss`、`best_train_loss`、`best_rmse`、`best_mae`、`best_f1`、`best_auc`、`best_epoch` |
| 数字 | `batch_size`、`lr`、`epochs`、`seed` |
| 文本 | `model` |

最终指标取最后一次普通观测。最佳指标优先采用显式 `best_*` 或同一行 `Best Epoch` 标注。其余场景逐项取最值，准确率、F1、AUC 取最大，损失、RMSE、MAE 取最小。同分保留首次观测，百分数除以 100。各最佳指标可能来自不同轮次。

`best_epoch` 优先使用显式标注。自动推断依次从 `val_acc`、`val_loss`、`rmse`、`mae`、`f1`、`auc`、`acc`、`loss`、`train_acc`、`train_loss` 中取有轮次的指标。显式最佳指标缺少明确轮次时省略 `best_epoch`。XGBoost 保留原始迭代编号。

</details>

## 安全与隐私边界

- 日志与 argv 在本机按正则、凭据模式、参数名逐项脱敏，覆盖常见平台 Key、Authorization、JWT、连接串和 `--token` 等参数。训练脚本应避免主动输出凭据。服务端对日志、诊断内容和归档文本再次脱敏。
- 失败及熔断卡片以纯文本显示日志，保留换行，最多最近 15 行、1,200 字符，`<module>` 按原文显示。
- 客户端校验 `task_id`、`command_id` 和指令过期时间。服务端用任务状态、行锁与幂等检查保护回调，数据库提交后才下发。远程操作复用本地 argv 或受约束的参数改写。
- 任务状态与待发归档在同一事务落库。Outbox 支持按行并发认领、退避重试及多维表格 `client_token` 幂等写入。
- 数据阶段外发固定分类和结果摘要，原始路径、日志与下载凭据保留在本机。摘要只采集文件数、总字节数和 UTC 最新修改时间，跳过符号链接与 Windows 重解析点，最多扫描 10,000 个条目。

## 已知限制与路线图

**v1.1.0 的使用边界**

- 有 `.aria2` 控制文件时需本机手动续传。保留分片和控制文件，核对源标识与长度后，再执行原 `aria2c -c` 命令。
- Windows 上 `nvidia-smi pmon` 无法可靠按 PID 归因时，可能持续报告 `shared_unknown`。训练任务默认保守等待，真实空转可能不会触发通知。Windows CIM 采样耗时待优化。Linux GPU 归因和原生 `aria2c` 中断恢复待真机补测。
- 数据任务运行中出现静默告警时只提醒。退出后客户端最多等待 10 分钟接收处置。原终端关闭后，可用 `data-status` 查看本地恢复摘要。
- 重跑前检查累计重试预算。默认 60 秒健康窗内再次崩溃会快速熔断，客户端退出 `3`。窗内正常完结，或活满窗口且有进展，视为恢复。无进展时转人工，保留仍运行的进程。

<details>
<summary>下载续传与进程处置条件</summary>

| 工具 | 识别的续传选项与边界 |
| --- | --- |
| curl | `-C -`、`-C-`、`--continue-at -` 或 `--continue-at=-`。需显式 `-o` / `--output`。 |
| wget | `-c` / `--continue`。需显式 `-O` / `--output-document`。 |
| aria2c | `-c`、`--continue` 或 `--continue=true`。需显式 `-o` / `--out`，确认无 `.aria2`，并显式指定 `--no-conf=true --file-allocation=none --split=1 --max-connection-per-server=1`。 |
| rsync | 识别 `--partial` / `--append-verify`，续传由用户在本机处理。 |

远程续传限单一、直连、支持范围请求的 HTTP(S) 源，要求 `--data-path` 与显式输出匹配、有本地分片，以及源长度和强 ETag 或 Last-Modified。需要代理、附加认证参数或重定向时请人工续传。HTTP 416、源变化或分片校验失败时保留原文件。续传使用同目录的私有临时区，需要额外磁盘空间，复查源与分片通过后才替换文件。有可信校验和时可在本机核对。

「继续等待」重置本地观察计时。进展恢复后本轮卡片失效。训练任务强行重启需先确认进程树已清理。Windows 使用 `taskkill /T /F`，POSIX 向独立进程组发 `SIGTERM`，宽限 3 秒仍存活则发 `SIGKILL`。清理失败转人工。

</details>

**后续计划**

- Windows CIM 采样减负，补齐 Linux GPU 与原生 `aria2c` 真机覆盖。
- 服务端 Dockerfile 与全栈 Compose。
- 飞书离线补发与防打扰状态机。
- 30 组综合基准、50 组脱敏回填样本、24 小时挂机数据及小范围试用记录。

## 排障与验收

<details>
<summary>常见问题</summary>

- **PowerShell 输出暂停**。Windows 控制台 QuickEdit 选中文本会暂停输出，按 Enter 或右键取消选中，也可在终端属性中关闭快速编辑。
- **飞书无消息或按钮无效**。检查应用版本和可用范围、权限、两项长连接订阅、Worker 与 `ping` 绑定状态。核对卡片任务 ID 和客户端是否仍在等待。任务表中的故障类型与脱敏日志可辅助定位。
- **多维表格无记录**。核对 `bitable:app`、应用编辑权限、七个字段名和表格标识。用 `python -m server.outbox_worker --once` 检查待发状态和发送统计。
- **Redis 端口冲突**。调整 `REDIS_PORT`，让 Compose 的映射和服务端端口、认证配置一致。
- **预处理长期静默**。调大 `--hang-timeout`，或收到疑似假死告警后选「继续等待」。

</details>

```powershell
python -m py_compile (Get-ChildItem server, client, tests -Recurse -Filter *.py | ForEach-Object { $_.FullName })
python -B -m tests.run_offline
python -B -m tests.eval_metrics
```

离线回归覆盖脱敏、诊断、任务隔离与幂等、假死与熔断、数据哨兵，以及 15 组指标基准。飞书真机点击、并发归档和断线续传见 [PowerShell 5.1 真机验收](tests/release_acceptance_ps51.md)。

<details>
<summary>项目定位与背景</summary>

面向科研实验全生命周期的事件驱动主动感知与飞书协同智能体系统。项目面向内网科研环境，把训练和数据任务的状态变化转换成脱敏事件，经飞书完成通知、处置与归档，便于复盘夜间实验和故障。

</details>

## License

[MIT](LICENSE)
