$root = "C:\Users\USER\Documents\deepseek-harness\default-workspace\minecraft-agent\AI-Agent-for-Minecraft_Undefined-Block-main"
$traj = "$root\test\trajectory.jsonl"
$log = "$root\test\monitor.log"
$lastCount = -1
while ($true) {
    $procs = Get-Process python -ErrorAction SilentlyContinue | Where-Object { $_.Id -notin @(54480, 55000, $PID) }
    $count = ($procs | Measure-Object).Count
    if ($count -ne $lastCount) {
        if ($count -eq 0 -and $lastCount -gt 0) {
            $lines = Get-Content $traj -Tail 60 -ErrorAction SilentlyContinue
            $stops = $lines | Select-String -Pattern '"type":\s*"stop"' | Select-Object -Last 2
            $errors = $lines | Select-String -Pattern '"code":\s*"[a-z_]+"' | Select-Object -Last 4
            $last = $lines | Select-Object -Last 1
            "=== runner 退出 $(Get-Date -Format 'HH:mm:ss') ===" | Add-Content $log
            foreach ($s in $stops) { "STOP: " + $s.Line.Substring(0, [Math]::Min(300, $s.Line.Length)) | Add-Content $log }
            foreach ($e in $errors) { "ERR: " + $e.Line.Substring(0, [Math]::Min(300, $e.Line.Length)) | Add-Content $log }
            if (-not $stops -and -not $errors) { "无 stop/error（可能崩溃或强杀）" | Add-Content $log }
            "最后一条: " + $last.Substring(0, [Math]::Min(200, $last.Length)) | Add-Content $log
        }
        "进程数: $count" | Add-Content $log
        $lastCount = $count
    }
    Start-Sleep -Seconds 5
}
