# Wait for the agent, but return immediately on disconnect or runner exit.
param([int]$Seconds = 120, [string]$Label = "agent")

$root = "C:\Users\USER\Documents\deepseek-harness\default-workspace\minecraft-agent\AI-Agent-for-Minecraft_Undefined-Block-main"
$auth = @{ Authorization = "Bearer local-lan-token" }
$deadline = (Get-Date).AddSeconds($Seconds)

Write-Host "waiting for $Label (max $Seconds s; returns early on disconnect)" -ForegroundColor Cyan

while ((Get-Date) -lt $deadline) {
    Start-Sleep -Seconds 10

    $runnerCount = (Get-Process python -ErrorAction SilentlyContinue |
        Where-Object { $_.Id -notin @(54480, 55000, $PID) } | Measure-Object).Count
    if ($runnerCount -eq 0) {
        Write-Host "[!] runner exited" -ForegroundColor Red
        Write-Host "=== exit report ===" -ForegroundColor Yellow
        Get-Content "$root\test\exit_report.txt" -ErrorAction SilentlyContinue | Select-Object -First 10
        exit 1
    }

    try {
        $s = Invoke-RestMethod -Uri "http://127.0.0.1:8766/api/v1/status" -Headers $auth -TimeoutSec 6 -ErrorAction Stop
        $pos = ($s.result.pos | ConvertTo-Json -Compress)
        $health = [Math]::Round($s.result.health, 1)
        $inv = Invoke-RestMethod -Uri "http://127.0.0.1:8766/api/v1/inventory" -Headers $auth -TimeoutSec 6 -ErrorAction Stop
        $counts = ($inv.result.counts | ConvertTo-Json -Compress)
        if ($counts.Length -gt 120) { $counts = $counts.Substring(0, 120) + "..." }
        Write-Host ("  pos {0} hp {1} inv {2}" -f $pos, $health, $counts) -ForegroundColor Gray
    } catch {
        Write-Host "[!] bridge disconnected: $($_.Exception.Message)" -ForegroundColor Red
        exit 2
    }
}

try {
    $s = Invoke-RestMethod -Uri "http://127.0.0.1:8766/api/v1/status" -Headers $auth -TimeoutSec 8
    $inv = Invoke-RestMethod -Uri "http://127.0.0.1:8766/api/v1/inventory" -Headers $auth -TimeoutSec 8
    Write-Host "=== wait done ($Label) ===" -ForegroundColor Cyan
    Write-Host ("pos: " + ($s.result.pos | ConvertTo-Json -Compress))
    Write-Host ("hp: " + [Math]::Round($s.result.health, 1))
    Write-Host ("inv: " + ($inv.result.counts | ConvertTo-Json -Compress))
} catch {
    Write-Host "[!] bridge unavailable at end: $($_.Exception.Message)" -ForegroundColor Red
    exit 2
}
