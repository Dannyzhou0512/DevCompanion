param(
    [switch]$NoLaunch
)

$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $ProjectRoot

Write-Host "=== DevCompanion Dev Startup ==="
Write-Host "Project root: $ProjectRoot"

$envFile = Join-Path $ProjectRoot ".env"
if (-not (Test-Path -LiteralPath $envFile)) {
    Write-Host "[ERROR] .env not found. Copy .env.example to .env and fill in your credentials." -ForegroundColor Red
    exit 1
}
Write-Host "[OK] .env found (existing file is never overwritten)."

if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
    Write-Host "[ERROR] docker command not found. Install Docker Desktop first." -ForegroundColor Red
    exit 1
}

function Test-ContainerHealthy {
    param([string]$Name)
    try {
        $status = & docker inspect --format "{{.State.Health.Status}}" $Name 2>$null
        if ($LASTEXITCODE -ne 0) { return $false }
        return ($status.Trim() -eq "healthy")
    } catch {
        return $false
    }
}

$pgHealthy = Test-ContainerHealthy -Name "dc-postgres"
$redisHealthy = Test-ContainerHealthy -Name "dc-redis"
if ($pgHealthy) {
    Write-Host "[OK] dc-postgres is healthy."
} else {
    Write-Host "[WARN] dc-postgres is not healthy." -ForegroundColor Yellow
}
if ($redisHealthy) {
    Write-Host "[OK] dc-redis is healthy."
} else {
    Write-Host "[WARN] dc-redis is not healthy." -ForegroundColor Yellow
}

if (-not ($pgHealthy -and $redisHealthy)) {
    Write-Host "Hint: run 'docker compose up -d' in $ProjectRoot"
    $answer = Read-Host "Start containers now with 'docker compose up -d'? [y/N]"
    if ($answer -match '^[yY]') {
        & docker compose up -d
        if ($LASTEXITCODE -ne 0) {
            Write-Host "[ERROR] docker compose up failed." -ForegroundColor Red
            exit 1
        }
        $deadline = (Get-Date).AddSeconds(30)
        do {
            Start-Sleep -Seconds 2
            $pgHealthy = Test-ContainerHealthy -Name "dc-postgres"
            $redisHealthy = Test-ContainerHealthy -Name "dc-redis"
        } while ((-not ($pgHealthy -and $redisHealthy)) -and ((Get-Date) -lt $deadline))
        if ($pgHealthy -and $redisHealthy) {
            Write-Host "[OK] containers are healthy."
        } else {
            Write-Host "[WARN] containers not healthy yet. Check 'docker compose ps'." -ForegroundColor Yellow
        }
    }
}

$uvicornCmd = "python -m uvicorn server.main:app --host 127.0.0.1 --port 8000"
$feishuCmd = "python -m server.feishu_worker"
$outboxCmd = "python -m server.outbox_worker"

Write-Host ""
Write-Host "Start services in separate PowerShell windows:"
Write-Host "  1) FastAPI       : $uvicornCmd"
Write-Host "  2) Feishu worker : $feishuCmd"
Write-Host "  3) Outbox worker : $outboxCmd"
Write-Host ""

if ($NoLaunch) {
    Write-Host "-NoLaunch specified; commands printed only."
    exit 0
}

$answer = Read-Host "Open 3 new PowerShell windows and launch these services now? [y/N]"
if ($answer -notmatch '^[yY]') {
    Write-Host "Cancelled. Run the commands above manually."
    exit 0
}

function Start-DevWindow {
    param([string]$Title, [string]$Command)
    $full = "`$Host.UI.RawUI.WindowTitle = '$Title'; Set-Location -LiteralPath '$ProjectRoot'; $Command"
    Start-Process -FilePath "powershell.exe" -ArgumentList @("-NoExit", "-Command", $full) | Out-Null
}

Start-DevWindow -Title "DevCompanion FastAPI" -Command $uvicornCmd
Start-DevWindow -Title "DevCompanion Feishu Worker" -Command $feishuCmd
Start-DevWindow -Title "DevCompanion Outbox Worker" -Command $outboxCmd
Write-Host "[OK] launched 3 service windows."
