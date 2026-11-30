@echo off
setlocal EnableExtensions
chcp 936 >nul 2>&1
title FallCare 全链路启动器

rem ================================================================
rem  FallCare 全链路启动器  -  双击运行
rem
rem  默认   ：先停掉旧的三个进程，再各开一个独立窗口拉起来
rem  keep   ：不杀旧进程，只补齐没在跑的
rem  stop   ：只停不启
rem  -y     ：不暂停（给脚本调用）
rem
rem  重要：本文件必须保存为 ANSI / GBK 编码，且代码页必须是 936。
rem  存成 UTF-8 会让 cmd 按字节偏移读错行，出现
rem  "xxx 不是内部或外部命令" 这种把中文尾巴当命令执行的怪象。
rem ================================================================

cd /d "%~dp0"

set "PY=D:\anaconda\envs\fallcare\python.exe"
set "SYS=%SystemRoot%\System32"
set "TMO=%SYS%\timeout.exe"
set "PSH=%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe"
set "NO_KILL="
set "NOPAUSE="

rem 参数位置不敏感
for %%A in (%*) do (
    if /i "%%~A"=="keep" set "NO_KILL=1"
    if /i "%%~A"=="-y"   set "NOPAUSE=1"
)

echo ================================================================
echo   FallCare 全链路启动器
echo   目录：%CD%
echo ================================================================
echo.

if not exist "%PY%" (
    echo [错误] 找不到 Python 解释器：
    echo        %PY%
    echo        请确认 conda 环境 fallcare 还在。
    echo.
    if not defined NOPAUSE pause
    exit /b 1
)

if /i "%~1"=="stop" goto :MODE_STOP

rem ---------------- 1/5 停旧进程 ----------------
if defined NO_KILL (
    echo [1/5] 跳过停止旧进程（keep 模式）
) else (
    echo [1/5] 停止旧进程...
    call :KILL_OLD
    "%TMO%" /t 3 /nobreak >nul 2>&1
)
echo.

rem ---------------- 2/5 后端 8787 ----------------
echo [2/5] 启动后端 8787 - 串口 COM4
start "FallCare 后端 8787" cmd /k "%PY% -u -m server.api --host 0.0.0.0"
"%TMO%" /t 3 /nobreak >nul 2>&1

rem ---------------- 3/5 守护进程 ----------------
echo [3/5] 启动守护进程 triage - 每 3 秒轮询，走大模型复核
start "FallCare 守护进程 triage" cmd /k "%PY% -u -m tools.watch_and_triage --llm --interval 3"
"%TMO%" /t 1 /nobreak >nul 2>&1

rem ---------------- 4/5 webhook sink ----------------
echo [4/5] 启动 webhook sink 8899 - 本地投递凭据
start "FallCare webhook sink 8899" cmd /k "%PY% -u tools/webhook_sink.py --port 8899"

rem ---------------- 5/5 轮询等待就绪 ----------------
echo.
echo [5/5] 等待就绪（后端连串口可能要十几秒）...
"%PSH%" -NoProfile -Command "$ErrorActionPreference='SilentlyContinue'; function W($p,$n){ for($i=0;$i -lt $n;$i++){ $c = New-Object Net.Sockets.TcpClient; try { $c.Connect('127.0.0.1',$p); $c.Close(); return $true } catch { try{$c.Close()}catch{}; Start-Sleep -Milliseconds 400 } }; return $false }; $a = W 8787 45; $b = W 8899 12; Write-Output ('   后端 8787   ' + $(if($a){'已就绪'}else{'未就绪'})); Write-Output ('   回调 8899   ' + $(if($b){'已就绪'}else{'未就绪'})); try { $wc = New-Object System.Net.WebClient; $wc.Proxy = $null; $wc.Encoding = [Text.Encoding]::UTF8; $j = $wc.DownloadString('http://127.0.0.1:8787/api/camera/status') | ConvertFrom-Json; Write-Output ('   后端自检 fps=' + $j.fps + '  seq=' + $j.latest_seq + '  姿态=' + $j.posture.text) } catch { Write-Output '   后端自检 HTTP 未响应，看后端窗口的报错' }"

echo.
echo ================================================================
echo   启动完成
echo ================================================================
echo.
echo   三个服务在各自独立窗口运行，关掉窗口 = 停掉那个服务：
echo     [1] FallCare 后端 8787        收端侧 COM4 数据、推流、提供接口
echo     [2] FallCare 守护进程 triage   事件转大模型复核，再生成告警与投递
echo     [3] FallCare webhook sink      本地收据，落盘 data\webhook_sink.log
echo.
echo   全部重启：再双击本脚本
echo   只补缺  ：启动全链路.bat keep
echo   全部停止：启动全链路.bat stop
echo.
if not defined NOPAUSE pause
exit /b 0

rem ==================== 子过程 ====================
:KILL_OLD
"%PSH%" -NoProfile -Command "Get-CimInstance Win32_Process | Where-Object { $_.Name -eq 'python.exe' -and $_.CommandLine -match 'server.api|watch_and_triage|webhook_sink' } | ForEach-Object { $c = $_.CommandLine; if ($c.Length -gt 58) { $c = '...' + $c.Substring($c.Length - 58) }; Write-Output ('   stop PID ' + $_.ProcessId + '   ' + $c); Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
exit /b 0

:MODE_STOP
echo [停止] 关闭 FallCare 相关进程...
call :KILL_OLD
"%TMO%" /t 2 /nobreak >nul 2>&1
echo.
echo 已停止。三个服务窗口会各自留一个空提示符，直接关掉即可。
echo 按任意键关闭本窗口。
pause >nul
exit /b 0
