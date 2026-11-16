import io
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from mcagent.config import load_env_file
from mcagent.runner import main


class EnvConfigTest(unittest.TestCase):
    def test_literal_values_quotes_bom_and_comments(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".env"
            path.write_text(
                '# comment\n\nMC_AGENT_USERNAME=测试用户\n'
                'MC_AGENT_PASSWORD=" fake#=$value\\literal "\n'
                "LLM_API_KEY='fake-key#=literal'\n",
                encoding="utf-8-sig")
            with patch.dict(os.environ, {}, clear=True):
                load_env_file(path)
                self.assertEqual(os.environ["MC_AGENT_USERNAME"], "测试用户")
                self.assertEqual(os.environ["MC_AGENT_PASSWORD"], " fake#=$value\\literal ")
                self.assertEqual(os.environ["LLM_API_KEY"], "fake-key#=literal")

    def test_process_environment_takes_precedence(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".env"
            path.write_text("LLM_API_KEY=from-file\nLLM_MODEL=file-model\n", encoding="utf-8")
            with patch.dict(os.environ, {"LLM_API_KEY": "from-process"}, clear=True):
                load_env_file(path)
                self.assertEqual(os.environ["LLM_API_KEY"], "from-process")
                self.assertEqual(os.environ["LLM_MODEL"], "file-model")

    def test_malformed_file_does_not_expose_values_or_partially_load(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".env"
            path.write_text('MC_AGENT_USERNAME=fake-user\nLLM_API_KEY="fake-secret\n', encoding="utf-8")
            with patch.dict(os.environ, {}, clear=True):
                with self.assertRaises(ValueError) as error:
                    load_env_file(path)
                self.assertIn("line 2", str(error.exception))
                self.assertNotIn("fake-secret", str(error.exception))
                self.assertNotIn("MC_AGENT_USERNAME", os.environ)

    def test_missing_file_keeps_manual_environment(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.dict(os.environ, {"LLM_MODEL": "manual-model"}, clear=True):
                load_env_file(Path(directory) / ".env")
                self.assertEqual(os.environ["LLM_MODEL"], "manual-model")

    def test_runner_uses_file_settings_before_login_and_planner_creation(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".env"
            path.write_text(
                'MC_AGENT_USERNAME=fake-user\nMC_AGENT_PASSWORD=fake-password\n'
                'LLM_API_KEY=fake-key\nLLM_MODEL=fake-model\n', encoding="utf-8")
            output = io.StringIO()
            with patch.dict(os.environ, {}, clear=True), \
                    patch("mcagent.runner.DEFAULT_ENV_FILE", path), \
                    patch("mcagent.runner.MinecraftClient") as client, \
                    patch("mcagent.runner.Runner") as runner, redirect_stdout(output):
                runner.return_value.run.return_value = "complete"
                self.assertEqual(main([]), 0)
                client.return_value.login.assert_called_once_with("fake-user", "fake-password")
                planner = runner.call_args.args[1]
                self.assertEqual(planner.api_key, "fake-key")
                self.assertEqual(planner.model, "fake-model")
                client.return_value.close.assert_called_once()
            self.assertNotIn("fake-password", output.getvalue())
            self.assertNotIn("fake-key", output.getvalue())


if __name__ == "__main__":
    unittest.main()
