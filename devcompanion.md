# DevCompanion 科研实验全生命周期主动感知与飞书跨端协同系统 — 全流程开发实施指南

> **项目定位**：面向科研人员与算法工程师的零代码侵入式（`dc run <cmd>`）实验大管家。统一接管“正常完成发喜报填表、显存/异常崩溃一键降参重启、无报错假死空转双保险检测、大数据集下载清洗就绪与断点续传”四大核心科研结局。
> **核心工程原则**：一条闭环竖井优先、只读观测与隔离预演、敏感凭证 100% 本地脱敏回填、模块间加性优雅降级（Additive Graceful Degradation）。

---

## 零、 推荐仓库目录结构与核心依赖清单

### 1. 标准项目目录树
在开始第一阶段编码前，建议按如下高内聚、低耦合结构初始化工程目录：

```text
dev-companion/
├── pyproject.toml                  # 打包配置（定义 dc 命令行入口，支持 pip install -e .）
├── .env.example                    # 环境变量模板（飞书密钥、多维表格 Token、LLM API Key）
├── README.md                       # 项目说明、飞书配置图文教程与效果 GIF 演示
├── src/
│   └── companion/
│       ├── __init__.py
│       ├── config.py               # 集中参数配置中心（阈值、白名单、超时时间等显式配置）
│       ├── cli.py                  # 命令行入口：解析 dc run <command> 与初始化向导
│       ├── storage.py              # SQLite WAL 模式持久化：任务状态机、幂等锁、离线补传队列
│       ├── watcher.py              # 核心进程接管引擎：实时捕获 stdout/stderr 环形缓冲与退出码
│       ├── hang_detector.py        # 静默假死检测器：日志静止时长 + psutil/pynvml 负载双保险
│       ├── sanitizer.py            # 隐私门禁：正则 + 香农信息熵脱敏，本地占位符映射与逆向回填
│       ├── ai_brain.py             # 结构化大模型引擎：崩溃诊断/调参建议 + 正常结束指标提取
│       ├── sandbox.py              # 轻量前置验证：参数白名单安检 + 隔离 Git Worktree 语法冒烟
│       ├── presence.py             # 在席/离席感知：检测键鼠空闲时长，决定走桌面轻提示还是飞书推送
│       ├── feishu_bot.py           # 飞书 WebSocket 长连接客户端：发 4 种卡片 + 3s 内异步回调响应
│       ├── runner.py               # 受控执行器：本地回填密钥、安全重启进程、60s 健康观察与 2 次熔断
│       └── bitable_sync.py         # 飞书多维表格同步：自动写入《实验结果对比表》与《排坑错题本》
└── tests/                          # 模拟故障“假靶子”脚本与单元测试
    ├── mock_success.py             # 模拟训练正常完成并输出 val_acc / loss 指标
    ├── mock_oom.py                 # 模拟 batch_size > 32 时触发 CUDA OOM 崩溃
    ├── mock_hang.py                # 模拟进程不退出但日志静止、GPU 占空转的“假死”
    ├── mock_download.py            # 模拟大数据集下载中断与断点续传
    └── mock_secret.py              # 模拟包含 API Key、内网 IP 与数据库密码的脏日志
```

### 2. 核心 Python 依赖库（`Python >= 3.11`）
* **通信与飞书生态**：`lark-oapi`（官方 SDK，支持免公网 IP 的 WebSocket 长连接与 Bitable API）
* **模型推理与结构化校验**：`openai`（兼容主流大模型接口）、`pydantic>=2.0`（强制 JSON Schema 输出约束）
* **系统与硬件监控**：`psutil`（跨平台进程树与 CPU/内存监控）、`nvidia-ml-py`（`pynvml`，低开销查询 NVIDIA 显卡利用率）
* **命令行与桌面兜底**：`typer` / `rich`（终端美观输出）、`plyer`（Windows/Linux 桌面轻量气泡提示）

---

## 第一阶段：搭建环境、配置飞书底座与编写“假靶子”脚本（第 1 天）

**阶段目标**：避免每次调试都等真实模型跑半小时才出错，先配好飞书机器人免服务器长连接，并写出 5 个能在几秒内精准复现所有场景的模拟测试脚本。

### 1.1 飞书开放平台零服务器配置（约 15 分钟）
1. 登录 [飞书开放平台](https://open.feishu.cn/)，点击「创建企业自建应用」，命名为 `DevCompanion 实验哨兵`。
2. **开启机器人能力**：在应用能力中添加「机器人」。
3. **配置权限管理**：开通以下核心权限（并发布一个测试版本使权限生效）：
   * `im:message`、`im:message:send_as_bot`（发送交互卡片消息）
   * `bitable:app`（读写飞书多维表格记录）
4. **开启长连接模式（核心）**：进入「事件与回调」$\rightarrow$「事件配置」，订阅方式选择**「使用长连接接收事件」**（无需购买云服务器、域名或配置内网穿透），并添加「卡片回传交互（`card.action.trigger`）」回调。
5. **创建飞书多维表格**：
   * 新建一张多维表格，包含字段：`任务ID(文本)`、`时间(日期)`、`任务名称(文本)`、`运行结局(单选：正常喜报/显存崩溃/假死重启/下载完成)`、`启动命令与参数(文本)`、`Git版本(文本)`、`核心指标或报错原因(文本)`、`处置动作与结果(文本)`。
   * 在表格顶部新建两个筛选视图：**《实验结果对比表》**（筛选 `运行结局 = 正常喜报`）和 **《排坑错题本》**（筛选 `运行结局 != 正常喜报`）。

### 1.2 集中配置中心（`config.py`）
将所有环境密钥与运行阈值显式集中管理，杜绝硬编码：
* `FEISHU_APP_ID` / `FEISHU_APP_SECRET` / `FEISHU_USER_OPEN_ID`（接收消息的个人 ID）
* `BITABLE_APP_TOKEN` / `BITABLE_TABLE_ID`
* `LLM_API_KEY` / `LLM_BASE_URL` / `LLM_MODEL_NAME`
* **运行阈值配置**：
  * `SHORT_CMD_MIN_SECONDS = 60`（少于 60 秒的普通命令如 `ls`、`git status` 正常退出不发喜报）
  * `HANG_LOG_IDLE_SECONDS = 900`（日志静止 15 分钟触发假死检查）
  * `HANG_LOAD_THRESHOLD = 5.0`（GPU 与 CPU 利用率均低于 5% 判定为空转）
  * `HEALTH_WATCH_SECONDS = 60`（远程重启后健康观察窗口时长）
  * `MAX_RESTART_FUSE = 2`（同一任务连续重启崩溃上限，达 2 次强制熔断）
  * `SAFE_PARAM_WHITELIST = ["--batch-size", "--grad-accum-steps", "--num-workers", "--lr"]`

### 1.3 编写 5 个“假靶子”测试脚本（`tests/`）
* **`tests/mock_oom.py`**：接收 `--batch-size`，若 `> 32` 则运行 3 秒后打印标准 PyTorch 报错 `torch.cuda.OutOfMemoryError: CUDA out of memory. Tried to allocate 2.00 GiB` 并 `sys.exit(1)`；若 `<= 32` 则运行 5 秒后打印 `Training finished! val_acc: 0.8842` 并 `sys.exit(0)`。
* **`tests/mock_hang.py`**：启动后打印 2 行初始化日志，随后进入 `while True: time.sleep(10)`（模拟数据加载死锁或断网重连，CPU/GPU 占用率为 `0%`）。
* **`tests/mock_success.py`**：模拟完整训练输出多轮 Epoch 日志，最后打印 `Best Epoch 20 | val_acc: 0.9315 | val_loss: 0.1840`，退出码 `0`。
* **`tests/mock_secret.py`**：在模拟报错堆栈中故意打印 `OPENAI_API_KEY=sk-proj-98a7b6c5d4e3f2a10000` 和 `DB_URL=postgres://admin:Pass123456@10.24.18.99:5432/exp`，验证脱敏门禁。

### 1.4 阶段一验收标准
* 飞书自建应用发布成功，拿到 `App ID`、`App Secret` 及多维表格 `App Token`、`Table ID`。
* 单独运行 `tests/` 下的 5 个脚本，能稳定在 5 秒内复现预期输出与退出码。

---

## 第二阶段：打通“终端接管 + 飞书发卡 + 手机按钮回调”最小闭环（第 2～3 天）

**阶段目标**：先不接入大模型和复杂算法，彻底打通“本地终端命令崩溃 $\rightarrow$ 手机飞书弹出卡片 $\rightarrow$ 手机点击按钮 $\rightarrow$ 本地收到指令并更新卡片状态”的双向通信主干。

### 2.1 命令行入口与进程监控器（`cli.py` + `watcher.py`）
1. **零侵入包装**：通过 `pyproject.toml` 注册 console script `dc = "companion.cli:main"`。用户输入 `dc run python train.py --batch-size 64` 时，解析出子命令列表并启动子进程。
2. **双流非阻塞读取与环形缓冲**：
   * 使用 `asyncio.create_subprocess_exec` 启动子进程，合并或分别异步读取 `stdout` 和 `stderr`。
   * 一方面将输出**原封不动实时打印**到用户当前终端（保证用户本地视觉体验零改变）；另一方面维护一个固定长度的 `collections.deque(maxlen=60)` 环形缓冲区，仅保留最近 60 行日志及每行到达的时间戳 `last_output_ts`。
3. **短命令重复报错状态机（防打扰）**：
   * 若命令运行时间 `< 60s` 且非零退出，计算报错尾行的签名哈希（剔除时间戳与内存地址）；在本地 SQLite 中统计 10 分钟内同签名出现次数，**满 3 次才触发告警**，单次手滑拼错命令保持静默。

### 2.2 SQLite WAL 状态与幂等存储（`storage.py`）
* 开启 `PRAGMA journal_mode=WAL;` 保证守护进程与飞书回调线程并发读写不锁库。
* 建立两张核心表：
  1. `task_runs`：记录 `run_id`、原始命令、工作目录、Git 版本、开始时间、当前状态（`RUNNING` / `AWAITING_USER` / `RESTARTING` / `RESOLVED` / `FUSED`）、累计重启次数 `restart_count`。
  2. `callback_idempotency`：以飞书回调的 `event_id`（或 `run_id + action_seq`）为主键，防止移动网络抖动或用户连点按钮导致重复重启多个训练进程。

### 2.3 飞书 WebSocket 长连接与 3 秒异步解耦（`feishu_bot.py`）
1. **长连接启动**：使用 `lark.ws.Client` 在后台线程建立长连接，自动重连断线。
2. **交互卡片构建器**：编写通用的飞书 Interactive Card JSON 生成函数，支持 4 种颜色主题（绿色-喜报、蓝色-数据就绪、红色-崩溃告警、橙色-假死预警），按钮附带结构化 `value` 载荷（如 `{"run_id": "...", "action": "restart_downscale", "param": "--batch-size", "new_val": "32"}`）。
3. **防 3 秒超时坑点（关键）**：
   * 飞书服务器要求卡片回调接口必须在 **3 秒内返回 HTTP/WS 响应**，否则会判定超时并重发回调。
   * 收到点击事件后，主回调线程仅执行：**查 `callback_idempotency` 去重 $\rightarrow$ 写入幂等记录 $\rightarrow$ 丢入 `asyncio.Queue` 后台任务队列 $\rightarrow$ 100ms 内立即返回 `P2CardActionTriggerResponse` 更新卡片为“指令已接收，正在执行...”**。

### 2.4 阶段二验收标准
* 执行 `dc run python tests/mock_oom.py --batch-size 64`，程序崩溃后 2 秒内手机飞书收到红色告警卡片。
* 连续快速点击手机卡片按钮 3 次，本地日志确认只触发了 1 次后台动作，且飞书卡片状态自动刷新为已响应。

---

## 第三阶段：接入“密钥打码回填”与“AI 大脑诊断 + 安全受控重启”（第 4～5 天）

**阶段目标**：补齐隐私安全边界与智能决策能力，实现“自动分析 OOM 原因 $\rightarrow$ 手机点一下自动把 `batch_size` 减半重跑 $\rightarrow$ 观察 60 秒确认存活”。

### 3.1 确定性隐私脱敏与本地映射回填（`sanitizer.py`）
1. **双模确定性过滤**：
   * **第一层（高置信度正则库）**：匹配常见模型密钥前缀（`sk-`、`ak-`、`ghp_`、`cli_`）、内网 IPv4 地址（`10.*`、`172.16-31.*`、`192.168.*`）、数据库连接 URI（`://user:pass@`）及系统用户家目录绝对路径（`/home/xxx/`、`C:\Users\xxx\`）。
   * **第二层（香农信息熵检测器）**：针对正则未覆盖的自定义密钥变量赋值（如 `SECRET_TOKEN=...`），计算值字符串的香农熵 $H(X) = -\sum p_i \log_2 p_i$；对长度 $\ge 16$ 且 $H(X) > 4.2$ 的高随机度字符串自动拦截。
2. **双向占位符保险库**：
   * 脱敏时将敏感串替换为 `<SECRET_1>`、`<SECRET_2>`，并在本地内存字典（及加密 SQLite 字段）中保存 `{"<SECRET_1>": "原始明文"}`。
   * 发往云端大模型和飞书卡片的文本**全部使用脱敏版**；当本地 `runner.py` 需要执行修改后的命令或应用代码补丁时，调用 `restore_secrets(text, vault)` 在本地内存中无损回填真实参数。

### 3.2 结构化大模型诊断引擎（`ai_brain.py`）
* **上下文高信噪比打包**：收集 `脱敏后的最后 50 行日志` + `脱敏后的启动命令` + `git diff --stat` + 报错文件局部代码切片（借助 Python `ast` 提取报错行所在函数体；若 AST 解析失败则自动降级为纯日志文本）。
* **Pydantic 强类型输出约束**：
  ```python
  class CrashDiagnosis(BaseModel):
      root_cause: str          # 一句话通俗归因（如：显存不足导致张量分配失败）
      error_category: Literal["CUDA_OOM", "CODE_BUG", "ENV_MISSING", "NETWORK_IO", "OTHER"]
      confidence: float        # 置信度 0.0 ~ 1.0
      suggested_action: Literal["DOWNSCALE_PARAM", "APPLY_PATCH", "RESUME_CMD", "MANUAL_ONLY"]
      target_param: str | None # 如 "--batch-size"
      new_value: str | None    # 如 "32"
      unified_diff: str | None # 仅针对小代码错误的补丁
  ```
* 设置 `timeout=20s` 硬超时，若大模型接口超时或返回异常，立即触发**加性降级**——直接发送包含尾部脱敏日志的保底告警卡片，不阻塞主流程。

### 3.3 安全受控重启器与熔断保护（`runner.py`）
1. **白名单参数安检门**：若模型建议 `DOWNSCALE_PARAM`，确定性校验器强制检查 `target_param` 是否在 `SAFE_PARAM_WHITELIST` 中，且 `new_value` 必须为合法数值（例如新 `batch_size` 必须小于原值且 $\ge 1$），严禁拼接任何 Shell 特殊字符（`;`、`&&`、`|`、`` ` ``）。
2. **60 秒健康观察窗口（Health Watch）**：
   * 手机点击「降参重启」后，回填本地环境变量并拉起新进程，状态置为 `RESTARTING`。
   * 启动异步计时器观察 `60 秒`：若 60 秒内进程平稳运行未退出，更新飞书卡片为**“✅ 已通过 60s 健康观察，任务恢复正常运行”**，状态转为 `RUNNING`；若 60 秒内再次非零退出，则触发熔断检查。
3. **连崩 2 次熔断停止**：每次自动重启使 `restart_count += 1`；一旦 `restart_count >= 2` 仍崩溃，系统立即锁死自动重启按钮，向飞书推送“⚠️ 连续重启 2 次仍失败，请回工位排查模型结构或数据问题”并停止自动干预。

### 3.4 阶段三验收标准
* 运行 `dc run python tests/mock_secret.py`，验证发给大模型的请求体及手机飞书卡片中 100% 不含明文密钥和内网 IP。
* 运行 `dc run python tests/mock_oom.py --batch-size 64`，手机点击「降参为 32 并重启」，电脑自动启动 `--batch-size 32` 实例并成功跑通。

---

## 第四阶段：扩展“喜报、假死检测、下载哨兵”与多维表格记账（第 6～8 天）

**阶段目标**：复用前三阶段的底座，补齐另外三种高频科研结局，实现飞书多维表格双视图自动沉淀。

### 4.1 实验正常完成发“喜报”与指标提取（`metric_extractor.py`）
* **触发条件**：`exit_code == 0` 且任务运行时长 `>= 60s`。
* **执行流程**：
  1. 提取当前 Git 短版本号（`git rev-parse --short HEAD`，非 Git 目录则记为 `N/A`）与脱敏后的最后 50 行输出日志。
  2. 调用 `ai_brain.py` 的指标抽取模式，输出标准化指标字典（如 `{"val_acc": "0.9315", "val_loss": "0.1840"}`）。
  3. 推送绿色**「🎉 实验完成喜报卡片」**（展示总耗时、核心指标对比、Git 版本），并写入飞书多维表格。

### 4.2 静默假死空转双保险检测器（`hang_detector.py`）
* **防误杀双保险机制**：避免把正常的大型 Epoch 训练误判为假死，后台协程每 30 秒采样一次进程树状态，必须**同时满足**以下两个条件且持续 3 个采样周期（90 秒）才触发告警：
  1. **日志活性静止**：`time.time() - watcher.last_output_ts >= 900`（连续 15 分钟无任何标准输出/错误刷新）。
  2. **硬件算力空转**：通过 `psutil` 统计目标进程及其所有子进程的 CPU 占用率总和 `< 5.0%`，且通过 `pynvml`（或 `nvidia-smi --query-gpu=utilization.gpu`）检测到相关 GPU 算力利用率 `< 5.0%`。
* **飞书卡片交互**：推送橙色**「💤 疑似程序假死空转预警」**，提供两个按钮：
  * **`[ 强行终止并重启任务 ]`**：向原进程树发送 `SIGTERM`（超时 5 秒发 `SIGKILL`）释放显卡后原参数重跑。
  * **`[ 没卡死，继续再等 30 分钟 ]`**：重置计时器并将本次任务静止阈值动态上调 30 分钟。

### 4.3 大数据集下载与清洗哨兵
* **识别与处置**：针对包含 `wget`、`curl`、`huggingface-cli`、`gdown`、`tar`、`unzip` 或预处理脚本的任务：
  * 正常结束（`exit_code == 0`）：推送蓝色**「✅ 数据准备就绪」**卡片，提醒研究者可以启动下一步训练。
  * 非零退出（网络中断）：卡片提供**`[ 一键断点续传 ]`**按钮，自动补全断点续传标志（如 `wget -c` / 原命令重跑）继续拉取。

### 4.4 飞书多维表格自动记账（`bitable_sync.py`）
* 封装飞书 `bitable.v1.app_table_record.create` 接口。
* 每次事件进入终态（`RESOLVED` 或 `FUSED`）时，自动将任务名、运行结局、启动参数、Git 版本、核心指标或 AI 根因诊断及最终处置动作写入多维表格；用户在飞书里切换视图即可分别查看**《实验结果对比表》**和**《排坑错题本》**。

### 4.5 阶段四验收标准
* 依次运行 `mock_success.py`、`mock_hang.py`（调试时可将静止阈值临时设为 `15s`）和模拟下载脚本，飞书分别收到对应颜色卡片，且多维表格两个筛选视图自动新增规范记录。

---

## 第五阶段：完善“加性降级鲁棒性”与在席分流机制（第 9～10 天）

**阶段目标**：确保工具在真实复杂实验室环境中“绝不拖累主任务、绝不轰炸坐在电脑前的用户、单模块故障自动降级”。

### 5.1 在席 / 离席智能通道路由（`presence.py`）
* **在席状态判定**：通过跨平台系统空闲时间检测（Windows 调用 `GetLastInputInfo`，Linux/macOS 检测终端 TTY 活跃时间或 `xprintidle`），若键鼠空闲时间 `< 180s`（3 分钟内正在操作电脑），判定为**在席（AT_DESK）**。
* **分流策略**：
  * **在席状态**：不向手机飞书发送告警卡片（避免手机桌面双端重复弹窗打扰心流），仅在本地终端打印醒目 `Rich` 面板或通过 `plyer` 弹出系统右下角轻量气泡。
  * **离席 / 夜间状态**：空闲时间 `>= 180s` 或处于设定的夜间免打扰时段外挂机状态，全部走飞书移动端卡片闭环。

### 5.2 代码级小补丁隔离沙箱预验证（`sandbox.py`）
* 仅当 AI 诊断结果为 `CODE_BUG`（如变量拼写错误、文件路径配置小错误）且生成了 `unified_diff` 时触发：
  1. 在系统临时目录执行 `git worktree add --detach /tmp/dc_sbx_<id>` 秒级创建零拷贝隔离分支（**注意：`CUDA_OOM` 场景严禁进入此分支，防止抢占主显卡显存**）。
  2. 在隔离目录中执行 `git apply` 打入补丁，并运行 `python -m py_compile` 语法检查或快速干跑（设置 `15s` 硬超时）。
  3. 无论验证通过与否，`finally` 块强制执行 `git worktree remove --force` 清理临时目录。验证通过则在卡片上打上**「🛡️ 已通过隔离沙箱语法冒烟实证」**标签；验证失败则静默丢弃补丁，自动降级为纯文本根因诊断。

### 5.3 断网离线缓冲与自动补传
* 若调用飞书多维表格 API 时发生网络超时，将待写入的 JSON 载荷标记为 `PENDING_SYNC` 存入本地 SQLite `sync_queue` 表；下次任意命令执行或长连接心跳恢复时，后台协程自动将积压记录补传至飞书表格。

### 5.4 阶段五验收标准
* 故意断开网络或填入错误的大模型 Key 运行 `dc run`，验证宿主训练脚本完全不受影响正常执行，且本地降级日志与离线队列工作正常。

---

## 第六阶段：真实 GPU 实验压测、基准评测与开源发布（第 11～14 天）

**阶段目标**：在真实科研训练任务中检验系统稳定性，产出可复现的评测数据与开源交付物。

### 6.1 构建标准化评测集（`eval/Bench-DevCompanion`）
* 整理 30 组可一键复现的科研常见场景用例（涵盖 8 组正常实验指标提取、8 组不同框架 `CUDA OOM` 崩溃、6 组静默假死空转、4 组大文件下载中断、4 组含混合敏感凭证日志）。
* 编写自动化评测脚本 `eval/run_benchmark.py`，一键输出六项核心指标报告：**守护进程空闲 CPU/内存占用、敏感凭证 100% 脱敏与回填准确率、正常指标提取准确率、OOM 一键降参重启恢复率、误打扰率（IDQ）及飞书端到端响应延迟**。

### 6.2 真实科研挂机试用与迭代
* 在实验室 GPU 服务器（Linux）与个人开发机（Windows）上使用 `dc run` 连续跑通至少 10 次真实深度学习模型训练与数据集预处理任务，收集真实异常边界情况并微调 Prompt 与阈值参数。

### 6.3 开源发布上线（GitHub + PyPI）
1. **录制演示动图（GIF）**：录制一段 20 秒完整闭环演示——左侧终端运行训练触发 `CUDA OOM` $\rightarrow$ 右侧手机飞书秒收诊断卡片 $\rightarrow$ 手指点击「调小参数重跑」 $\rightarrow$ 左侧终端自动降参恢复运行、右侧多维表格自动新增记录。
2. **推送至 GitHub**：完善 `README.md`（包含架构图、演示 GIF、飞书机器人 3 分钟配置图文步骤及评测榜单），打上 `v1.0.0` Release 标签。
3. **打包发布至 PyPI**：
   ```bash
   python -m build
   twine upload dist/*
   ```
   发布成功后，任何用户只需在自己的 Conda 环境中执行 `pip install dev-companion` 即可直接启用 `dc run` 全套能力。