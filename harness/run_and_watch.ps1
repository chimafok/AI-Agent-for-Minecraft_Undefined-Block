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

$startedAt = Get-Date

powershell -ExecutionPolicy Bypass -File $launch -Goal $Goal -Steps $Steps -Seconds $Seconds | Out-Null

# Find the log the launcher just created (newer than our start time).
$log = $null
for ($i = 0; $i -lt 30; $i++) {
    Start-Sleep -Milliseconds 500
    $log = Get-ChildItem $logs -Filter "agent_*.log" -ErrorAction SilentlyContinue |
           Where-Object { $_.LastWriteTime -ge $startedAt.AddSeconds(-2) } |
           Sort-Object LastWriteTime -Descending | Select-Object -First 1
    if ($log) { break }
}
if (-not $log) { Write-Host "RESULT: launch_failed (no log file)"; exit 2 }

Write-Host "watching: $($log.Name)"

$lastSize = -1
$lastCpu = -1
$lastProc = $null
$lastGrow = Get-Date
$lastLines = 0
$started = Get-Date

while ($true) {
    Start-Sleep -Seconds 2
    $proc = Get-Process python -ErrorAction SilentlyContinue | Where-Object {
        (Get-CimInstance Win32_Process -Filter "ProcessId=$($_.Id)").CommandLine -match "mcagent"
    }
    $size = (Get-Item $log.FullName -ErrorAction SilentlyContinue).Length
    $cpu = 0.0
    if ($proc) { try { $cpu = [double]$proc.CPU } catch { $cpu = 0.0 } }
    $logMoved = ($size -ne $lastSize)
    $cpuMoved = ($cpu -gt ($lastCpu + 0.05))
    if ($logMoved -or $cpuMoved) {
        $lastGrow = Get-Date
    }
    if ($logMoved) { $lastSize = $size }
    if ($proc) { $lastCpu = $cpu }
    $content = Get-Content $log.FullName -Encoding UTF8 -ErrorAction SilentlyContinue
    $lastLines = @($content).Count
    $tail = @($content | Select-Object -Last 3)

    if (-not $proc) {
        Write-Host ""
        $code = "unknown"
        if ($lastProc) {
            try { $code = $lastProc.ExitCode } catch { $code = "unknown" }
        }
        Write-Host "RESULT: exited (process gone, exit=$code) lines=$lastLines"
        $tail | ForEach-Object { Write-Host "  $_" }
        exit 0
    }
    $lastProc = $proc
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
        Write-Host "RESULT: STALLED (no log/CPU movement for ${stalled}s) lines=$lastLines cpu=$cpu"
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
