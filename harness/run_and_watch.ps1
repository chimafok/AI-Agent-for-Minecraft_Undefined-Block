# Run the module agent and watch it live: returns as soon as it finishes,
# exits, or stalls - no fixed sleep.
# Usage:
#   powershell -ExecutionPolicy Bypass -File harness\run_and_watch.ps1 -Goal diamond -Steps 20 -Seconds 300
param(
    [string]$Goal = "diamond",
    [int]$Steps = 20,
    [int]$Seconds = 300,
    [int]$StallSeconds = 40
)

$root = "C:\Users\USER\Documents\deepseek-harness\default-workspace\minecraft-agent\AI-Agent-for-Minecraft_Undefined-Block-main"
$launch = Join-Path $root "harness\launch_modules.ps1"
$logs = Join-Path $root "test\logs"

New-Item -ItemType Directory -Force -Path $logs | Out-Null

# Kill any previous runner so the new log is unambiguous.
Get-Process python -ErrorAction SilentlyContinue | Where-Object {
    (Get-CimInstance Win32_Process -Filter "ProcessId=$($_.Id)").CommandLine -match "mcagent"
} | ForEach-Object { Stop-Process -Id $_.Id -Force -ErrorAction SilentlyContinue }
Start-Sleep -Milliseconds 800

$before = @(Get-ChildItem $logs -Filter "agent_*.log" -ErrorAction SilentlyContinue |
            Select-Object -ExpandProperty FullName)

powershell -ExecutionPolicy Bypass -File $launch -Goal $Goal -Steps $Steps -Seconds $Seconds | Out-Null

# Find the log the launcher just created.
$log = $null
for ($i = 0; $i -lt 20; $i++) {
    Start-Sleep -Milliseconds 500
    $log = Get-ChildItem $logs -Filter "agent_*.log" -ErrorAction SilentlyContinue |
           Where-Object { $before -notcontains $_.FullName } |
           Sort-Object LastWriteTime -Descending | Select-Object -First 1
    if ($log) { break }
}
if (-not $log) { Write-Host "RESULT: launch_failed (no log file)"; exit 2 }

Write-Host "watching: $($log.Name)"

$lastSize = -1
$lastGrow = Get-Date
$lastLines = 0
$started = Get-Date

while ($true) {
    Start-Sleep -Seconds 2
    $proc = Get-Process python -ErrorAction SilentlyContinue | Where-Object {
        (Get-CimInstance Win32_Process -Filter "ProcessId=$($_.Id)").CommandLine -match "mcagent"
    }
    $size = (Get-Item $log.FullName -ErrorAction SilentlyContinue).Length
    if ($size -ne $lastSize) {
        $lastSize = $size
        $lastGrow = Get-Date
    }
    $content = Get-Content $log.FullName -Encoding UTF8 -ErrorAction SilentlyContinue
    $lastLines = @($content).Count
    $tail = @($content | Select-Object -Last 3)

    if (-not $proc) {
        Write-Host ""
        Write-Host "RESULT: exited (process gone) lines=$lastLines"
        $tail | ForEach-Object { Write-Host "  $_" }
        exit 0
    }
    $stopped = @($content | Where-Object { $_ -match '"type":\s*"stop"' })
    if ($stopped.Count -gt 0) {
        Write-Host ""
        Write-Host "RESULT: finished ($($stopped[-1])) lines=$lastLines"
        $tail | ForEach-Object { Write-Host "  $_" }
        exit 0
    }
    $stalled = [int]((Get-Date) - $lastGrow).TotalSeconds
    if ($stalled -ge $StallSeconds) {
        Write-Host ""
        Write-Host "RESULT: STALLED (no log growth for ${stalled}s) lines=$lastLines"
        Write-Host "process: $($proc.Id)"
        $tail | ForEach-Object { Write-Host "  $_" }
        exit 3
    }
    $elapsed = [int]((Get-Date) - $started).TotalSeconds
    if ($elapsed -ge ($Seconds + 60)) {
        Write-Host ""
        Write-Host "RESULT: timeout_watch (${elapsed}s) lines=$lastLines"
        $tail | ForEach-Object { Write-Host "  $_" }
        exit 4
    }
    if ($elapsed % 20 -lt 2) {
        Write-Host "  ... ${elapsed}s lines=$lastLines stalled=$stalled"
    }
}
