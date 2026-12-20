# DevCompanion 发版前真机验收（Windows PowerShell 5.1）

使用当前工作区版本的网关、飞书 Worker、客户端，以及隔离的飞书自建应用、测试私聊和测试多维表格。用有权限的现有测试用户和配套凭据。需要人工点击的步骤标在对应命令前。执行前确认网关与飞书 Worker 已连接同一测试 Redis、PostgreSQL 与飞书应用。

## 每个客户端终端的准备

从 PowerShell 5.1 在 A、B 两个终端分别执行此段。并发时使用同一测试用户和同一 `DC_AGENT_NAME`，每个终端使用各自的临时工作目录。凭据如已由测试环境注入，可直接复用。

```powershell
$dcRepo = 'D:\project_trae'
$env:PYTHONPATH = $dcRepo
$env:DC_SERVER_URL = 'http://127.0.0.1:8000'
$env:DC_AGENT_NAME = 'release-acceptance-shared'
$env:DC_HANG_AUTO_TERMINATE = '0'
$dcWork = Join-Path ([IO.Path]::GetTempPath()) ('devcompanion-check-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $dcWork | Out-Null
Set-Location -LiteralPath $dcWork

if (-not $env:DC_API_TOKEN) {
    $dcSecret = Read-Host '测试用户 Token' -AsSecureString
    $env:DC_API_TOKEN = ([System.Net.NetworkCredential]::new('', $dcSecret)).Password
    $dcSecret.Dispose()
    Remove-Variable dcSecret
}
```

以下命令用 `python -m client.cli` 测试本地工作区，避免与同版本号的已安装 PyPI 包混淆。每次运行请记录客户端公布的任务 ID，后续用该 ID 匹配手机卡片。

## 训练成功和快速连崩熔断

在 A 执行第一条，等待成功喜报。预期退出码 `0`，指标包含 `val_acc` 与 `train_loss`。

```powershell
python -m client.cli run -- python (Join-Path $dcRepo 'tests\mock_success.py')
"mock_success exit=$LASTEXITCODE"
```

测试网关和飞书 Worker 应允许至少一次自动重跑。使用规则诊断的默认 OOM 降参，确认第一次卡片建议的 batch size 仍大于 32（通常为 256）。执行下列命令后，点本次任务的「降参重跑」一次，观察重跑进程立即 OOM、快速连崩告警，最后退出 `3`。

```powershell
python -m client.cli run --health-window 60 -- python (Join-Path $dcRepo 'tests\mock_oom.py') --batch-size 512
"mock_oom exit=$LASTEXITCODE"
```

## 同 Agent 双终端隔离

在 A 启动静默任务。本节刻意设置 CPU-only，以便在本机 GPU 归因不明时仍能产生疑似假死卡，并保留进程。

```powershell
$env:DC_HANG_UNKNOWN_POLICY = 'cpu_only'
python -m client.cli run --hang-timeout 8 -- python (Join-Path $dcRepo 'tests\mock_hang.py')
```

保持 A 运行。在 B 启动 OOM 任务。只点 B 的 OOM 卡片「降参重跑」一次，核对两个任务 ID 不同、Agent 相同，B 由 64 降至 32 并成功，A 始终存活。可分别再做一轮点 B 的「忽略」，A 同样保留。验证结束后在 A 按 Ctrl+C，清理该测试进程。

```powershell
python -m client.cli run -- python (Join-Path $dcRepo 'tests\mock_oom.py') --batch-size 64
"concurrent mock_oom exit=$LASTEXITCODE"
```

## 并发排空测试 Outbox

在带有已注入测试服务端变量的管理终端执行。先暂停测试环境的常驻 Outbox Worker，并让至少一项测试归档处于待发状态。记录对应的任务和归档，两个进程并行结束后核对同一待发记录只进表一次。若都显示 `scanned=0`，本次只验证了启动，需先准备待发归档再测。

```powershell
Set-Location -LiteralPath 'D:\project_trae'
$env:PYTHON_DOTENV_DISABLED = '1'
$dcPython = (Get-Command python.exe -ErrorAction Stop).Source
$dcWorkers = @(1..2 | ForEach-Object {
    Start-Process -FilePath $dcPython -ArgumentList @('-m','server.outbox_worker','--once') -NoNewWindow -PassThru
})
$dcWorkers | ForEach-Object {
    $_.WaitForExit()
    "Outbox PID=$($_.Id) exit=$($_.ExitCode)"
}
```

`PYTHON_DOTENV_DISABLED` 需要支持此开关的 python-dotenv（1.2.0 或更新）。管理终端使用测试环境自身的配置注入方式。测试后按原运维方式恢复测试环境 Worker。

## 下载成功、断线续传和源变化保护

另开终端 C。从仓库目录执行以下命令，每次只启动一个模式。切换模式前用 Ctrl+C 停止上次服务。启动时打印 URL、预期 1 MiB 大小和 SHA-256。用 `curl.exe` 避免 PowerShell 5.1 把 `curl` 解析为别名。下载命令里的 `-C -` 是 DevCompanion 识别的原生续传选项。

```powershell
Set-Location -LiteralPath 'D:\project_trae'
python tests\mock_range_server.py --port 8765 --mode normal
# 其余模式逐次执行
# python tests\mock_range_server.py --port 8765 --mode disconnect
# python tests\mock_range_server.py --port 8765 --mode etag_change
# python tests\mock_range_server.py --port 8765 --mode shrink
# python tests\mock_range_server.py --port 8765 --mode range_416
```

在 A 或 B 客户端终端，每切换一个服务模式就执行一次。每次使用新的输出文件，保留此前的分片供核对。

```powershell
$dcFile = Join-Path $dcWork ('artifact-' + [guid]::NewGuid().ToString('N') + '.bin')
python -m client.cli run --task-type download --data-path $dcFile -- curl.exe -C - -o $dcFile 'http://127.0.0.1:8765/data'
$dcExit = $LASTEXITCODE
"download exit=$dcExit"
if (Test-Path -LiteralPath $dcFile) {
    Get-Item -LiteralPath $dcFile | Select-Object Length
    Get-FileHash -LiteralPath $dcFile -Algorithm SHA256
}
```

| 模式 | 操作和预期 |
| --- | --- |
| `normal` | 无需点击。退出 `0`，收到数据就绪。文件大小和 SHA-256 与服务端输出一致 |
| `disconnect` | 收到下载中断时双击「继续续传」。只创建一次重跑，收到数据就绪，退出 `0`，完整文件和 SHA-256 一致 |
| `etag_change`、`shrink`、`range_416` | 各自点击一次「继续续传」。卡片提示源或分片校验失败并转人工，退出 `1`，原文件仍是 524288 字节。也可在另一个 PowerShell 窗口在点卡前后分别计算原分片哈希，确认一致 |

在中断任务结束后执行下列命令。输入原中断任务 ID。即便原终端已关闭，同一 Windows 用户也可从另一窗口只读查看。

```powershell
$dcTask = Read-Host '输入终端公布的原中断任务 ID'
python -m client.cli data-status $dcTask
"data-status exit=$LASTEXITCODE"
```

验收 `aria2c` 时，使用原生工具中断后留下的分片和 `.aria2` 控制文件。确认终端与飞书卡片均提示保留两份文件及本机人工续传，仅展示「忽略」。可先手动核对源标识与长度，再从本机重启原命令。

## 清洗成功和清洗失败

```powershell
python -m client.cli run --task-type preprocess --data-path cleaned -- python -c "from pathlib import Path; Path('cleaned').mkdir(exist_ok=True); Path('cleaned/result.txt').write_text('ok')"
"preprocess success exit=$LASTEXITCODE"

python -m client.cli run --task-type preprocess --data-path cleaned -- python -c "from pathlib import Path; Path('preflight-missing-input.csv').stat()"
"preprocess disposition exit=$LASTEXITCODE"
```

成功应显示「清洗完成」，第一项退出 `0`。失败应显示输入文件缺失，只有「重跑」和「忽略」。保持缺失输入并点击「重跑」可验证健康窗内连崩，预期退出 `3`。只核对卡片和归档可点击「忽略」，当前约定退出 `0`。验收后关闭专用终端，或在专用终端执行 `Remove-Item Env:DC_API_TOKEN -ErrorAction SilentlyContinue`。
