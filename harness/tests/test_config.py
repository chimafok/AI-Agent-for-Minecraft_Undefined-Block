import base64
import io
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from mcagent.config import convert_env_file, load_env_file, main as config_main
from mcagent.env_crypto import ENCRYPTED_VALUE_PREFIX, decrypt_value, encrypt_value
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


class EncryptedEnvValidationTest(unittest.TestCase):
    def test_invalid_ciphertext_does_not_load_or_expose_values(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".env"
            for key in ("LLM_API_KEY", "MC_AGENT_PASSWORD"):
                with self.subTest(key=key):
                    path.write_text(f"LLM_MODEL=fake-model\n{key}=dpapi:v1:fake-secret!\n",
                                    encoding="utf-8")
                    with patch.dict(os.environ, {}, clear=True):
                        with self.assertRaises(ValueError) as error:
                            load_env_file(path)
                        self.assertNotIn("fake-secret", str(error.exception))
                        self.assertEqual(dict(os.environ), {})

    def test_non_windows_reports_platform_requirement(self):
        with patch("mcagent.env_crypto.os.name", "posix"):
            with self.assertRaisesRegex(ValueError, "require Windows"):
                encrypt_value("fake-key")

    def test_failed_replace_keeps_original_and_removes_temporary_file(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".env"
            original = b"LLM_API_KEY=fake-secret\n"
            path.write_bytes(original)
            with patch("mcagent.config.encrypt_value", return_value=ENCRYPTED_VALUE_PREFIX + "fake"), \
                    patch("mcagent.config.decrypt_value", return_value="fake-secret"), \
                    patch("mcagent.config.os.replace", side_effect=OSError("replace failed")):
                with self.assertRaisesRegex(OSError, "replace failed"):
                    convert_env_file(path, encrypt=True)
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(list(Path(directory).iterdir()), [path])

    def test_verification_failure_keeps_original(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".env"
            original = b"LLM_API_KEY=fake-secret\n"
            path.write_bytes(original)
            with patch("mcagent.config.encrypt_value", return_value="ciphertext"), \
                    patch("mcagent.config.decrypt_value", return_value="different"):
                with self.assertRaisesRegex(ValueError, "verification failed"):
                    convert_env_file(path, encrypt=True)
            self.assertEqual(path.read_bytes(), original)

    def test_cli_rejects_malformed_plaintext_without_exposing_secret(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".env"
            original = b'LLM_API_KEY="fake-secret\n'
            path.write_bytes(original)
            errors = io.StringIO()
            with redirect_stderr(errors):
                self.assertEqual(config_main(["encrypt", "--file", str(path)]), 1)
            self.assertNotIn("fake-secret", errors.getvalue())
            self.assertEqual(path.read_bytes(), original)

    def test_offline_runner_does_not_load_encrypted_settings(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".env"
            path.write_text("LLM_API_KEY=dpapi:v1:invalid!\n", encoding="utf-8")
            with patch("mcagent.runner.DEFAULT_ENV_FILE", path), \
                    patch("mcagent.runner.load_env_file") as loader, \
                    patch("mcagent.runner.Runner") as runner, redirect_stdout(io.StringIO()):
                runner.return_value.run.return_value = "complete"
                self.assertEqual(main(["--offline-demo"]), 0)
                loader.assert_not_called()

    def test_process_credentials_override_unreadable_encrypted_values(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".env"
            path.write_text("LLM_API_KEY=dpapi:v1:invalid!\nMC_AGENT_PASSWORD=dpapi:v1:invalid!\n"
                            "LLM_MODEL=file-model\n", encoding="utf-8")
            overrides = {"LLM_API_KEY": "process-key", "MC_AGENT_PASSWORD": "process-password"}
            with patch.dict(os.environ, overrides, clear=True), \
                    patch("mcagent.config.decrypt_value") as decrypt:
                load_env_file(path)
                decrypt.assert_not_called()
                for key, value in overrides.items():
                    self.assertEqual(os.environ[key], value)
                self.assertEqual(os.environ["LLM_MODEL"], "file-model")

    def test_other_values_with_encryption_prefix_remain_literal(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".env"
            path.write_text("MC_AGENT_USERNAME=dpapi:v1:literal\nLLM_API_KEY=plain-key\n",
                            encoding="utf-8")
            with patch.dict(os.environ, {}, clear=True), \
                    patch("mcagent.config.decrypt_value") as decrypt:
                load_env_file(path)
                decrypt.assert_not_called()
                self.assertEqual(os.environ["MC_AGENT_USERNAME"], "dpapi:v1:literal")

    def test_missing_or_empty_credentials_keep_original_file(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".env"
            for original, error in ((b"LLM_MODEL=fake-model\n", "not found"),
                                    (b"LLM_API_KEY=\n", "empty"),
                                    (b"MC_AGENT_PASSWORD=\n", "empty")):
                with self.subTest(original=original):
                    path.write_bytes(original)
                    with self.assertRaisesRegex(ValueError, error):
                        convert_env_file(path, encrypt=True)
                    self.assertEqual(path.read_bytes(), original)

    def test_failure_on_second_credential_keeps_whole_original_file(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".env"
            original = b"LLM_API_KEY=fake-key\nMC_AGENT_PASSWORD=fake-password\n"
            path.write_bytes(original)
            with patch("mcagent.config.encrypt_value",
                       side_effect=[ENCRYPTED_VALUE_PREFIX + "fake", ValueError("encryption failed")]), \
                    patch("mcagent.config.decrypt_value", return_value="fake-key"):
                with self.assertRaisesRegex(ValueError, "encryption failed"):
                    convert_env_file(path, encrypt=True)
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(list(Path(directory).iterdir()), [path])


@unittest.skipUnless(os.name == "nt", "DPAPI requires Windows")
class WindowsEncryptedEnvTest(unittest.TestCase):
    def test_both_credentials_are_encrypted_and_formatting_survives_round_trip(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".env"
            original = ('# comment\r\nMC_AGENT_USERNAME=测试用户\r\n'
                        'MC_AGENT_PASSWORD=" fake#=$value\\literal "\r\n'
                        "  LLM_API_KEY = 'fake-key#=literal'  \r\n"
                        'LLM_MODEL=fake-model\r\n').encode("utf-8-sig")
            path.write_bytes(original)
            convert_env_file(path, encrypt=True)
            encrypted = path.read_bytes()
            self.assertIn(b"  LLM_API_KEY = 'dpapi:v1:", encrypted)
            self.assertIn(b'MC_AGENT_PASSWORD="dpapi:v1:', encrypted)
            self.assertNotIn(b"fake-key", encrypted)
            self.assertNotIn(b" fake#", encrypted)
            original_lines = original.splitlines(keepends=True)
            encrypted_lines = encrypted.splitlines(keepends=True)
            self.assertEqual(len(original_lines), len(encrypted_lines))
            for index in (0, 1, 4):
                self.assertEqual(encrypted_lines[index], original_lines[index])
            self.assertTrue(encrypted_lines[2].endswith(b'"\r\n'))
            self.assertTrue(encrypted_lines[3].endswith(b"'  \r\n"))
            with patch.dict(os.environ, {}, clear=True):
                load_env_file(path)
                self.assertEqual(os.environ["LLM_API_KEY"], "fake-key#=literal")
                self.assertEqual(os.environ["MC_AGENT_PASSWORD"], " fake#=$value\\literal ")
            with patch.dict(os.environ, {"LLM_API_KEY": "from-process"}, clear=True):
                load_env_file(path)
                self.assertEqual(os.environ["MC_AGENT_USERNAME"], "测试用户")
                self.assertEqual(os.environ["MC_AGENT_PASSWORD"], " fake#=$value\\literal ")
                self.assertEqual(os.environ["LLM_API_KEY"], "from-process")
            self.assertEqual(path.read_bytes(), encrypted)
            self.assertEqual(list(Path(directory).iterdir()), [path])
            with self.assertRaisesRegex(ValueError, "already encrypted"):
                convert_env_file(path, encrypt=True)
            self.assertEqual(path.read_bytes(), encrypted)
            convert_env_file(path, encrypt=False)
            self.assertEqual(path.read_bytes(), original)
            with self.assertRaisesRegex(ValueError, "already plaintext"):
                convert_env_file(path, encrypt=False)

    def test_damaged_ciphertext_is_rejected(self):
        encrypted = encrypt_value("fake-secret")
        blob = bytearray(base64.b64decode(encrypted[len(ENCRYPTED_VALUE_PREFIX):]))
        blob[-1] ^= 0xFF
        with self.assertRaises(ValueError) as error:
            decrypt_value(ENCRYPTED_VALUE_PREFIX + base64.b64encode(blob).decode("ascii"))
        self.assertNotIn("fake-secret", str(error.exception))

    def test_cli_round_trip_does_not_print_credentials(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".env"
            original = b"LLM_API_KEY=fake-secret\nMC_AGENT_PASSWORD=fake-password\n"
            path.write_bytes(original)
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(config_main(["encrypt", "--file", str(path)]), 0)
                self.assertTrue(path.read_bytes().startswith(b"LLM_API_KEY=dpapi:v1:"))
                self.assertIn(b"MC_AGENT_PASSWORD=dpapi:v1:", path.read_bytes())
                self.assertEqual(config_main(["decrypt", "--file", str(path)]), 0)
            self.assertEqual(path.read_bytes(), original)
            self.assertNotIn("fake-secret", output.getvalue())
            self.assertNotIn("fake-password", output.getvalue())

    def test_runner_loads_encrypted_settings_before_login(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".env"
            path.write_text("MC_AGENT_USERNAME=fake-user\n"
                            f"MC_AGENT_PASSWORD={encrypt_value('fake-password')}\n"
                            f"LLM_API_KEY={encrypt_value('fake-key')}\nLLM_MODEL=fake-model\n",
                            encoding="utf-8")
            output = io.StringIO()
            with patch.dict(os.environ, {}, clear=True), \
                    patch("mcagent.runner.DEFAULT_ENV_FILE", path), \
                    patch("mcagent.runner.MinecraftClient") as client, \
                    patch("mcagent.runner.Runner") as runner, redirect_stdout(output):
                runner.return_value.run.return_value = "complete"
                self.assertEqual(main([]), 0)
                client.return_value.login.assert_called_once_with("fake-user", "fake-password")
                self.assertEqual(runner.call_args.args[1].api_key, "fake-key")
            self.assertNotIn("fake-key", output.getvalue())
            self.assertNotIn("fake-password", output.getvalue())

    def test_encrypting_password_preserves_already_encrypted_api_key(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".env"
            api_key = encrypt_value("fake-key")
            path.write_bytes(f"LLM_API_KEY={api_key}\nMC_AGENT_PASSWORD=fake-password\n".encode("utf-8"))
            convert_env_file(path, encrypt=True)
            encrypted = path.read_bytes()
            self.assertIn(f"LLM_API_KEY={api_key}\n".encode("utf-8"), encrypted)
            self.assertIn(b"MC_AGENT_PASSWORD=dpapi:v1:", encrypted)
            self.assertNotIn(b"fake-password", encrypted)
            with patch.dict(os.environ, {}, clear=True):
                load_env_file(path)
                self.assertEqual(os.environ["LLM_API_KEY"], "fake-key")
                self.assertEqual(os.environ["MC_AGENT_PASSWORD"], "fake-password")

    def test_password_can_be_encrypted_without_api_key(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".env"
            original = b"MC_AGENT_USERNAME=fake-user\nMC_AGENT_PASSWORD=fake-password\n"
            path.write_bytes(original)
            convert_env_file(path, encrypt=True)
            self.assertIn(b"MC_AGENT_PASSWORD=dpapi:v1:", path.read_bytes())
            with patch.dict(os.environ, {}, clear=True):
                load_env_file(path)
                self.assertEqual(os.environ["MC_AGENT_PASSWORD"], "fake-password")
            convert_env_file(path, encrypt=False)
            self.assertEqual(path.read_bytes(), original)

    def test_all_duplicate_api_keys_are_encrypted(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".env"
            original = b"LLM_API_KEY=first-secret\nLLM_MODEL=fake-model\nLLM_API_KEY=last-secret"
            path.write_bytes(original)
            convert_env_file(path, encrypt=True)
            encrypted = path.read_bytes()
            self.assertNotIn(b"first-secret", encrypted)
            self.assertNotIn(b"last-secret", encrypted)
            self.assertEqual(encrypted.count(b"LLM_API_KEY=dpapi:v1:"), 2)
            self.assertFalse(encrypted.endswith(b"\n"))
            with patch.dict(os.environ, {}, clear=True):
                load_env_file(path)
                self.assertEqual(os.environ["LLM_API_KEY"], "last-secret")
            convert_env_file(path, encrypt=False)
            self.assertEqual(path.read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
