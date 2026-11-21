@echo off
chcp 65001 >nul
title MC Agent  ^|  goal=diamond  ^|  steps=200
cd /d "C:\Users\USER\Documents\deepseek-harness\default-workspace\minecraft-agent\AI-Agent-for-Minecraft_Undefined-Block-main\harness"

set "MC_AGENT_API_URL=http://127.0.0.1:18900/api/v1"
set "MC_AGENT_USERNAME=Test_Bot"
set "MC_AGENT_PASSWORD=change-me"
set "MC_AGENT_TEST_STOP=1"
set "MC_AGENT_FRESH_START=1"
set "MC_AGENT_PREFETCH=1"
set "LLM_BASE_URL=https://api.deepseek.com/v1"
set "LLM_API_KEY=sk-b700668a06e440c6b0945b38bf422892"
set "LLM_MODEL=deepseek-flash"
set "PYTHONIOENCODING=utf-8"
set "PYTHONUNBUFFERED=1"

echo ==============================================
echo   MC agent (modules)  goal=diamond
echo   api=%MC_AGENT_API_URL%
echo   log=test\logs\agent_manual.log
echo ==============================================
echo.

python -B -u -m mcagent.runner --planning-mode modules --goal-item diamond --max-steps 200 --max-seconds 1800 --pretty --log "C:\Users\USER\Documents\deepseek-harness\default-workspace\minecraft-agent\AI-Agent-for-Minecraft_Undefined-Block-main\test\logs\agent_manual.log"

echo.
echo === agent exited ===
echo log: C:\Users\USER\Documents\deepseek-harness\default-workspace\minecraft-agent\AI-Agent-for-Minecraft_Undefined-Block-main\test\logs\agent_manual.log
pause
