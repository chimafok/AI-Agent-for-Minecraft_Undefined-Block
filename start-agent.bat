@echo off
setlocal
chcp 65001 >nul
set "PYTHONUTF8=1"
set "PYTHONUNBUFFERED=1"

rem Use the same Python installation as test/play-bot.ps1.
set "agentPython=%APPDATA%\uv\python\cpython-3.12.16-windows-x86_64-none\python.exe"
if not exist "%agentPython%" set "agentPython=python"

pushd "%~dp0harness"
if errorlevel 1 (
    echo Cannot find the harness directory next to this launcher.
    pause
    exit /b 1
)

"%agentPython%" -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)"
if errorlevel 1 (
    echo Python 3.10 or newer is required.
    popd
    pause
    exit /b 1
)

echo Starting Minecraft Agent. Press Ctrl+C to stop.
echo Settings are loaded from harness\.env by the runner.
echo.
rem Forward all runner options; later options override these defaults.
"%agentPython%" -B -m mcagent.runner --live --ready-timeout 120 %*
set "agentExitCode=%errorlevel%"

popd
echo.
echo Agent exited with code %agentExitCode%.
pause
exit /b %agentExitCode%
