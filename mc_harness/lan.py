import asyncio
import json
import os
import re
import secrets
import shutil
import socket
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory


LOCAL_API_DIR = Path(__file__).resolve().parents[1] / ".harness" / "mc-agent-api"


def bridge_config(api_dir, host, port, http_port, auth, username, password, profiles_dir):
    provider = {"type": "offline", "password": password, "allowedUsernames": [username]}
    if auth == "microsoft":
        provider.update(module=str(Path(__file__).with_name("lan_microsoft.cjs").resolve()),
                        apiDir=str(api_dir), profilesFolder=str(profiles_dir))
    return {
        "http": {"host": "127.0.0.1", "port": http_port},
        "minecraft": {"host": host, "port": port, "version": "1.21.11"},
        "auth": provider,
        "readiness": {"type": "direct", "module": str(Path(__file__).with_name("lan_arrows.cjs").resolve()),
                      "apiDir": str(api_dir.resolve())},
    }


def free_loopback_port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


async def bridge_output(stream, marker=None, *, microsoft=False, startup_log=None):
    while line := await stream.readline():
        message = line.decode("utf-8", errors="replace").rstrip()
        if marker is not None and marker in message:
            return True
        if startup_log is not None and message:
            startup_log.append(message)
        if microsoft and message.startswith(("[msa] First time signing in.", "To sign in, use a web browser")):
            print(message, flush=True)
    return False


def startup_error(message, log):
    return RuntimeError("\n".join((message, *log)))


def lan_bot_name(args, settings):
    if args.lan_bot_name:
        return args.lan_bot_name
    if args.lan_auth == "offline" and settings.get("MC_AGENT_USERNAME"):
        return settings["MC_AGENT_USERNAME"]
    return "HarnessBot"


@asynccontextmanager
async def lan_bridge(args, username):
    node = shutil.which("node")
    if not node:
        raise ValueError("局域网模式需要 Node.js 20 或更新版本")
    api_dir = (args.mc_api_dir or LOCAL_API_DIR).resolve()
    entry = api_dir / "src" / "index.js"
    if not entry.is_file() or not (api_dir / "node_modules" / "mineflayer" / "package.json").is_file():
        raise ValueError(f"未找到 mc-agent-api 入口或依赖（{api_dir}），请安装依赖或用 --mc-api-dir 指定目录")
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
            startup_log = deque(maxlen=8)
            try:
                listening = await asyncio.wait_for(
                    bridge_output(process.stdout, marker, startup_log=startup_log), timeout=12)
            except TimeoutError as error:
                raise startup_error("本地 mc-agent-api 启动超时", startup_log) from error
            if not listening:
                raise startup_error("本地 mc-agent-api 启动失败", startup_log)
            output = asyncio.create_task(bridge_output(process.stdout, microsoft=args.lan_auth == "microsoft"))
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
