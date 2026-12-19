"""Square legacy-key migration validates readback and preserves failed saves."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from core.config_manager import ConfigManager
from core.credential_store import save_square_credential
from core.square_client import SquareAPIClient


class SquareCredentialMigrationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.path = self.directory / "config.json"
        self.path.write_text(json.dumps({"square_api_key": "example", "unrelated": True}),
                             encoding="utf-8")
        self.vault = {}
        self.write = patch("core.credential_store._save_secret",
                           side_effect=lambda target, user, value: self.vault.update({target: value}))
        self.read = patch("core.credential_store._read_secret",
                          side_effect=lambda target: self.vault.get(target, ""))
        self.write.start()
        self.addCleanup(self.write.stop)
        self.read.start()
        self.addCleanup(self.read.stop)
        self.enterContext(patch("core.credential_store._delete_secret",
                                side_effect=lambda target: self.vault.pop(target, None)))

    def test_legacy_key_migrates_and_restart_reads_saved_reference(self):
        config = ConfigManager(str(self.directory))
        self.assertFalse(config.last_error)
        saved = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertNotIn("square_api_key", saved)
        self.assertTrue(saved["square_credential"])
        self.assertTrue(saved["unrelated"])
        restarted = ConfigManager(str(self.directory))
        client = SquareAPIClient(config=restarted)
        self.addCleanup(client.session.close)
        self.assertFalse(hasattr(client, "account"))
        self.assertEqual(client.ratio_scope(), SquareAPIClient().ratio_scope())

    def test_failed_readback_keeps_original_config_file_and_plaintext_for_retry(self):
        before = self.path.read_bytes()
        with patch("core.credential_store._read_secret", return_value=""):
            config = ConfigManager(str(self.directory))
        self.assertTrue(config.last_error)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(config.get("square_api_key"), "example")
        self.assertIsNone(config.get("square_credential"))
        self.assertEqual(self.vault, {})

    def test_failed_config_replacement_keeps_original_file_and_memory(self):
        before = self.path.read_bytes()
        with patch("core.config_manager.os.replace", side_effect=PermissionError):
            config = ConfigManager(str(self.directory))
        self.assertTrue(config.last_error)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(config.get("square_api_key"), "example")
        self.assertIsNone(config.get("square_credential"))
        self.assertEqual(list(self.directory.glob(".config-*.tmp")), [])
        self.assertEqual(self.vault, {})

    def test_square_credential_write_requires_matching_readback(self):
        with patch("core.credential_store._read_secret", return_value=""):
            with self.assertRaises(OSError):
                save_square_credential("example-reference", {"legacy_key": "example"})


if __name__ == "__main__":
    unittest.main()
