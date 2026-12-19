"""Release checks include unstaged changes and publishable new files."""

import os
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from scripts.check_public_content import content_issues


SCANNER = Path(__file__).resolve().parents[1] / "scripts" / "check_public_content.py"


class CredentialLiteralPolicyTests(unittest.TestCase):
    def test_error_code_names_do_not_match_credential_field_names(self):
        content = b'{"invalid_api_key": "API credential rejected"}'
        self.assertEqual(list(content_issues("fixture.py", content)), [])

    def test_exact_approved_placeholders_are_allowed(self):
        for field in ("password", "square_api_key", "access_token", "refresh_token"):
            for value in ("example", "placeholder", "changeme", "your-password", "your-api-key", "MUST_NOT_EXPORT"):
                with self.subTest(field=field, value=value):
                    content = json.dumps({field: value}).encode("utf-8")
                    self.assertEqual(list(content_issues("fixture.py", content)), [])

    def test_placeholder_suffixes_remain_blocked_in_json_and_attribute_assignments(self):
        for value in ("placeholder-old-access", "placeholder-new-access", "example-legacy"):
            samples = (json.dumps({"access_token": value}), f"self._access_token = {value!r}")
            for content in samples:
                with self.subTest(value=value, content=content):
                    self.assertEqual(list(content_issues("fixture.py", content.encode("utf-8"))),
                                     [("credential literal", 1)])


class PublicContentTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.environment = os.environ.copy()
        self.environment.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="safe.directory",
                                GIT_CONFIG_VALUE_0=self.directory.as_posix())
        self.git("init", "-q")

    def git(self, *arguments):
        subprocess.run(["git", *arguments], cwd=self.directory, env=self.environment,
                       check=True, capture_output=True)

    def scan(self, *arguments):
        return subprocess.run([sys.executable, str(SCANNER), *arguments],
                              cwd=self.directory, env=self.environment,
                              capture_output=True, text=True, timeout=15)

    def test_working_tree_checks_unstaged_content_without_printing_secret(self):
        path = self.directory / "app.py"
        path.write_text("value = 1\n", encoding="utf-8")
        self.git("add", "app.py")
        secret = "sk-" + "x" * 32
        path.write_text(json.dumps({"api_key": secret}), encoding="utf-8")
        self.assertEqual(self.scan("--all").returncode, 0)
        result = self.scan("--working-tree")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("app.py:1: access token", result.stdout)
        self.assertNotIn(secret, result.stdout + result.stderr)

    def test_new_files_are_checked_and_ignored_runtime_data_stays_local(self):
        (self.directory / ".gitignore").write_text("config.json\ndata/\n", encoding="utf-8")
        private = 'password = "' + "local-test-secret" + '"\n'
        (self.directory / "config.json").write_text(private, encoding="utf-8")
        (self.directory / "data").mkdir()
        (self.directory / "data" / "local.py").write_text(private, encoding="utf-8")
        self.assertEqual(self.scan("--working-tree").returncode, 0)
        (self.directory / "new.py").write_text(private, encoding="utf-8")
        result = self.scan("--working-tree")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("new.py:1: credential literal", result.stdout)
        self.assertNotIn("config.json:", result.stdout)
        self.assertNotIn("data/local.py:", result.stdout)


if __name__ == "__main__":
    unittest.main()
