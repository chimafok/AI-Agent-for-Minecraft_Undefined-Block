import asyncio
import json
import os
import re
import secrets
import shutil
import socket
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory


def bridge_config(api_dir, host, port, http_port, auth, username, password, profiles_dir):
    provider = {"type": "offline", "password": password, "allowedUsernames": [username]}
    if auth == "microsoft":
        provider.update(module=str(Path(__file__).with_name("lan_microsoft.cjs").resolve()),
                        apiDir=str(api_dir), profilesFolder=str(profiles_dir))
    return {
        "http": {"host": "127.0.0.1", "port": http_port},
        "minecraft": {"host": host, "port": port, "version": "1.21.11"},
        "auth": provider,
        "readiness": {"type": "direct"},
    }


def free_loopback_port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


async def bridge_output(stream, marker=None):
    while line := await stream.readline():
        message = line.decode("utf-8", errors="replace").rstrip()
        print(message, flush=True)
        if marker is not None and marker in message:
            return True
    return False


@asynccontextmanager
async def lan_bridge(args):
    node = shutil.which("node")
    if not node:
        raise ValueError("局域网模式需要 Node.js 20 或更新版本")
    if args.mc_api_dir is None:
        raise ValueError("局域网模式需要通过 --mc-api-dir 指定 mc-agent-api 目录")
    api_dir = args.mc_api_dir.resolve()
    entry = api_dir / "src" / "index.js"
    if not entry.is_file() or not (api_dir / "node_modules" / "mineflayer" / "package.json").is_file():
        raise ValueError("未找到 mc-agent-api 入口或依赖，请检查目录并安装依赖")
    username = args.lan_bot_name
    if not re.fullmatch(r"[A-Za-z0-9_]{3,16}", username):
        raise ValueError("局域网 Bot 名称须为 3 至 16 个字母、数字或下划线")
    state_dir = args.state_dir.resolve()
    state_dir.mkdir(parents=True, exist_ok=True)
    profiles_dir = state_dir / "lan-microsoft"
    if args.lan_auth == "microsoft":
        profiles_dir.mkdir(parents=True, exist_ok=True)
    http_port = free_loopback_port()
    password = secrets.token_urlsafe(24)
    config = bridge_config(api_dir, args.lan_host, args.lan_port, http_port, args.lan_auth,
                           username, password, profiles_dir)
    excluded = {"MC_AGENT_PORT", "MC_AGENT_CONFIG", "MC_AGENT_USERNAME", "MC_AGENT_PASSWORD", "LLM_API_KEY"}
    env = {key: value for key, value in os.environ.items() if key.upper() not in excluded}

    with TemporaryDirectory(prefix="lan-api-", dir=state_dir) as directory:
        file = Path(directory) / "config.json"
        file.write_text(json.dumps(config), encoding="utf-8")
        process = await asyncio.create_subprocess_exec(
            node, str(entry), str(file), cwd=state_dir, env=env,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )
        output = None
        try:
            marker = f"Multi-instance API listening on 127.0.0.1:{http_port}"
            try:
                listening = await asyncio.wait_for(bridge_output(process.stdout, marker), timeout=12)
            except TimeoutError as error:
                raise RuntimeError("本地 mc-agent-api 启动超时，请查看上方日志") from error
            if not listening:
                raise RuntimeError("本地 mc-agent-api 启动失败，请查看上方日志")
            output = asyncio.create_task(bridge_output(process.stdout))
            yield f"http://127.0.0.1:{http_port}/api/v1", username, password
        finally:
            if process.returncode is None:
                try:
                    process.terminate()
                except ProcessLookupError:
                    pass
            await process.wait()
            if output is not None:
                output.cancel()
                await asyncio.gather(output, return_exceptions=True)
