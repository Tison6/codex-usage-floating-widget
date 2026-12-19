"""Server credential migration preserves restart and failed-save recovery."""

import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from core.config_manager import ConfigManager
from core.credential_store import save_server_password
from core.server_monitor import SingleWindowsServerWorker


class ServerCredentialTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.path = self.directory / "config.json"
        self.original = {"servers": [{"id": "demo", "user": "demo-user",
                                      "password": "example"}]}
        self.path.write_text(json.dumps(self.original), encoding="utf-8")
        self.delete = self.enterContext(patch("core.config_manager.delete_server_password"))

    def test_migration_and_restart_use_reference_without_plaintext(self):
        vault = {}
        with patch("core.config_manager.save_server_password",
                   side_effect=lambda reference, user, password: vault.update({reference: password})):
            config = ConfigManager(str(self.directory))
        self.assertFalse(config.last_error)
        saved = json.loads(self.path.read_text(encoding="utf-8"))
        server = saved["servers"][0]
        self.assertNotIn("password", server)
        self.assertNotIn('"password"', self.path.read_text(encoding="utf-8"))
        restarted = ConfigManager(str(self.directory))
        self.assertEqual(restarted.get("servers"), saved["servers"])
        worker = SingleWindowsServerWorker(restarted.get("servers")[0])
        with patch("core.server_monitor.read_server_password", side_effect=vault.get), \
                patch("core.server_monitor.configure_host_identity"), \
                patch("core.server_monitor.paramiko.SSHClient") as client:
            client.return_value.connect.side_effect = RuntimeError("stop after authentication")
            worker.status_updated.connect(
                lambda identity, status: worker.stop() if status == "error" else None)
            worker.run()
        self.assertEqual(client.return_value.connect.call_args.kwargs["password"], "example")
        self.delete.assert_not_called()

    def test_unavailable_vault_keeps_original_file_and_memory(self):
        original_bytes = self.path.read_bytes()
        with patch("core.config_manager.save_server_password", side_effect=OSError("unavailable")):
            config = ConfigManager(str(self.directory))
            self.assertTrue(config.last_error)
            self.assertEqual(config.get("servers"), self.original["servers"])
            self.assertEqual(self.path.read_bytes(), original_bytes)
            self.assertFalse(config.set("opacity", .5))
            self.assertNotEqual(config.get("opacity"), .5)

    def test_failed_replace_preserves_previous_credential_reference(self):
        self.path.write_text(json.dumps({"servers": [{"password_credential": "old"}]}),
                             encoding="utf-8")
        config = ConfigManager(str(self.directory))
        previous = copy.deepcopy(config.config)
        with patch("core.config_manager.save_server_password") as save, \
                patch("core.config_manager.os.replace", side_effect=PermissionError):
            self.assertFalse(config.set("servers", self.original["servers"]))
        self.assertNotEqual(save.call_args.args[0], "old")
        self.delete.assert_called_once_with(save.call_args.args[0])
        self.assertEqual(config.config, previous)
        self.assertEqual(json.loads(self.path.read_text())["servers"][0]["password_credential"], "old")

    def test_write_requires_successful_readback(self):
        with patch("core.credential_store._save_secret"), \
                patch("core.credential_store.read_server_password", return_value=""):
            with self.assertRaises(OSError):
                save_server_password("reference", "demo-user", "demo-secret")


if __name__ == "__main__":
    unittest.main()
