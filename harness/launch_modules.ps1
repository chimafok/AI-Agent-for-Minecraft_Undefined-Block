# Launch the new-module agent in its own console window.
# Usage:
#   powershell -ExecutionPolicy Bypass -File harness\launch_modules.ps1
#   powershell -ExecutionPolicy Bypass -File harness\launch_modules.ps1 -Goal diamond -Steps 500 -Seconds 7200
param(
    [string]$Goal = "diamond",
    [int]$Steps = 500,
    [int]$Seconds = 7200,
    [string]$ApiUrl = "http://127.0.0.1:18900/api/v1",
    [string]$User = "Test_Bot",
    [string]$Pass = "change-me",
    [switch]$NoBridge
)

$root = "C:\Users\USER\Documents\deepseek-harness\default-workspace\minecraft-agent\AI-Agent-for-Minecraft_Undefined-Block-main"
$harness = Join-Path $root "harness"
$bridgeDir = "C:\Users\USER\Documents\deepseek-harness\default-workspace\mc-agent-api"
$testDir = Join-Path $root "test"
$runsDir = Join-Path $testDir "runs"

New-Item -ItemType Directory -Force -Path $runsDir | Out-Null

# Refuse to start when the bot is not in the world: the runner would sit in
# wait_for_session_ready for 90s and the console would look hung.
$onlineCheck = @"
import json, time, urllib.request, sys
BASE = "$ApiUrl"
def req(p, d=None, m="POST", t=None):
    h = {"Content-Type": "application/json"}
    if t: h["Authorization"] = "Bearer " + t
    r = urllib.request.Request(BASE + "/" + p, json.dumps(d or {}).encode() if m == "POST" else None, h, method=m)
    return json.loads(urllib.request.urlopen(r, timeout=15).read())
try:
    tok = req("auth/login", {"username": "$User", "password": "$Pass"}).get("token")
except Exception as exc:
    print("login failed:", exc)
    sys.exit(4)
# login creates the session; the bot needs a moment to spawn into the world
for i in range(12):
    try:
        res = (req("status", m="GET", t=tok).get("result") or {})
        if res.get("pos"):
            print("bot ready at", res.get("pos"))
            sys.exit(0)
    except Exception:
        pass
    time.sleep(2)
print("bot session exists but the bot is not in a world")
sys.exit(3)
"@
$onlineCheckFile = Join-Path $testDir "online_check.py"
Set-Content -Path $onlineCheckFile -Value $onlineCheck -Encoding UTF8
python -B $onlineCheckFile
$online = $LASTEXITCODE
if ($online -ne 0) {
    Write-Host "BOT OFFLINE: connect $User to the world first (exit $online)" -ForegroundColor Red
    exit 3
}
Write-Host "bot online, starting..." -ForegroundColor DarkGray


# Clean stale windows from previous runs.  Console windows report
# MainWindowHandle = 0, so Get-Process/MainWindowTitle cannot see them:
# the close helper enumerates real windows instead.
$closer = Join-Path $root "harness\close_agent_windows.ps1"
if (Test-Path $closer) {
    & powershell -NoProfile -ExecutionPolicy Bypass -File $closer -TitleLike "*MC Agent*" 2>&1 |
        ForEach-Object { Write-Host $_ -ForegroundColor DarkGray }
}
Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -match 'stop_watch' } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }


# 1) Archive the previous trajectory (keep the last 5 runs)
$traj = Join-Path $testDir "trajectory.jsonl"
if (Test-Path $traj) {
    $stamp = Get-Date -Format "yyyyMMdd-HHmmss"
    Copy-Item $traj (Join-Path $runsDir "$stamp.jsonl") -Force
    $report = Join-Path $testDir "exit_report.txt"
    if (Test-Path $report) { Copy-Item $report (Join-Path $runsDir "$stamp-exit.txt") -Force }
    $old = Get-ChildItem $runsDir -Filter "*.jsonl" | Sort-Object LastWriteTime -Descending | Select-Object -Skip 5
    $old | Remove-Item -Force -ErrorAction SilentlyContinue
}

# 2) Start the API bridge when it is not listening yet
if (-not $NoBridge) {
    $listening = netstat -ano | Select-String ":18900 .*LISTENING"
    if (-not $listening) {
        Write-Host "starting mc-agent-api bridge on 18900 ..."
        $bridgeLog = Join-Path $testDir "bridge.log"
        Start-Process -FilePath "cmd.exe" `
            -ArgumentList "/c node src\index.js config.json > `"$bridgeLog`" 2>&1" `
            -WorkingDirectory $bridgeDir -WindowStyle Hidden
        Start-Sleep -Seconds 4
    } else {
        Write-Host "bridge already listening on 18900"
    }
}

# 3) Read the DeepSeek key for local testing (competition uses the qwen key)
$keyFile = Join-Path $env:USERPROFILE ".dsh\secrets\deepseek.key"
$llmKey = ""
if (Test-Path $keyFile) {
    $llmKey = (Get-Content $keyFile | Select-Object -First 1).Trim()
}

# 4) Open a dedicated console window for the agent
$stamp = Get-Date -Format "yyyyMMdd-HHmmss"
$runLog = Join-Path $testDir "logs\agent_$stamp.log"
New-Item -ItemType Directory -Force -Path (Split-Path $runLog) | Out-Null

# Local test runs: the operator's chat "stop" must work (top priority).
# The competition build must NOT define this variable.
$env:MC_AGENT_TEST_STOP = "1"
$env:MC_AGENT_TEST_STOP_FOR_WATCHER = "1"

$inner = @"
`$Host.UI.RawUI.WindowTitle = "MC Agent  |  goal=$Goal  |  steps=$Steps"
`$env:MC_AGENT_API_URL = "$ApiUrl"
`$env:MC_AGENT_USERNAME = "$User"
`$env:MC_AGENT_PASSWORD = "$Pass"
`$env:LLM_BASE_URL = "https://api.deepseek.com/v1"
`$env:LLM_API_KEY = "$llmKey"
`$env:LLM_MODEL = "deepseek-flash"
`$env:PYTHONIOENCODING = "utf-8"
`$env:PYTHONUNBUFFERED = "1"
Set-Location "$harness"
Write-Host ""
Write-Host "==============================================" -ForegroundColor Cyan
Write-Host "  MC agent (new modules)  goal=$Goal" -ForegroundColor Cyan
Write-Host "  api=$ApiUrl" -ForegroundColor Cyan
Write-Host "  model=deepseek-flash   steps=$Steps   budget=${Seconds}s" -ForegroundColor Cyan
Write-Host "  log=$runLog" -ForegroundColor DarkGray
Write-Host "==============================================" -ForegroundColor Cyan
Write-Host ""
`$env:MC_AGENT_TEST_STOP = "1"
python -B -u -m mcagent.runner --planning-mode modules --goal-item $Goal --max-steps $Steps --max-seconds $Seconds --pretty --log "$runLog"
Write-Host ""
Write-Host "=== agent exited (window stays open) ===" -ForegroundColor Yellow
Write-Host "log: $runLog" -ForegroundColor DarkGray
"@

$innerFile = Join-Path $testDir "run_modules_inner.ps1"
Set-Content -Path $innerFile -Value $inner -Encoding UTF8

# `Start-Process -WindowStyle Normal` produced a window with hwnd=0 in this
# session; `cmd /c start` opens a real, enumerable console window.
$title = "MC Agent  |  goal=$Goal"
cmd.exe /c start "$title" /normal powershell.exe -NoExit -ExecutionPolicy Bypass -File "$innerFile"

# Snap the console to the TOP-RIGHT QUARTER.  The helper uses EnumWindows
# (console windows report MainWindowHandle=0) and exits immediately.
$snap = Join-Path $root "harness\snap_right.ps1"
if (Test-Path $snap) {
    $snapOut = & powershell -NoProfile -ExecutionPolicy Bypass -File $snap -TitleLike "*MC Agent*" -WaitSeconds 20 2>&1
    if ($snapOut) { Write-Host ($snapOut | Select-Object -Last 1) -ForegroundColor DarkGray }
}

# Test-only: watch the public chat for a stop word and force /stop.
if ($env:MC_AGENT_TEST_STOP -eq "1") {
    $watcher = Join-Path $root "harness\stop_watch.py"
    if (Test-Path $watcher) {
        # PowerShell 5.1 has no -Environment: set them for the child instead.
        $env:MC_AGENT_API_URL = $ApiUrl
        $env:MC_AGENT_USERNAME = $User
        $env:MC_AGENT_PASSWORD = $Pass
        Start-Process -FilePath "python" `
            -ArgumentList "-B", "`"$watcher`"" `
            -WindowStyle Hidden
        Write-Host "chat stop watcher started (test mode)" -ForegroundColor DarkYellow
    }
}

Write-Host "agent console opened (goal=$Goal, steps=$Steps)" -ForegroundColor Green
