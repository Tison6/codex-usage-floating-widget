"""Persistence failures must not appear successful or prevent startup."""

import copy
import json
import logging
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

from core.config_manager import ConfigManager
from core.diagnostics import (configure_application_log, diagnostic_snapshot, error_logger,
                              redact, save_diagnostic_report, set_application_log_level)
from core.aihub_automation import AutomationEngine


class PersistenceDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name)

    def test_malformed_config_is_preserved_on_save(self):
        path = self.path / 'config.json'
        path.write_text('{broken', encoding='utf-8')
        config = ConfigManager(str(self.path))
        self.assertTrue(config.load_error)
        self.assertFalse(config.set('opacity', .5))
        self.assertEqual(path.read_text(encoding='utf-8'), '{broken')

    def test_atomic_replace_failure_preserves_disk_and_memory(self):
        config = ConfigManager(str(self.path))
        self.assertTrue(config.save_config())
        before = copy.deepcopy(config.config)
        disk = Path(config.config_path).read_bytes()
        with patch('core.config_manager.os.replace', side_effect=PermissionError):
            self.assertFalse(config.set('opacity', .5))
        self.assertEqual(config.config, before)
        self.assertEqual(Path(config.config_path).read_bytes(), disk)
        self.assertEqual(list(self.path.glob('.config-*.tmp')), [])

    def test_database_failure_stops_before_remote_operation(self):
        store = Mock()
        store.state.side_effect = sqlite3.OperationalError('locked')
        engine = AutomationEngine(store)
        engine.api_factory = Mock()
        result = engine.tick({}, {})
        engine.api_factory.assert_not_called()
        self.assertEqual(result['iq'], 'unknown')
        self.assertIn('读写失败', result['message'])

    def test_autostart_uses_quoted_current_windowless_interpreter(self):
        config = ConfigManager(str(self.path))
        registry = Mock()
        registry.__enter__ = Mock(return_value=registry)
        registry.__exit__ = Mock(return_value=False)
        with patch('core.config_manager.winreg.OpenKey', return_value=registry), \
                patch('core.config_manager.winreg.QueryValueEx', side_effect=FileNotFoundError), \
                patch('core.config_manager.winreg.SetValueEx') as write, \
                patch('core.config_manager.sys.executable', 'C:/Program Files/Python/python.exe'), \
                patch('core.config_manager.os.path.isfile', return_value=True):
            self.assertTrue(config.set_autostart(True, 'C:/My Widget/main.py'))
        command = write.call_args.args[-1].replace('\\', '/')
        self.assertEqual(command, '"C:/Program Files/Python/pythonw.exe" "C:/My Widget/main.py"')

    def test_redaction_covers_traceback_credential_formats(self):
        secret = 'example-sensitive-value'
        quoted_secret = "'first\n" + secret + "'"
        samples = [f'password={secret}', f'password: {secret}',
                   json.dumps({"api_key": secret}),
                   f"refresh_token={quoted_secret}",
                   f'Authorization: Bearer {secret}',
                   f'https://user:{secret}@example.invalid/path']
        for sample in samples:
            with self.subTest(sample=sample):
                self.assertNotIn(secret, redact(sample))
        self.assertNotIn('sk-1234567890abcdef', redact('key sk-1234567890abcdef'))
        self.assertEqual(redact('HTTP 400 at line 12'), 'HTTP 400 at line 12')

    def test_unwritable_log_directory_uses_fallback(self):
        logger = error_logger(self.path / 'missing' / 'error.log')
        self.assertIsInstance(logger.handlers[0], logging.StreamHandler)
        logger.handlers[0].close()

    def test_log_files_rotate_at_configured_size(self):
        logger = error_logger(self.path / 'error.log')
        handler = logger.handlers[0]
        self.addCleanup(handler.close)
        self.assertEqual(handler.maxBytes, 2 * 1024 * 1024)
        self.assertEqual(handler.backupCount, 3)
        handler.maxBytes = 80
        for _ in range(10):
            logger.error('an ordinary diagnostic message')
        self.assertTrue((self.path / 'error.log.1').is_file())
        self.assertLessEqual(len(list(self.path.glob('error.log*'))), 4)

    def test_application_log_filters_new_entries_and_redacts_formatted_arguments(self):
        path = self.path / "widget.log"
        logger = logging.getLogger("widget")
        previous = logger.level, logger.propagate
        with patch.object(logger, "handlers", []):
            try:
                self.assertIs(configure_application_log(path), logger)
                configure_application_log(path)
                self.assertEqual(len(logger.handlers), 1)
                component = logger.getChild("component")
                component.debug("hidden at default level")
                component.info("application ready")
                self.assertEqual(set_application_log_level("debug"), "DEBUG")
                component.debug("password=%s", "example-fixture")
                set_application_log_level("ERROR")
                component.warning("hidden after level change")
                component.error("connection failed")
                self.assertEqual(set_application_log_level("invalid"), "INFO")
            finally:
                for handler in logger.handlers:
                    handler.close()
                logger.setLevel(previous[0])
                logger.propagate = previous[1]

        output = path.read_text(encoding="utf-8")
        self.assertNotIn("hidden", output)
        self.assertNotIn("example-fixture", output)
        self.assertIn("+08:00 INFO [widget.component] application ready", output)
        self.assertIn("DEBUG [widget.component] password=[REDACTED]", output)
        self.assertIn("ERROR [widget.component] connection failed", output)

    def test_export_uses_allowlisted_stats_and_valid_dates(self):
        storage = Mock()
        storage.inspect.return_value = [
            {"key": "gpu", "path": "C:/widget-test-fixtures/private-user/private-server.db",
             "label": "private-host", "exists": True, "count": 2, "bytes": 512,
             "first": "2026-12-01 00:00:00", "last": "private-password",
             "error": "password=private-password", "numeric": False, "last_cleanup": 1796083200},
            {"key": "iq", "exists": True, "count": 1, "numeric": True,
             "first": 1796083200, "last": "private-user", "last_cleanup": "private-password"},
        ]
        report = diagnostic_snapshot(storage)
        serialized = json.dumps(report)
        for secret in ("private-user", "private-host", "private-password", "private-server"):
            self.assertNotIn(secret, serialized)
        self.assertEqual(report["history"][0]["first"], "2026-12-01 00:00:00")
        self.assertIsNone(report["history"][0]["last"])
        self.assertTrue(report["history"][0]["read_failed"])
        self.assertEqual(report["history"][0]["last_cleanup"], 1796083200)
        self.assertIsNone(report["history"][1]["last_cleanup"])
        self.assertIsNone(report["history"][1]["last"])
        self.assertGreater(report["resources"]["rss_bytes"], 0)
        self.assertGreaterEqual(report["resources"]["cpu_seconds"], 0)

    def test_export_replace_failure_preserves_existing_report(self):
        path = self.path / 'report.json'
        path.write_text('existing', encoding='utf-8')
        with patch('core.diagnostics.os.replace', side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                save_diagnostic_report(path, {"schema_version": 1})
        self.assertEqual(path.read_text(encoding='utf-8'), 'existing')
        self.assertEqual(list(self.path.glob('.widget-diagnostic-*.tmp')), [])

    def test_export_writes_valid_json(self):
        import json
        path = self.path / 'report.json'
        save_diagnostic_report(path, {"schema_version": 1, "history": []})
        self.assertEqual(json.loads(path.read_text(encoding='utf-8')),
                         {"schema_version": 1, "history": []})
