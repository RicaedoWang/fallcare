# FallCare demo launcher (T-819)
# ---------------------------------------------------------------
# Starts the three processes a demo needs, in the right order:
#   1. OpenClaw Gateway  :18789  <- WeChat ClawBot channel lives here
#   2. webhook sink      :8899   <- local HTTP receiver (proof that POST really happens)
#   3. FallCare API      :8787   <- the dashboard
#
# Why this file is pure ASCII: Windows PowerShell 5.1 reads .ps1 as GBK,
# so UTF-8 Chinese comments turn into mojibake. Keep it English.
#
# Usage (from anywhere):
#   powershell -ExecutionPolicy Bypass -File tools\start_demo.ps1
#   powershell -ExecutionPolicy Bypass -File tools\start_demo.ps1 -WithBoard
#
# -WithBoard also pushes edge-k230d/cam_stream.py to the board over COM3,
# so the camera card shows live video. Skip it if you only demo alerts.

param(
    [switch]$WithBoard,
    [switch]$NoGateway,
    [string]$Port = "COM3",
    [int]$ApiPort = 8787
)

$ErrorActionPreference = "Continue"

# repo root = parent of this script's folder
$root = Split-Path -Parent $PSScriptRoot
if (-not (Test-Path (Join-Path $root "server\api.py"))) {
    Write-Host "[FATAL] cannot find server\api.py under $root" -ForegroundColor Red
    exit 1
}

$py = "D:\anaconda\envs\fallcare\python.exe"
if (-not (Test-Path $py)) {
    Write-Host "[FATAL] python not found: $py" -ForegroundColor Red
    exit 1
}

function Test-Port($p) {
    $c = Get-NetTCPConnection -LocalPort $p -State Listen -ErrorAction SilentlyContinue
    return [bool]$c
}

function Wait-Port($p, $seconds) {
    for ($i = 0; $i -lt ($seconds * 2); $i++) {
        if (Test-Port $p) { return $true }
        Start-Sleep -Milliseconds 500
    }
    return $false
}

Set-Location $root

# ---------- 1. OpenClaw Gateway ----------
if ($NoGateway) {
    Write-Host "[1/3] Gateway skipped (-NoGateway)" -ForegroundColor DarkGray
} elseif (Test-Port 18789) {
    Write-Host "[1/3] Gateway already listening on 18789" -ForegroundColor Green
} else {
    Write-Host "[1/3] starting OpenClaw Gateway on 18789 ..." -ForegroundColor Cyan
    Start-Process -FilePath "powershell" `
        -ArgumentList "-NoExit", "-Command", "openclaw gateway --port 18789" `
        -WorkingDirectory $root
    if (Wait-Port 18789 40) {
        Write-Host "      gateway ready" -ForegroundColor Green
    } else {
        Write-Host "      gateway did NOT come up - WeChat push will fail (gateway closed 1006)" -ForegroundColor Yellow
    }
}

# ---------- 2. webhook sink ----------
if (Test-Port 8899) {
    Write-Host "[2/3] webhook sink already listening on 8899" -ForegroundColor Green
} else {
    Write-Host "[2/3] starting webhook sink on 8899 ..." -ForegroundColor Cyan
    Start-Process -FilePath $py `
        -ArgumentList "tools\webhook_sink.py", "--port", "8899" `
        -WorkingDirectory $root
    if (Wait-Port 8899 15) {
        Write-Host "      sink ready" -ForegroundColor Green
    } else {
        Write-Host "      sink did NOT come up" -ForegroundColor Yellow
    }
}

# ---------- 3. board camera (optional) ----------
if ($WithBoard) {
    Write-Host "[3/4] pushing cam_stream.py to board on $Port ..." -ForegroundColor Cyan
    Start-Process -FilePath $py `
        -ArgumentList "-m", "mpremote", "connect", $Port, "run", "edge-k230d\cam_stream.py" `
        -WorkingDirectory $root
    Write-Host "      if the board is stuck, press RESET once" -ForegroundColor DarkGray
} else {
    Write-Host "[3/4] board camera skipped (add -WithBoard to enable)" -ForegroundColor DarkGray
}

# ---------- 4. FallCare API ----------
if (Test-Port $ApiPort) {
    Write-Host "[4/4] API already listening on $ApiPort" -ForegroundColor Green
} else {
    Write-Host "[4/4] starting FallCare API on $ApiPort ..." -ForegroundColor Cyan
    Start-Process -FilePath $py `
        -ArgumentList "-m", "server.api", "--port", "$ApiPort" `
        -WorkingDirectory $root
    if (Wait-Port $ApiPort 25) {
        Write-Host "      api ready" -ForegroundColor Green
    } else {
        Write-Host "      api did NOT come up - check logs\" -ForegroundColor Yellow
    }
}

Write-Host ""
Write-Host "===================================================" -ForegroundColor Cyan
Write-Host " dashboard : http://127.0.0.1:$ApiPort" -ForegroundColor White
Write-Host " wechat    : openclaw channels status  (expect running)" -ForegroundColor White
Write-Host " wechat test: $py tools\weixin_smoke.py" -ForegroundColor White
Write-Host "===================================================" -ForegroundColor Cyan
Write-Host "Note: ClawBot only pushes to the account owner." -ForegroundColor Yellow
Write-Host "      It cannot reach other people or groups." -ForegroundColor Yellow
