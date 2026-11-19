# Launch the agent, archiving the previous trajectory (keep 5 runs).
param(
    [string]$Goal = "diamond",
    [int]$Steps = 500,
    [int]$Seconds = 7200,
    [string]$Mode = "hybrid"
)

$root = "C:\Users\USER\Documents\deepseek-harness\default-workspace\minecraft-agent\AI-Agent-for-Minecraft_Undefined-Block-main"
$testDir = Join-Path $root "test"
$runsDir = Join-Path $testDir "runs"

New-Item -ItemType Directory -Force -Path $runsDir | Out-Null

# 1) Archive the previous trajectory before it gets overwritten
$traj = Join-Path $testDir "trajectory.jsonl"
if (Test-Path $traj) {
    $stamp = Get-Date -Format "yyyyMMdd-HHmmss"
    Copy-Item $traj (Join-Path $runsDir "$stamp.jsonl") -Force
    # Also copy the previous exit report if present
    $report = Join-Path $testDir "exit_report.txt"
    if (Test-Path $report) {
        Copy-Item $report (Join-Path $runsDir "$stamp-exit.txt") -Force
    }
    # A short digest beats a 200MB copy: last few events + the goal.
    $summaryPath = Join-Path $runsDir "$stamp-summary.txt"
    $tail = Get-Content $traj -Tail 200 -ErrorAction SilentlyContinue
    $actions = @()
    foreach ($line in $tail) {
        if ($line -match '"decision":\s*\{"action":\s*"([a-z_/]+)"') {
            $actions += $matches[1]
        }
    }
    $counts = $actions | Group-Object | Sort-Object Count -Descending |
        Select-Object -First 6 | ForEach-Object { "$($_.Name)x$($_.Count)" }
    $text = @(
        "run: $stamp",
        "recent actions: " + ($counts -join ", "),
        "exit report:"
    )
    if (Test-Path $report) { $text += (Get-Content $report -ErrorAction SilentlyContinue) }
    $text | Set-Content $summaryPath -Encoding UTF8
    Write-Host "archived previous run as $stamp (summary written)" -ForegroundColor Gray
}

# 2) Keep only the five newest run archives
Get-ChildItem $runsDir -Filter "*.jsonl" | Sort-Object LastWriteTime -Descending |
    Select-Object -Skip 5 | ForEach-Object {
        Remove-Item $_.FullName -Force
        Write-Host ("pruned " + $_.Name) -ForegroundColor DarkGray
    }

# 3) Start the runner in its own console window
$harness = Join-Path $root "harness"
$cmd = "`$Host.UI.RawUI.WindowTitle = 'Minecraft Agent (B)'; " +
       "`$env:MC_AGENT_SKIP_LEASE='1'; `$env:PYTHONIOENCODING='utf-8'; `$env:PYTHONUNBUFFERED='1'; " +
       "Set-Location '$harness'; " +
       "Write-Host '=== Agent start ($Goal) ===' -ForegroundColor Cyan; " +
       "python -B -u -m mcagent.runner --goal-item $Goal --goal-count 1 " +
       "--max-steps $Steps --max-seconds $Seconds --planning-mode $Mode --pretty; " +
       "Write-Host '=== Agent end ===' -ForegroundColor Yellow; pause"
Start-Process powershell -ArgumentList "-NoExit", "-Command", $cmd

Write-Host "agent launched for $Goal" -ForegroundColor Green
