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

# Clean stale windows from previous runs: every launch used to leave one
# agent console and one stop-watcher powershell behind.
Get-Process powershell -ErrorAction SilentlyContinue |
    Where-Object { $_.MainWindowTitle -like "MC Agent*" } |
    ForEach-Object { Stop-Process -Id $_.Id -Force -ErrorAction SilentlyContinue }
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

$agentProc = Start-Process -FilePath "powershell.exe" `
    -ArgumentList "-NoExit", "-ExecutionPolicy", "Bypass", "-File", "`"$innerFile`"" `
    -WindowStyle Normal -PassThru

# Snap the console to the TOP-RIGHT QUARTER, inline: launching a helper
# powershell left one more hidden process behind on every run.
Add-Type -AssemblyName System.Windows.Forms -ErrorAction SilentlyContinue
try {
    Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
public static class WinSnapInline {
    [DllImport("user32.dll")] public static extern bool SetWindowPos(IntPtr hWnd, IntPtr after, int x, int y, int cx, int cy, uint flags);
    [DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr hWnd, int cmd);
}
"@ -ErrorAction Stop
} catch { }
if ($agentProc) {
    $deadline = (Get-Date).AddSeconds(15)
    $hWnd = [IntPtr]::Zero
    while ((Get-Date) -lt $deadline -and $hWnd -eq [IntPtr]::Zero) {
        $p = Get-Process -Id $agentProc.Id -ErrorAction SilentlyContinue
        if ($p -and $p.MainWindowHandle -ne [IntPtr]::Zero) { $hWnd = $p.MainWindowHandle }
        else { Start-Sleep -Milliseconds 300 }
    }
    if ($hWnd -ne [IntPtr]::Zero) {
        $wa = [System.Windows.Forms.Screen]::PrimaryScreen.WorkingArea
        $w = [int]($wa.Width / 4)
        $h = [int]($wa.Height / 2)
        $x = $wa.X + $wa.Width - $w
        [WinSnapInline]::ShowWindow($hWnd, 9) | Out-Null
        Start-Sleep -Milliseconds 120
        $null = [WinSnapInline]::SetWindowPos($hWnd, [IntPtr]::Zero, $x, $wa.Y, $w, $h, 0x0040 -bor 0x0010)
        Write-Host "console snapped to the top-right quarter" -ForegroundColor DarkGray
    }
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
