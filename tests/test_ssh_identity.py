import concurrent.futures
from pathlib import Path
import tempfile
import unittest

import paramiko

from core.ssh_identity import (
    HostIdentityError, RememberHostIdentity, configure_host_identity, identity_records,
)


class SSHIdentityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.key = paramiko.RSAKey.generate(1024)
        cls.other_key = paramiko.RSAKey.generate(1024)

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.db = Path(self.directory.name) / "identities.db"
        self.known = Path(self.directory.name) / "known_hosts"

    def client(self):
        client = paramiko.SSHClient()
        self.addCleanup(client.close)
        configure_host_identity(client, self.db, self.known)
        return client

    def test_first_use_persists_and_reload_accepts_same_key(self):
        RememberHostIdentity(self.db).missing_host_key(self.client(), "host", self.key)
        self.assertEqual(len(identity_records(self.db)), 1)
        self.assertEqual(self.client().get_host_keys()["host"]["ssh-rsa"], self.key)
        RememberHostIdentity(self.db).missing_host_key(self.client(), "host", self.key)
        self.assertEqual(len(identity_records(self.db)), 1)

    def test_changed_key_rejected_without_replacing_original(self):
        policy = RememberHostIdentity(self.db)
        policy.missing_host_key(self.client(), "host", self.key)
        with self.assertRaises(HostIdentityError):
            policy.missing_host_key(self.client(), "host", self.other_key)
        self.assertEqual(identity_records(self.db)[0]["public_key"], self.key.get_base64())

    def test_parallel_enrollment_preserves_all_hosts(self):
        def enroll(index):
            client = paramiko.SSHClient()
            try:
                RememberHostIdentity(self.db).missing_host_key(client, str(index), self.key)
            finally:
                client.close()
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(enroll, range(12)))
        self.assertEqual(len(identity_records(self.db)), 12)

    def test_failed_persistence_rejects_connection(self):
        with self.assertRaises(HostIdentityError):
            RememberHostIdentity(Path(self.directory.name)).missing_host_key(
                self.client(), "host", self.key)

    def test_conflict_with_existing_known_hosts_is_reported(self):
        RememberHostIdentity(self.db).missing_host_key(self.client(), "host", self.key)
        keys = paramiko.HostKeys()
        keys.add("host", "ssh-rsa", self.other_key)
        keys.save(str(self.known))
        with self.assertRaises(HostIdentityError):
            self.client()
