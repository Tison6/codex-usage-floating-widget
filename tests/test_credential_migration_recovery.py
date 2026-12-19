"""Credential migrations preserve the old configuration until atomic commit."""

import copy
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import call, patch

from core.config_manager import ConfigManager, DEFAULT_CONFIG


SQUARE_TARGET = "AI Desktop Monitor/Square/"
SERVER_TARGET = "AI Desktop Monitor/SSH/"


class CredentialMigrationRecoveryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.path = self.directory / "config.json"
        self.vault = {}
        self.write_secret = self.enterContext(patch(
            "core.credential_store._save_secret", side_effect=self.store_secret))
        self.read_secret = self.enterContext(patch(
            "core.credential_store._read_secret",
            side_effect=lambda target: self.vault.get(target, "")))
        self.delete_secret = self.enterContext(patch(
            "core.credential_store._delete_secret",
            side_effect=lambda target: self.vault.pop(target, None)))

    def store_secret(self, target, username, value):
        self.vault[target] = value

    def write_config(self, original):
        self.original = copy.deepcopy(original)
        self.path.write_text(json.dumps(original, indent=2), encoding="utf-8")
        self.original_bytes = self.path.read_bytes()

    def assert_original_preserved(self, config):
        expected = copy.deepcopy(DEFAULT_CONFIG)
        expected.update(self.original)
        self.assertTrue(config.last_error)
        self.assertEqual(config.config, expected)
        self.assertEqual(self.path.read_bytes(), self.original_bytes)
        self.assertEqual(list(self.directory.glob(".config-*.tmp")), [])

    def test_existing_square_credential_is_read_before_plaintext_is_removed(self):
        for payload in ({"legacy_key": "example-stored-key"},
                        {"username": "example-user", "password": "your-password"}):
            with self.subTest(fields=tuple(payload)):
                self.read_secret.reset_mock()
                target = SQUARE_TARGET + "existing"
                self.vault[target] = json.dumps(payload)
                self.write_config({"square_api_key": "example",
                                   "square_credential": "existing"})
                config = ConfigManager(str(self.directory))
                self.assertFalse(config.last_error)
                self.read_secret.assert_called_once_with(target)
                self.write_secret.assert_not_called()
                self.delete_secret.assert_not_called()
                saved = json.loads(self.path.read_text(encoding="utf-8"))
                self.assertNotIn("square_api_key", saved)
                self.assertNotIn("square_api_key", config.config)
                self.assertEqual(saved["square_credential"], "existing")
                self.assertEqual(self.vault, {target: json.dumps(payload)})

    def test_missing_or_invalid_existing_square_credential_preserves_plaintext(self):
        for encoded in ("", "{}", "{invalid", "[]", '{"username": 7}',
                        '{"password": "example"}', '{"username": "", "legacy_key": ""}',
                        '{"unrelated": "example"}'):
            with self.subTest(encoded=encoded):
                target = SQUARE_TARGET + "existing"
                self.vault[target] = encoded
                self.write_config({"square_api_key": "example",
                                   "square_credential": "existing"})
                config = ConfigManager(str(self.directory))
                self.assert_original_preserved(config)
                self.write_secret.assert_not_called()
                self.delete_secret.assert_not_called()
                self.assertEqual(self.vault, {target: encoded})

    def test_existing_square_read_errors_preserve_plaintext_and_do_not_log_values(self):
        for error in (OSError("example-private-read"), ValueError("example-private-read")):
            with self.subTest(error=type(error).__name__):
                self.read_secret.side_effect = error
                self.write_config({"square_api_key": "example",
                                   "square_credential": "existing"})
                output = io.StringIO()
                with redirect_stdout(output):
                    config = ConfigManager(str(self.directory))
                self.assert_original_preserved(config)
                self.assertNotIn("example-private-read", output.getvalue() + config.last_error)
                self.assertNotIn("example", output.getvalue() + config.last_error)
                self.write_secret.assert_not_called()
                self.delete_secret.assert_not_called()

    def test_failed_replace_keeps_verified_existing_square_credential(self):
        target = SQUARE_TARGET + "existing"
        self.vault[target] = json.dumps({"legacy_key": "example-stored-key"})
        original_vault = self.vault.copy()
        self.write_config({"square_api_key": "example", "square_credential": "existing"})
        with patch("core.config_manager.os.replace", side_effect=PermissionError):
            config = ConfigManager(str(self.directory))
        self.assert_original_preserved(config)
        self.assertEqual(self.vault, original_vault)
        self.delete_secret.assert_not_called()

    def test_failed_square_config_save_removes_new_credential_at_each_stage(self):
        failures = (("tempfile.NamedTemporaryFile", PermissionError),
                    ("json.dump", TypeError),
                    ("os.fsync", OSError),
                    ("os.replace", PermissionError))
        for operation, error in failures:
            with self.subTest(operation=operation):
                self.write_secret.reset_mock()
                self.delete_secret.reset_mock()
                self.vault.clear()
                self.vault[SQUARE_TARGET + "unrelated"] = "example-unrelated"
                original_vault = self.vault.copy()
                self.write_config({"square_api_key": "example"})
                with patch("core.config_manager." + operation, side_effect=error):
                    config = ConfigManager(str(self.directory))
                target = self.write_secret.call_args.args[0]
                self.delete_secret.assert_called_once_with(target)
                self.assert_original_preserved(config)
                self.assertEqual(self.vault, original_vault)

    def test_failed_square_readback_removes_partially_written_credential(self):
        self.write_config({"square_api_key": "example"})
        self.read_secret.side_effect = None
        self.read_secret.return_value = ""
        config = ConfigManager(str(self.directory))
        target = self.write_secret.call_args.args[0]
        self.delete_secret.assert_called_once_with(target)
        self.assert_original_preserved(config)
        self.assertEqual(self.vault, {})

    def test_retry_after_failed_square_commit_creates_a_fresh_reference(self):
        self.write_config({"square_api_key": "example"})
        with patch("core.config_manager.os.replace", side_effect=PermissionError):
            config = ConfigManager(str(self.directory))
        failed_target = self.write_secret.call_args.args[0]
        self.assert_original_preserved(config)
        self.assertTrue(config.save_config())
        reference = config.get("square_credential")
        self.assertNotEqual(SQUARE_TARGET + reference, failed_target)
        self.assertNotIn(failed_target, self.vault)
        self.assertEqual(self.vault, {
            SQUARE_TARGET + reference: json.dumps({"legacy_key": "example"})})
        self.assertNotIn("square_api_key", config.config)
        self.assertFalse(config.last_error)
        self.delete_secret.assert_called_once_with(failed_target)

    def test_failed_server_readback_removes_partially_written_credential(self):
        self.write_config({"servers": [{"user": "example-user", "password": "your-password",
                                        "password_credential": "old-server"}]})
        target = SERVER_TARGET + "old-server"
        self.vault[target] = "example-old-password"
        original_vault = self.vault.copy()
        self.read_secret.side_effect = None
        self.read_secret.return_value = ""
        config = ConfigManager(str(self.directory))
        new_target = self.write_secret.call_args.args[0]
        self.delete_secret.assert_called_once_with(new_target)
        self.assert_original_preserved(config)
        self.assertEqual(self.vault, original_vault)

    def test_failed_set_restores_server_reference_and_deletes_new_credential(self):
        self.write_config({"servers": [{"user": "example-user", "password_credential": "old"}]})
        target = SERVER_TARGET + "old"
        self.vault[target] = "example-old-password"
        config = ConfigManager(str(self.directory))
        with patch("core.config_manager.os.replace", side_effect=PermissionError):
            result = config.set("servers", [{"user": "example-user", "password": "placeholder"}])
        self.assertFalse(result)
        new_target = self.write_secret.call_args.args[0]
        self.assertNotEqual(new_target, target)
        self.delete_secret.assert_called_once_with(new_target)
        self.assert_original_preserved(config)
        self.assertEqual(self.vault, {target: "example-old-password"})

    def test_successful_combined_migration_keeps_new_and_existing_credentials(self):
        self.write_config({"square_api_key": "example", "servers": [
            {"user": "example-user", "password": "placeholder", "password_credential": "old"},
            {"user": "example-second", "password": "changeme"}]})
        self.vault[SERVER_TARGET + "old"] = "example-old-password"
        config = ConfigManager(str(self.directory))
        self.assertFalse(config.last_error)
        self.assertEqual(self.write_secret.call_count, 3)
        self.delete_secret.assert_not_called()
        self.assertEqual(len(self.vault), 4)
        self.assertEqual(self.vault[SERVER_TARGET + "old"], "example-old-password")
        saved = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertNotIn("square_api_key", saved)
        self.assertEqual(json.loads(self.vault[SQUARE_TARGET + saved["square_credential"]]),
                         {"legacy_key": "example"})
        for server, password in zip(saved["servers"], ("placeholder", "changeme")):
            self.assertNotIn("password", server)
            self.assertEqual(self.vault[SERVER_TARGET + server["password_credential"]], password)
        restarted = ConfigManager(str(self.directory))
        self.assertEqual(restarted.config, config.config)
        self.assertEqual(self.write_secret.call_count, 3)
        self.delete_secret.assert_not_called()

    def test_partial_combined_write_failure_rolls_back_all_new_credentials(self):
        self.write_config({"square_api_key": "example", "servers": [
            {"user": "example-user", "password": "placeholder", "password_credential": "old"},
            {"user": "example-second", "password": "changeme"}]})
        self.vault[SERVER_TARGET + "old"] = "example-old-password"
        original_vault = self.vault.copy()

        def fail_third_write(target, username, value):
            self.store_secret(target, username, value)
            if self.write_secret.call_count == 3:
                raise OSError("example-private-write")

        self.write_secret.side_effect = fail_third_write
        config = ConfigManager(str(self.directory))
        self.assert_original_preserved(config)
        self.assertEqual(self.vault, original_vault)
        targets = [item.args[0] for item in self.write_secret.call_args_list]
        self.assertEqual(len(targets), 3)
        self.assertEqual(self.delete_secret.call_args_list, [call(target) for target in reversed(targets)])

    def test_failed_combined_commit_rolls_back_all_new_credentials(self):
        self.write_config({"square_api_key": "example", "servers": [
            {"user": "example-user", "password": "placeholder", "password_credential": "old"},
            {"user": "example-second", "password": "changeme"}]})
        self.vault[SERVER_TARGET + "old"] = "example-old-password"
        self.vault[SQUARE_TARGET + "unrelated"] = "example-unrelated"
        original_vault = self.vault.copy()
        with patch("core.config_manager.os.replace", side_effect=PermissionError):
            config = ConfigManager(str(self.directory))
        self.assert_original_preserved(config)
        self.assertEqual(self.vault, original_vault)
        targets = [item.args[0] for item in self.write_secret.call_args_list]
        self.assertEqual(len(targets), 3)
        self.assertEqual(self.delete_secret.call_args_list, [call(target) for target in reversed(targets)])

    def test_cleanup_failure_preserves_config_continues_rollback_and_redacts_errors(self):
        self.write_config({"square_api_key": "example", "servers": [
            {"user": "example-user", "password": "placeholder", "password_credential": "old"}]})
        self.vault[SERVER_TARGET + "old"] = "example-old-password"

        def fail_server_cleanup(target):
            if target.startswith(SERVER_TARGET):
                raise OSError("example-private-cleanup")
            self.vault.pop(target, None)

        self.delete_secret.side_effect = fail_server_cleanup
        output = io.StringIO()
        with patch("core.config_manager.os.replace", side_effect=PermissionError("example-private-save")), \
                redirect_stdout(output):
            config = ConfigManager(str(self.directory))
        self.assert_original_preserved(config)
        targets = [item.args[0] for item in self.write_secret.call_args_list]
        self.assertEqual(self.delete_secret.call_args_list, [call(target) for target in reversed(targets)])
        self.assertNotIn(targets[0], self.vault)
        self.assertIn(targets[1], self.vault)
        self.assertEqual(self.vault[SERVER_TARGET + "old"], "example-old-password")
        self.assertIn("清理", config.last_error)
        for value in ("example-private-save", "example-private-cleanup", "example", "placeholder"):
            self.assertNotIn(value, output.getvalue() + config.last_error)


if __name__ == "__main__":
    unittest.main()
