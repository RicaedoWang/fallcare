@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo ================================================================
echo   FallCare API  -  listening on 0.0.0.0:8787  (no-serial)
echo.
echo   Keep this window open. Closing it stops the server.
echo   Phone / devtools must use http://192.168.86.2:8787
echo ================================================================
echo.
"D:\anaconda\envs\fallcare\python.exe" -m server.api --no-serial --host 0.0.0.0
echo.
echo [server stopped] press any key to close
pause >nul
