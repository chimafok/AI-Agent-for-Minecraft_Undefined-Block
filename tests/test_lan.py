import asyncio
import io
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from mc_harness.config import game_credentials, load_settings
from mc_harness.lan import bridge_config, bridge_output, lan_bot_name


class LanOutputTests(unittest.IsolatedAsyncioTestCase):
    async def test_bridge_drains_server_output_and_recognizes_readiness(self):
        marker = "Multi-instance API listening on 127.0.0.1:18900"
        startup = "12:00:00 Server started, waiting for logins..."
        stream = asyncio.StreamReader()
        lines = (startup, f"12:00:00 {marker}",
                 "12:00:01 [HarnessBot] API get_block FAIL not_loaded",
                 "12:00:01 [HarnessBot] API status OK 1ms",
                 "12:00:01 [HarnessBot] CHAT hello")
        stream.feed_data(("\n".join(lines) + "\n").encode("utf-8"))
        stream.feed_eof()

        captured = io.StringIO()
        startup_log = []
        with redirect_stdout(captured):
            self.assertTrue(await bridge_output(stream, marker, startup_log=startup_log))
            self.assertFalse(await bridge_output(stream))
        self.assertEqual(captured.getvalue(), "")
        self.assertEqual(startup_log, [startup])

    async def test_bridge_displays_microsoft_device_login_when_required(self):
        stream = asyncio.StreamReader()
        prompt = "[msa] First time signing in. Please authenticate now:"
        code = "To sign in, use a web browser to open the page https://microsoft.com/link and use the code TEST"
        stream.feed_data(f"{prompt}\n{code}\n12:00:01 [HarnessBot] API status OK 1ms\n".encode("utf-8"))
        stream.feed_eof()

        captured = io.StringIO()
        with redirect_stdout(captured):
            await bridge_output(stream, microsoft=True)
        self.assertEqual(captured.getvalue().splitlines(), [prompt, code])


class LanTests(unittest.TestCase):
    def test_lan_bridge_uses_direct_readiness_and_an_independent_password(self):
        api_dir = Path("upstream")
        profiles_dir = Path("cache")
        config = bridge_config(api_dir, "192.168.1.2", 51234, 18900, "microsoft",
                               "HarnessBot", "local-secret", profiles_dir)
        self.assertEqual(config["http"], {"host": "127.0.0.1", "port": 18900})
        self.assertEqual(config["minecraft"], {"host": "192.168.1.2", "port": 51234, "version": "1.21.11"})
        self.assertEqual(config["readiness"]["type"], "direct")
        self.assertEqual(Path(config["readiness"]["apiDir"]), api_dir.resolve())
        self.assertTrue(Path(config["readiness"]["module"]).is_file())
        self.assertEqual(config["auth"]["password"], "local-secret")
        self.assertEqual(config["auth"]["profilesFolder"], str(profiles_dir))
        self.assertTrue(Path(config["auth"]["module"]).is_file())

    def test_lan_reuses_model_settings_without_loading_official_game_password(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".env"
            path.write_text("MC_AGENT_API_URL=https://test.example/api/v1\nMC_AGENT_USERNAME=Player\n"
                            "MC_AGENT_PASSWORD=dpapi:v1:official\nLLM_API_KEY=dpapi:v1:model\n", encoding="utf-8")
            with patch.dict("os.environ", clear=True), patch("mc_harness.config.decrypt_dpapi") as decrypt:
                decrypt.return_value = "mock-secret"
                local = load_settings(path, hybrid=True, lan=True)
                self.assertEqual(local["LLM_API_KEY"], "mock-secret")
                self.assertNotIn("MC_AGENT_PASSWORD", local)
                self.assertNotIn("MC_AGENT_API_URL", local)
                offline = SimpleNamespace(lan_auth="offline", lan_bot_name=None)
                microsoft = SimpleNamespace(lan_auth="microsoft", lan_bot_name=None)
                self.assertEqual(lan_bot_name(offline, local), "Player")
                self.assertEqual(lan_bot_name(microsoft, local), "HarnessBot")
                self.assertEqual(lan_bot_name(offline, {}), "HarnessBot")
                offline.lan_bot_name = "CustomBot"
                self.assertEqual(lan_bot_name(offline, local), "CustomBot")
                decrypt.assert_called_once_with("dpapi:v1:model")
                official = load_settings(path, hybrid=False)
                self.assertEqual(game_credentials(official), ("https://test.example/api/v1", "Player", "mock-secret"))
