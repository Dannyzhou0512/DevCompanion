# 项目开发规范（强制约束）

> 本文件为 DevCompanion 仓库的工程规范与架构红线，所有代码、配置与脚本改动均须遵守。

## 1. 架构定位：端云分离，强解耦隔离

- `server/`：中心控制面
  - FastAPI 网关（含零构建 Web 接入向导 `/setup`、成员任务看板 `/tasks`、本机管理控制台 `/admin`）
  - 唯一飞书 WebSocket 长连接 Worker（全系统只有 `server/` 持有飞书应用凭据）
  - Outbox Worker（`SKIP LOCKED` + `client_token` 幂等投递飞书多维表格）
  - PostgreSQL（任务、事件、用户与 Outbox 持久化）
  - Redis（幂等去重、心跳与实时进度缓存、任务级指令队列、重试计数）
- `client/`：轻量 CLI 客户端（PyPI 分发包 `devcompanion-client`）
  - 仅允许依赖标准库、`httpx` 与 `python-dotenv`
  - 零数据库依赖、零 Redis 依赖、零飞书密钥、严禁导入 `server/` 下任何模块
  - 仅通过 HTTP 与 `server/` 通信
- `tests/`：离线回归测试、评测基准与模拟脚本（`mock_*.py`）

## 2. 跨平台与驱动约定

- 数据库与缓存层统一使用同步 `SQLAlchemy 2.x` + `psycopg[binary]` 与同步 `redis-py`，避免 Windows 事件循环冲突并兼容飞书长连接线程。
- 所有文件读写、子进程输出统一使用 `UTF-8` 并加 `errors="replace"`；子进程默认设置 `PYTHONUNBUFFERED=1`。
- 进程树清理与 CPU 采样同时兼容 Linux（`/proc` + `os.killpg`）、macOS（`ps` + `os.killpg`）与 Windows（Win32 `ctypes` + `taskkill /T /F`）。
- 客户端与服务端版本号分别维护在 `client/__init__.py`（`pyproject.toml` 动态读取）与 `server/__init__.py`，CI 强制校验一致。

## 3. 安全与隐私红线

- 所有密钥严禁硬编码（`FEISHU_APP_ID`、`FEISHU_APP_SECRET`、`LLM_API_KEY`、`POSTGRES_PASSWORD`、`REDIS_PASSWORD`、`DC_ADMIN_TOKEN` 等），统一从根目录 `.env` 或环境变量读取，`.env` 必须由 `.gitignore` 忽略。
- 成员 `API Token` 在数据库中仅存 SHA-256 哈希；严禁在日志、终端或页面 URL 中暴露明文密钥。
- 日志与启动参数在客户端本地完成正则/凭据脱敏后才允许上传，服务端在诊断、卡片与归档出口再次脱敏；数据阶段原始路径与日志留在本地。
- Web 管理台默认 Fail-Closed（未配置 `DC_ADMIN_TOKEN` 返回 503）且默认仅允许本机 `localhost` / `127.0.0.1` / `[::1]` 访问。

## 4. 飞书回调、幂等与发布纪律

- 飞书消息事件通过 Redis `SET NX EX` 去重；卡片回调通过数据库任务级行锁（`FOR UPDATE`）+ 状态守卫防连点，先提交数据库再下发指令，并原地刷新卡片。
- 同一个飞书应用仅维护单个 `feishu_worker` 长连接，严禁客户端直连飞书。
- 每次提交前须通过离线回归测试（`python -B -m tests.run_offline`）与客户端隔离校验；发布新版本客户端时须同步提升版本号并通过打 `v*` 标签触发 GitHub Actions OIDC Trusted Publishing。
