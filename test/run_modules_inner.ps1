$Host.UI.RawUI.WindowTitle = "MC Agent  |  goal=diamond  |  steps=200"
$env:MC_AGENT_API_URL = "http://127.0.0.1:18900/api/v1"
$env:MC_AGENT_USERNAME = "Test_Bot"
$env:MC_AGENT_PASSWORD = "change-me"
$env:LLM_BASE_URL = "https://api.deepseek.com/v1"
$env:LLM_API_KEY = "sk-b700668a06e440c6b0945b38bf422892"
$env:LLM_MODEL = "deepseek-flash"
$env:PYTHONIOENCODING = "utf-8"
$env:PYTHONUNBUFFERED = "1"
Set-Location "C:\Users\USER\Documents\deepseek-harness\default-workspace\minecraft-agent\AI-Agent-for-Minecraft_Undefined-Block-main\harness"
Write-Host ""
Write-Host "==============================================" -ForegroundColor Cyan
Write-Host "  MC agent (new modules)  goal=diamond" -ForegroundColor Cyan
Write-Host "  api=http://127.0.0.1:18900/api/v1" -ForegroundColor Cyan
Write-Host "  model=deepseek-flash   steps=200   budget=1800s" -ForegroundColor Cyan
Write-Host "  log=C:\Users\USER\Documents\deepseek-harness\default-workspace\minecraft-agent\AI-Agent-for-Minecraft_Undefined-Block-main\test\logs\agent_20261121-163825.log" -ForegroundColor DarkGray
Write-Host "==============================================" -ForegroundColor Cyan
Write-Host ""
$env:MC_AGENT_TEST_STOP = "1"
python -B -u -m mcagent.runner --planning-mode modules --goal-item diamond --max-steps 200 --max-seconds 1800 --pretty --log "C:\Users\USER\Documents\deepseek-harness\default-workspace\minecraft-agent\AI-Agent-for-Minecraft_Undefined-Block-main\test\logs\agent_20261121-163825.log"
Write-Host ""
Write-Host "=== agent exited (window stays open) ===" -ForegroundColor Yellow
Write-Host "log: C:\Users\USER\Documents\deepseek-harness\default-workspace\minecraft-agent\AI-Agent-for-Minecraft_Undefined-Block-main\test\logs\agent_20261121-163825.log" -ForegroundColor DarkGray
