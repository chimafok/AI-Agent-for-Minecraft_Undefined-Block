param(
    [string]$ApiBaseUrl = 'https://apiin.nmo.net.cn/api/v1',
    [int]$ReadyTimeoutSeconds = 60
)

$ErrorActionPreference = 'Stop'
$ApiBaseUrl = $ApiBaseUrl.TrimEnd('/')
if ($ApiBaseUrl -notmatch '^https://') {
    throw '登录地址必须使用 HTTPS。'
}
if ($ReadyTimeoutSeconds -lt 1) {
    throw '等待就绪的时间必须大于零。'
}

$botHeaders = $null
$loginBody = $null
$credential = $null
$password = $null

try {
    Write-Host '请先在 https://skin.nmo.net.cn/ 注册，并创建或选定游戏角色。'
    Write-Host '账号密码只在本机输入，不会保存到文件。'
    $username = Read-Host '皮肤站用户名'
    if ([string]::IsNullOrWhiteSpace($username)) {
        throw '用户名不能为空。'
    }
    $password = Read-Host '皮肤站密码' -AsSecureString
    $credential = [System.Management.Automation.PSCredential]::new($username, $password)
    try {
        $loginBody = @{
            username = $credential.UserName
            password = $credential.GetNetworkCredential().Password
        } | ConvertTo-Json -Compress
        $login = Invoke-RestMethod -Uri "$ApiBaseUrl/auth/login" -Method Post `
            -ContentType 'application/json; charset=utf-8' `
            -Body ([System.Text.Encoding]::UTF8.GetBytes($loginBody)) -TimeoutSec 30
    } finally {
        $loginBody = $null
        $credential = $null
        $password = $null
    }
    if ($login.ok -ne $true -or [string]::IsNullOrWhiteSpace($login.token)) {
        throw "登录失败：$($login.error.code) $($login.error.message)"
    }

    $botHeaders = @{ Authorization = "Bearer $($login.token)" }
    $botName = $login.bot_username
    $login = $null
    Write-Host "登录成功，等待角色 $botName 进入测试服……"
    $timer = [System.Diagnostics.Stopwatch]::StartNew()
    $joined = $false
    while ($timer.Elapsed.TotalSeconds -lt $ReadyTimeoutSeconds) {
        $remaining = $ReadyTimeoutSeconds - $timer.Elapsed.TotalSeconds
        $requestTimeout = [int][Math]::Max(1, [Math]::Min(10, [Math]::Ceiling($remaining)))
        $reply = Invoke-RestMethod -Uri "$ApiBaseUrl/status" -Method Get `
            -Headers $botHeaders -TimeoutSec $requestTimeout
        if ($reply.ok -eq $true) {
            if ($reply.result.ready -eq $true -and $reply.result.alive -eq $true) {
                $joined = $true
                break
            }
        } elseif ($reply.error.code -notin @('not_connected', 'wrong_server', 'not_ready')) {
            throw "状态查询失败：$($reply.error.code) $($reply.error.message)"
        }
        Start-Sleep -Seconds 1
    }
    if (-not $joined) {
        throw "等待 $ReadyTimeoutSeconds 秒后仍未就绪，请检查角色和测试服状态。"
    }

    Write-Host 'Bot 已进服并就绪！' -ForegroundColor Green
    $reply.result | Select-Object username, ready, alive, pos, health, food | Format-List
    Write-Host '此脚本只验证进服，不会采集、合成或调用模型。'
    Write-Host '停留在此处可保持登录；按回车后会让 Bot 下线并注销。'
    $null = Read-Host '按回车结束'
} finally {
    if ($null -ne $botHeaders) {
        try {
            $null = Invoke-RestMethod -Uri "$ApiBaseUrl/disconnect" -Method Post `
                -Headers $botHeaders -ContentType 'application/json' -Body '{}' -TimeoutSec 10
        } catch {
            Write-Warning '未能确认 Bot 下线，请检查 API 状态。'
        }
        try {
            $null = Invoke-RestMethod -Uri "$ApiBaseUrl/auth/logout" -Method Post `
                -Headers $botHeaders -ContentType 'application/json' -Body '{}' -TimeoutSec 10
        } catch {
            Write-Warning '未能确认注销，请勿将旧 Token 当作有效会话。'
        }
    }
    $botHeaders = $null
    $loginBody = $null
    $credential = $null
    $password = $null
    $login = $null
}
