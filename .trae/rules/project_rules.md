# 项目开发规范（强制约束）

> 本文件为后续所有开发的强制约束。任何代码、配置、脚本的改动都必须遵守以下规则，不得以“临时验证”“先跑通再说”等理由绕过。

## 1. 架构定位：端云分离架构，支持多人协作测试

- `server/`：中心控制面
  - FastAPI
  - 唯一飞书 WebSocket 长连接（全系统只有这里持有飞书应用凭证）
  - PostgreSQL（持久化）
  - Redis（队列、去重、缓存）
- `client/`：轻量 CLI 客户端
  - 零数据库依赖
  - 零 Redis 依赖
  - 零飞书密钥
  - 仅通过 HTTP 与 `server/` 通信
- `tests/`：模拟训练任务靶子脚本，命名 `mock_*.py`

## 2. 驱动与 Windows 兼容性

- 数据库与缓存层统一使用：
  - 同步 `SQLAlchemy 2.x` + `psycopg[binary]`（psycopg3）
  - 同步 `redis-py`
- 目的：避免 Windows `ProactorEventLoop` 与异步驱动冲突，同时便于与飞书长连接后台线程配合。
- 所有文件读写、子进程输出统一使用 `UTF-8`，并加 `errors="replace"`。
- 子进程环境变量强制设置 `PYTHONUNBUFFERED=1`。
- 模拟脚本 `print` 必须加 `flush=True`。

## 3. 安全与配置红线

- 所有密钥严禁硬编码，包括但不限于：
  - `FEISHU_APP_ID`
  - `FEISHU_APP_SECRET`
  - `LLM_API_KEY`
  - `POSTGRES_PASSWORD`
  - `REDIS_PASSWORD`
- 所有密钥统一从根目录 `.env` 读取。
- `.env` 必须被 `.gitignore` 忽略。
- 客户端 `API Token` 在 PostgreSQL 中只存 SHA-256 哈希，不存明文。
- 绝不在日志中打印任何密钥或完整 Token。
- 后续日志脱敏映射表仅留在客户端本地，绝不上传至 `server/`、PostgreSQL 或 Redis。

## 4. 飞书回调与幂等原则

- 飞书回调必须在 3 秒内返回响应，处理顺序固定为：
  1. 查 Redis `SET NX EX` 去重
  2. 校验操作者 `open_id` 归属
  3. 立即返回 Toast
  4. 将执行指令写入目标 `agent_id` 的 Redis 队列
- 同一个飞书应用只允许 `server/` 维护长连接，严禁在 `client/` 中直连飞书。

## 5. 编码节奏与验证

- 集中可调参数放在各模块顶部或 `config.py`。
- 严禁跳过本轮范围提前实现未要求的功能（如 LLM 诊断、脱敏、假死检测）。
- 每轮完成必须给出可直接复制运行的终端自检命令与预期结果。
- 不要修改已有已通过的文件，除非本轮明确要求。
