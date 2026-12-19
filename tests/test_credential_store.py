"""Credential deletion targets the requested namespace and is idempotent."""

import unittest
from unittest.mock import Mock, call, patch

from core.credential_store import delete_server_password, delete_square_credential


class CredentialDeletionTests(unittest.TestCase):
    def setUp(self):
        self.deleters = ((delete_server_password, "AI Desktop Monitor/SSH/"),
                         (delete_square_credential, "AI Desktop Monitor/Square/"))

    def test_delete_uses_generic_credential_type_and_exact_target(self):
        for delete, prefix in self.deleters:
            with self.subTest(prefix=prefix):
                api = Mock()
                api.CredDeleteW.return_value = True
                with patch("core.credential_store._api", return_value=api), \
                        patch("core.credential_store.ctypes.get_last_error") as last_error:
                    delete("example-reference")
                api.CredDeleteW.assert_called_once_with(prefix + "example-reference", 1, 0)
                last_error.assert_not_called()

    def test_repeated_deletion_accepts_not_found(self):
        for delete, prefix in self.deleters:
            with self.subTest(prefix=prefix):
                api = Mock()
                api.CredDeleteW.side_effect = [True, False]
                with patch("core.credential_store._api", return_value=api), \
                        patch("core.credential_store.ctypes.get_last_error", return_value=1168):
                    delete("example-reference")
                    delete("example-reference")
                expected = call(prefix + "example-reference", 1, 0)
                self.assertEqual(api.CredDeleteW.call_args_list, [expected, expected])

    def test_other_deletion_errors_are_reported(self):
        for delete, prefix in self.deleters:
            with self.subTest(prefix=prefix):
                api = Mock()
                api.CredDeleteW.return_value = False
                with patch("core.credential_store._api", return_value=api), \
                        patch("core.credential_store.ctypes.get_last_error", return_value=5):
                    with self.assertRaises(OSError) as caught:
                        delete("example-reference")
                self.assertEqual(caught.exception.errno, 5)


if __name__ == "__main__":
    unittest.main()
