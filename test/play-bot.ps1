param(
    [switch]$OfflineDemo,
    [string]$PythonExe,
    [string]$Model = $env:LLM_MODEL,
    [string]$LlmBaseUrl = $(if ($env:LLM_BASE_URL) { $env:LLM_BASE_URL } else { 'https://api.nju-aia.com/v1' }),
    [string]$ApiBaseUrl = 'https://apiin.nmo.net.cn/api/v1',
    [string]$Goal = '采集附近可达的原木，合成木板，再制作并获得一个工作台；保持存活。',
    [string]$GoalItem = 'crafting_table',
    [ValidateRange(1, 2147483647)][int]$MaxSteps = 60,
    [ValidateRange(1, 28800)][int]$MaxSeconds = 900,
    [string]$LogPath = (Join-Path $PSScriptRoot 'bot-run.jsonl')
)

$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot

if ([string]::IsNullOrWhiteSpace($PythonExe)) {
    $bundledPython = Join-Path $env:APPDATA 'uv\python\cpython-3.12.16-windows-x86_64-none\python.exe'
    if (Test-Path -LiteralPath $bundledPython) {
        $PythonExe = $bundledPython
    } else {
        $pythonCommand = Get-Command python.exe -ErrorAction SilentlyContinue
        if ($null -eq $pythonCommand) {
            throw '找不到 Python 3.10+，请安装 Python 或使用 -PythonExe 指定路径。'
        }
        $PythonExe = $pythonCommand.Source
    }
}
& $PythonExe -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)'
if ($LASTEXITCODE -ne 0) {
    throw '需要可运行的 Python 3.10+。'
}

function Read-LocalSecret([string]$Prompt) {
    $secureValue = Read-Host $Prompt -AsSecureString
    $localCredential = [System.Management.Automation.PSCredential]::new('input', $secureValue)
    return $localCredential.GetNetworkCredential().Password
}

$environmentNames = @('MC_AGENT_USERNAME', 'MC_AGENT_PASSWORD', 'MC_AGENT_API_URL',
    'LLM_BASE_URL', 'LLM_API_KEY', 'LLM_MODEL')
$previousEnvironment = @{}
foreach ($environmentName in $environmentNames) {
    $previousEnvironment[$environmentName] = [Environment]::GetEnvironmentVariable($environmentName, 'Process')
}

$pushedLocation = $false
$runExitCode = 1
try {
    if (-not $OfflineDemo) {
        if ($ApiBaseUrl -notmatch '^https://' -or $LlmBaseUrl -notmatch '^https://') {
            throw '游戏 API 和模型 API 地址必须使用 HTTPS。'
        }
        Write-Host '请先结束 connect-bot.ps1 或其他控制同一角色的程序。'
        Write-Host '本次会登录测试服并调用模型执行游戏动作；凭据不会写入文件。'
        if ([string]::IsNullOrWhiteSpace($env:MC_AGENT_USERNAME)) {
            $env:MC_AGENT_USERNAME = Read-Host '皮肤站用户名'
        }
        if ([string]::IsNullOrWhiteSpace($env:MC_AGENT_PASSWORD)) {
            $env:MC_AGENT_PASSWORD = Read-LocalSecret '皮肤站密码'
        }
        if ([string]::IsNullOrWhiteSpace($env:LLM_API_KEY)) {
            $env:LLM_API_KEY = Read-LocalSecret '模型 API Key（个人密钥）'
        }
        if ([string]::IsNullOrWhiteSpace($Model)) {
            $Model = Read-Host '模型名称（填写你的模型服务实际支持的模型 ID）'
        }
        if ([string]::IsNullOrWhiteSpace($env:MC_AGENT_USERNAME) -or
            [string]::IsNullOrWhiteSpace($env:MC_AGENT_PASSWORD) -or
            [string]::IsNullOrWhiteSpace($env:LLM_API_KEY) -or
            [string]::IsNullOrWhiteSpace($Model)) {
            throw '用户名、密码、模型 API Key 和模型名称均不能为空。'
        }
        $env:MC_AGENT_API_URL = $ApiBaseUrl.TrimEnd('/')
        $env:LLM_BASE_URL = $LlmBaseUrl.TrimEnd('/')
        $env:LLM_MODEL = $Model
        Write-Host "游戏 API：$env:MC_AGENT_API_URL"
        Write-Host "模型服务：$LlmBaseUrl；模型：$Model"
        Write-Host "目标：$Goal"
    } else {
        Write-Host '运行离线模拟，不连接游戏或模型服务。'
    }

    $LogPath = [System.IO.Path]::GetFullPath($LogPath)
    Write-Host "运行日志：$LogPath"
    Write-Host '按 Ctrl+C 停止；真实模式退出时会尝试让 Bot 下线并注销。'
    $runnerArguments = @('-B', '-m', 'mcagent.runner', '--goal', $Goal,
        '--goal-item', $GoalItem, '--max-steps', "$MaxSteps",
        '--max-seconds', "$MaxSeconds", '--log', $LogPath)
    if ($OfflineDemo) {
        $runnerArguments += '--offline-demo'
    }
    Push-Location (Join-Path $projectRoot 'harness')
    $pushedLocation = $true
    & $PythonExe @runnerArguments
    $runExitCode = $LASTEXITCODE
} finally {
    if ($pushedLocation) { Pop-Location }
    foreach ($environmentName in $environmentNames) {
        [Environment]::SetEnvironmentVariable($environmentName, $previousEnvironment[$environmentName], 'Process')
    }
}
exit $runExitCode
