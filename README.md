<div align="center">

# DevCompanion

**训练跑在本机，告警、处置与进度看板在飞书和 Web。**

给科研训练、数据下载和清洗命令加一层轻量监控：日志先在本机脱敏，异常经飞书互动卡片一键处置，全过程自动归档。

<p>
  <a href="https://pypi.org/project/devcompanion-client/"><img alt="PyPI 版本" src="https://img.shields.io/pypi/v/devcompanion-client?style=flat-square"></a>
  <a href="https://github.com/Dannyzhou0512/DevCompanion/releases"><img alt="GitHub Release" src="https://img.shields.io/github/v/release/Dannyzhou0512/DevCompanion?style=flat-square"></a>
  <a href="https://pypi.org/project/devcompanion-client/"><img alt="Python 3.10+" src="https://img.shields.io/badge/Python-3.10%2B-3776AB?style=flat-square"></a>
  <a href="https://github.com/Dannyzhou0512/DevCompanion/blob/main/LICENSE"><img alt="MIT License" src="https://img.shields.io/badge/License-MIT-555555?style=flat-square"></a>
</p>

<p>
  <a href="#效果展示">效果展示</a> ·
  <a href="#核心能力">核心能力</a> ·
  <a href="#快速开始">快速开始</a> ·
  <a href="#服务端部署">服务端部署</a> ·
  <a href="#团队成员开户">团队成员开户</a> ·
  <a href="#系统架构">系统架构</a> ·
  <a href="#排障与验收">排障与验收</a>
</p>

</div>

```sh
pip install -U devcompanion-client
devcompanion run -- python train.py --batch-size 64
```

> **一次夜间训练**：CUDA 显存不足 → 本地日志脱敏后发飞书告警 → 手机点「降参重启」 → 客户端自动降低 batch size 重跑；短时间连崩自动熔断，正常完成时飞书发喜报并归档最佳与最终指标。

---

## 效果展示

### Web 任务看板、接入向导与管理台（零构建前端）

<table>
<tr>
  <td colspan="2" align="center">
    <img src="https://raw.githubusercontent.com/Dannyzhou0512/DevCompanion/main/docs/images/web-tasks.png" alt="我的任务看板 /tasks"><br>
    <sub><b>我的任务看板（<code>/tasks</code>）</b>：实时训练进度、历史实验指标对比与脱敏故障诊断</sub>
  </td>
</tr>
<tr>
  <td width="50%" align="center">
    <img src="https://raw.githubusercontent.com/Dannyzhou0512/DevCompanion/main/docs/images/web-setup.png" alt="成员接入向导 /setup"><br>
    <sub><b>成员接入向导（<code>/setup</code>）</b>：分平台安装、一键复制绑定与 VS Code / PyCharm 导出</sub>
  </td>
  <td width="50%" align="center">
    <img src="https://raw.githubusercontent.com/Dannyzhou0512/DevCompanion/main/docs/images/web-admin.png" alt="管理员控制台 /admin"><br>
    <sub><b>本机管理控制台（<code>/admin</code>）</b>：系统健康状态、成员开户、轮换 Token 与解绑飞书</sub>
  </td>
</tr>
</table>

### 飞书互动卡片（脱敏演示数据）

<table>
<tr>
  <td width="50%" align="center">
    <img src="https://raw.githubusercontent.com/Dannyzhou0512/DevCompanion/main/docs/images/card-success.png" alt="训练成功喜报"><br>
    <sub><b>训练成功喜报</b>：耗时、Git 版本、超参、最佳与最终指标</sub>
  </td>
  <td width="50%" align="center">
    <img src="https://raw.githubusercontent.com/Dannyzhou0512/DevCompanion/main/docs/images/card-oom.png" alt="显存不足告警"><br>
    <sub><b>CUDA OOM 告警</b>：本地脱敏日志摘要 + 手机一键降参重启</sub>
  </td>
</tr>
<tr>
  <td width="50%" align="center">
    <img src="https://raw.githubusercontent.com/Dannyzhou0512/DevCompanion/main/docs/images/card-hang.png" alt="疑似假死提醒"><br>
    <sub><b>疑似假死提醒</b>：进程持续静默低活跃时先预警，可继续等待或强行重启</sub>
  </td>
  <td width="50%" align="center">
    <img src="https://raw.githubusercontent.com/Dannyzhou0512/DevCompanion/main/docs/images/card-data.png" alt="数据就绪通知"><br>
    <sub><b>数据阶段通知</b>：仅上报分类与文件摘要，符合条件支持安全断点续传</sub>
  </td>
</tr>
</table>

---

## 核心能力

| 场景 | DevCompanion 为你做什么 |
| --- | --- |
| **训练完成** | 飞书推送绿色喜报（耗时、Git 短版本、关键超参、最佳与最终指标），并自动写入实验台账。 |
| **训练崩溃** | 日志先在本机脱敏，结合规则引擎或可选 LLM 诊断根因；支持对常见批大小参数（`--batch-size`、`--batch_size`、`--per-device-train-batch-size`、`--per_device_train_batch_size`、`--micro-batch-size`、`--micro_batch_size`）的 CUDA OOM 一键降参重跑。 |
| **疑似假死** | 结合日志静默与进程树 CPU/GPU 活跃度采样，低误报预警；可在飞书点击「继续等待」或「强行重启」。 |
| **下载或清洗** | 原始路径与下载凭据留在本地，飞书仅收状态与文件摘要；满足校验条件的 HTTP(S) 下载可续传，清洗失败可重跑。 |
| **随时查进度** | 飞书私聊发送 `status` 随时接收结构化任务卡片（含失联检测与网页直达），也可发 `mute 2h` / `unmute` 控制夜间免打扰或打开 `/tasks` 看板。 |

### 为什么选择 DevCompanion？

| 对比维度 | WandB / TensorBoard | Server酱 / 邮件脚本 | **DevCompanion** |
| --- | --- | --- | --- |
| **接入成本** | 需修改训练脚本埋点 | 需手动写捕获与发信逻辑 | **零代码侵入**：命令行加前缀或 IDE 一键启动，连下载/数据清洗也能监 |
| **隐私与内网部署** | 数据上传第三方云端或自建较重 | 易把日志中的密钥原样发走 | **本地先脱敏 + 免公网 IP**：校园网/实验室防火墙内直接通过飞书长连接运行 |
| **故障处理方式** | 仅事后看曲线 | 单向只读通知 | **双向远程处置**：手机点按钮直接降参重跑、强行重启或断点续传，并自动熔断保护 |
| **实验复盘** | 偏曲线可视化 | 无归档 | **飞书多维表格 + 内置 `/tasks` 看板**双端留档，自动提取最佳与最终指标 |

---

## 快速开始

客户端需要 **Python 3.10+**，支持 **Windows / Linux / macOS**。如果团队还没有网关，请先阅读[服务端部署](#服务端部署)。

1. 向管理员领取网关地址、本人专用 API Token 和团队机器人入口（也可直接打开团队网关的 `/setup` 网页向导按步骤完成，支持一键生成 VS Code / PyCharm 配置）。
2. 在飞书**私聊**机器人，发送 `bind <你的API Token>`（仅限单聊，换成本人的 Token 去掉尖括号），再发送 `ping` 确认账号名；日常可用 `status` 查进度卡片、`mute 2h` / `unmute` 切换夜间免打扰、`unbind` 自助解绑或 `help` 查看全部指令。
3. 在训练机安装客户端并完成一次性登录与自检：

```sh
python -m pip install -U devcompanion-client
devcompanion login
devcompanion doctor --test-card
```

`devcompanion login` 会交互式提示输入网关地址和 API Token（输入隐藏），校验通过后保存到本机用户级配置（POSIX 权限 `0600`）。如训练机设置了系统代理导致连接内网/隧道网关超时，可改用 `devcompanion login --direct` 或设置 `DC_TRUST_ENV=0` 直连网关。之后在任意目录、新开任何终端都可直接运行，退出登录可执行 `devcompanion logout`。

确认 `devcompanion doctor --test-card` 全部通过且手机收到测试通知后，即可直接包装你的训练命令：

```sh
devcompanion run -- python -c "print('DevCompanion smoke test')"
```

日常训练期间，也可以随时打开网关的 `/tasks`（**我的任务看板**），用个人 API Token 查看运行中任务的实时指标、历史实验对比与脱敏诊断。

<details>
<summary>使用临时环境变量或当前目录 .env（可选）</summary>

配置读取优先级固定为：**进程环境变量 > 当前目录 `.env` > 用户级配置文件 > 默认值**。如果希望仅在当前 PowerShell 窗口临时生效，可按以下方式设置环境变量：

```powershell
$env:DC_SERVER_URL = 'https://devcompanion.example.org'
$dcSecret = Read-Host 'DevCompanion API Token' -AsSecureString
$env:DC_API_TOKEN = ([System.Net.NetworkCredential]::new('', $dcSecret)).Password
$dcSecret.Dispose()
Remove-Variable dcSecret
```

清理当前窗口的 Token 可执行 `Remove-Item Env:DC_API_TOKEN`。

</details>

保持客户端进程运行，才能接收飞书处置指令。使用仓库源码时，可从仓库根目录执行 `python -m client.cli run -- python tests/mock_success.py` 验证成功喜报。新版运行中卡片操作需要客户端和服务端都支持对应协议，建议同步升级。

```powershell
devcompanion run -- python train.py --batch-size 64
devcompanion run --hang-timeout 900 --health-window 60 -- python train.py --batch-size 64
devcompanion run --task-type download --data-path dataset.tar -- curl.exe -C - -o dataset.tar https://example.org/dataset.tar
devcompanion run --task-type preprocess --data-path cleaned -- python clean.py --output cleaned
devcompanion data-status '终端显示的任务 ID'
```

主命令为 `devcompanion`。别名 `dc` 在 Linux/macOS 上可能与 `/usr/bin/dc` 同名。下载示例使用 `curl.exe` 以避开 PowerShell 5.1 的 `curl` 别名。在 Linux/macOS 上使用 `curl`。

<details>
<summary>CLI 命令与参数</summary>

| 命令或参数 | 含义与默认值 |
| --- | --- |
| `devcompanion login [--server-url 地址] [--agent-name 名称] [--direct]` | 交互式登录并校验连通性与 Token，通过后保存到用户级配置文件；加 `--direct` 忽略系统代理直连网关。 |
| `devcompanion logout` | 清除本机用户级登录配置。 |
| `devcompanion doctor [--test-card]` | 逐项自检本地配置、网关连通性、Token 鉴权和飞书绑定；加 `--test-card` 发送测试通知。 |
| `devcompanion run [选项] -- <命令及参数>` | 在本机运行并监控子进程。`--` 后是原始 argv。 |
| `devcompanion data-status <任务 ID>` | 只读查看本地下载恢复记录，无需连接网关或设置 Token。 |
| `-h` / `--help` | 主命令及所有子命令均支持，无需 Token。 |
| `--task-type {train,download,preprocess}` | 默认 `train`。 |
| `--data-path <路径>` | 默认未设置，可指定数据任务的输出文件或目录。远程续传时须与显式输出文件匹配。 |
| `--hang-timeout <秒>` | 静默阈值，默认取 `DC_HANG_TIMEOUT` 或 120 秒。可用正小数。 |
| `--health-window <秒>` | 重跑健康观察窗，默认取 `DC_HEALTH_WINDOW` 或 60 秒。可用正小数，上限 3600 秒。 |

四个运行选项均接受「选项 值」和「选项=值」两种写法。

</details>

<details>
<summary>客户端环境变量</summary>

客户端按 **进程环境变量 > 当前目录 `.env` > 用户级配置文件 > 默认值** 读取配置。

| 变量 | 默认值 | 用途 |
| --- | --- | --- |
| `DC_SERVER_URL` | `http://127.0.0.1:8000` | 网关地址。远程部署时使用训练机可达的地址。 |
| `DC_API_TOKEN` | 必填（或通过 `login` 保存） | 管理员分配的 Token，只接受可见 ASCII 字符且不能含空白。 |
| `DC_CONFIG_PATH` | 用户级目录 | 覆盖用户级配置文件路径。Windows 默认 `%APPDATA%/devcompanion/config.json`，POSIX 默认 `$XDG_CONFIG_HOME/devcompanion/config.json` 或 `~/.config/devcompanion/config.json`。 |
| `DC_AGENT_NAME` | 主机名 | Agent 的显示名称。 |
| `DC_TRUST_ENV` | 开启（`1`） | 设为 `0` 时忽略系统代理等环境变量直连网关（等价于 `login --direct`）。 |
| `DC_HANG_TIMEOUT` | 120 秒 | 日志静默阈值，CLI 优先。 |
| `DC_ACTIVITY_INTERVAL` | 5 秒 | 两次采样间隔，采样耗时另计，上限 60 秒。 |
| `DC_HANG_IDLE_SAMPLES` | 3 次 | 连续低活跃样本数，范围 2–60 次。 |
| `DC_ACTIVITY_THRESHOLD` | 5% | CPU 或目标 PID 的 GPU 活跃阈值，上限 100%。CPU 占满一个逻辑核记为 100%。 |
| `DC_HANG_DECISION_TIMEOUT` | 120 秒 | 疑似假死处置窗口，上限 600 秒。 |
| `DC_HANG_AUTO_TERMINATE` | 关闭 | 训练任务设为 `1` 后，处置窗口到期且仍有新鲜低活跃样本才清理。数据任务只提醒。 |
| `DC_HANG_UNKNOWN_POLICY` | 保守等待（`wait`） | 确定任务只用 CPU 时可设为 `cpu_only`（macOS 纯 CPU 训练建议开启）。 |
| `DC_HEALTH_WINDOW` | 60 秒 | 重跑健康观察窗，CLI 优先，上限 3600 秒。 |
| `DC_DATA_STATE_DIR` | 用户级目录 | Windows 优先 `%LOCALAPPDATA%/devcompanion/downloads`。POSIX 使用 `$XDG_STATE_HOME/devcompanion/downloads` 或 `~/.local/state/devcompanion/downloads`。 |

</details>

---

## 服务端部署

以下命令从仓库根目录执行。推荐直接用向导生成 `.env`，再通过全栈 Docker Compose 一键拉起 PostgreSQL、Redis、FastAPI 网关、飞书 Worker 和 Outbox Worker。

### 1. 生成配置并一键启动

```sh
python -m server.setup
docker compose --profile full up -d --build
docker compose --profile full ps
```

`python -m server.setup` 会自动生成强随机数据库密码、Redis 密码与 Web 管理控制台管理员 Token（`DC_ADMIN_TOKEN`），只必问 **飞书 App ID 和 App Secret**（多维表格与大模型均可回车跳过，后续随时补充）。若根目录已有 `.env`，向导默认拒绝静默覆盖。

`gateway` 容器启动时会自动幂等初始化数据表并暴露 `/health` 检查、成员向导（`/`、`/setup`）、成员任务看板（`/tasks`）和本机管理员控制台（`/admin`）；网关、飞书 Worker 和 Outbox Worker 均已配置 `restart: unless-stopped`。

<details>
<summary>本地源码调试模式（仅容器跑数据库和 Redis）</summary>

如果需要在宿主机直接运行 Python 进程做开发调试，执行默认 `docker compose up -d` 仅启动 PostgreSQL 与 Redis，再分别启动三个服务：

```powershell
docker compose up -d
python -m pip install -r requirements.txt -r server/requirements.txt
python -m server.init_db
python -m server.test_infra
```

在三个独立终端分别执行：

```powershell
python -m uvicorn server.main:app --host 127.0.0.1 --port 8000
python -m server.feishu_worker
python -m server.outbox_worker
```

也可运行 [PowerShell 5.1 启动脚本](scripts/start_dev.ps1)，加入 `-NoLaunch` 仅打印启动命令。单人演示时可用 `python -m server.init_db --create-demo-users` 创建演示账号。

</details>

### 2. 配置飞书自建应用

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
| `DC_ADMIN_TOKEN` | Web 管理员控制台（`/admin`）鉴权 Token。留空时管理接口默认 Fail-Closed 返回 503。 |
| `DC_ADMIN_LOCAL_HOST_ONLY` | 默认 `true`。仅允许通过本机 `localhost` / `127.0.0.1` 打开 `/admin`，禁止通过公网隧道访问。 |
| `DC_PUBLIC_URL` | 默认空。可选配置团队成员可访问的对外网关地址，用于在 `/admin` 中预填接入说明。 |

可选模型接收有界、已脱敏的日志尾部和诊断上下文。HTTP 超时参数为 8 秒，调用或解析失败时回退规则诊断。支持 `PYTHON_DOTENV_DISABLED` 的 python-dotenv 版本可用该库级开关跳过 dotenv 加载。

</details>

---

## 团队成员开户

**管理员部署一套服务，组员在各自的训练机上安装客户端。** 管理员统一配置飞书应用，并将组员加入应用可用范围。每位组员使用独立的 DevCompanion 账号、API Token 和本人飞书账号。同一个 Token 可用于本人多台训练机。多人共用 Token 会共用任务身份，后来绑定的飞书账号会接管该账号的通知。

### 1. 确认训练机可访问网关

`127.0.0.1` 只对服务端所在机器可用。团队部署时，可以用内网 HTTPS 反向代理转发到本机网关。训练机通过校园网、办公网或 VPN 接入即可，无需在同一 Wi-Fi。手机通过飞书收卡片，只需能正常访问飞书。成员的客户端只连接网关，数据库和 Redis 留在服务端网络。

让组员在**实际运行训练的机器**上把下方示例换成团队的网关地址，再检查连接：

```powershell
Invoke-RestMethod -Uri 'https://devcompanion.example.org/health' -TimeoutSec 10
```

`status` 为 `ok` 表示网关、PostgreSQL 和 Redis 正常。连不上时先检查实际网关地址、网关监听、代理和防火墙。

### 2. 给每位成员创建账号

管理员可直接在本机打开 Web 管理控制台 `http://127.0.0.1:8000/admin`（使用 `.env` 中的 `DC_ADMIN_TOKEN` 登录）可视化添加成员、一键复制接入说明、查看系统状态或解绑飞书；也可在服务端直接运行成员管理命令（Docker 全栈部署时可通过 `docker compose --profile full exec gateway ...` 执行）：

```sh
python -m server.manage_users create <用户名> --server-url https://devcompanion.example.org
```

命令仅在创建成功时显示一次 API Token，并同时输出一段不含明文 Token 的 3 步接入指引。请通过团队认可的安全渠道将 Token 单独发给本人。常用维护命令：

```sh
python -m server.manage_users list              # 查看账号启用状态与飞书绑定状态（不显示哈希与 open_id）
python -m server.manage_users disable <用户名>  # 停用账号，阻止后续客户端认证和卡片操作
python -m server.manage_users enable <用户名>   # 重新启用账号
python -m server.manage_users rotate <用户名>   # 轮换 Token，旧 Token 立即失效
python -m server.manage_users unbind <用户名>   # 解除飞书绑定，允许成员用新飞书号重新 bind
```

数据库只存 Token 哈希，无法查询回原值。停用账号后，成员机器上已经启动的训练进程不会被强行中断。

### 3. 发放接入信息并验收

1. 管理员把网关地址、本人 API Token、机器人入口及接入指引私发给组员。需要看实验台账时，另外在飞书多维表格里给组员授权。
2. 组员打开 `/setup` 向导或按[快速开始](#快速开始)执行 `devcompanion login`、在飞书私聊完成 `bind`，再运行 `devcompanion doctor --test-card` 验证配置与手机收通知。
3. 组员运行 `devcompanion run -- python -c "print('DevCompanion smoke test')"`，确认任务正常结束且手机收到成功卡片。

---

## 系统架构

客户端在本机监控进程树和日志，脱敏后向 FastAPI 上报。PostgreSQL 保存任务与 Outbox，Redis 保存任务级指令与运行中进度缓存。飞书 Worker 通过长连接接收卡片操作，Outbox Worker 将归档写入多维表格。

![DevCompanion 三列架构图](https://raw.githubusercontent.com/Dannyzhou0512/DevCompanion/main/docs/images/architecture.png)

## 实验台账

在飞书多维表格创建七个同名文本字段。`时间` 按 `YYYY-MM-DD HH:MM:SS` 字符串写入。

| 时间 | 任务名 | 结局状态 | 启动参数 | Git版本 | 核心指标与原因 | 处置动作 |
| --- | --- | --- | --- | --- | --- | --- |
| 文本 | 文本 | 文本 | 文本 | 文本 | 文本 | 文本 |

- **实验结果对比表**：筛选「结局状态 = 成功」，展示任务名、时间、Git版本、最佳和最终指标。启用扩展列后，分类实验可按 `best_val_acc` 降序，回归实验可按 `best_rmse` 升序。
- **排坑错题本**：筛选「结局状态不等于成功」，按时间降序，展示启动参数、核心指标与原因、处置动作。只看异常时，再排除「数据就绪」「清洗完成」等数据阶段成功状态。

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

**v1.3.0 的使用边界**

- 有 `.aria2` 控制文件时需本机手动续传。保留分片和控制文件，核对源标识与长度后，再执行原 `aria2c -c` 命令。
- Windows 上 `nvidia-smi pmon` 无法可靠按 PID 归因时，可能持续报告 `shared_unknown`。训练任务默认保守等待，真实空转可能不会触发通知。Windows 进程树 CPU 采样已切至原生 Win32 `ctypes` API（macOS 提供轻量 `ps` 兜底）；Linux GPU 归因和原生 `aria2c` 中断恢复仍待真机补测。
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

- 补齐 Linux GPU 与原生 `aria2c` 真机覆盖。
- Python / Jupyter 极简 SDK 接入与多实验指标 CSV 导出。
- 面向海外用户的多通道通知扩展（Telegram / Slack / Discord）。

## 排障与验收

<details>
<summary>常见问题</summary>

- **PowerShell 输出暂停**：Windows 控制台 QuickEdit 选中文本会暂停输出，按 Enter 或右键取消选中，也可在终端属性中关闭快速编辑。
- **代理导致超时**：如训练机开启了系统代理，可使用 `devcompanion login --direct` 或设置 `DC_TRUST_ENV=0` 直连网关。
- **飞书无消息或按钮无效**：检查应用版本和可用范围、权限、两项长连接订阅、Worker 与 `ping` 绑定状态。核对卡片任务 ID 和客户端是否仍在等待。
- **多维表格无记录**：核对 `bitable:app`、应用编辑权限、七个字段名和表格标识。用 `python -m server.outbox_worker --once` 检查待发状态和发送统计。
- **Redis 端口冲突**：调整 `REDIS_PORT`，让 Compose 的映射和服务端端口、认证配置一致。
- **预处理长期静默**：调大 `--hang-timeout`，或收到疑似假死告警后选「继续等待」。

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
