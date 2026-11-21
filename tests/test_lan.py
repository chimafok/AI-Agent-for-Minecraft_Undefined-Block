import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mc_harness.config import game_credentials, load_settings
from mc_harness.lan import bridge_config


class LanTests(unittest.TestCase):
    def test_lan_bridge_uses_direct_readiness_and_an_independent_password(self):
        api_dir = Path("upstream")
        profiles_dir = Path("cache")
        config = bridge_config(api_dir, "192.168.1.2", 51234, 18900, "microsoft",
                               "HarnessBot", "local-secret", profiles_dir)
        self.assertEqual(config["http"], {"host": "127.0.0.1", "port": 18900})
        self.assertEqual(config["minecraft"], {"host": "192.168.1.2", "port": 51234, "version": "1.21.11"})
        self.assertEqual(config["readiness"], {"type": "direct"})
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
                decrypt.assert_called_once_with("dpapi:v1:model")
                official = load_settings(path, hybrid=False)
                self.assertEqual(game_credentials(official), ("https://test.example/api/v1", "Player", "mock-secret"))
