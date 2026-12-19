"""Default CA loading keeps verification and request-specific trust isolated."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import ssl
import tempfile
import threading
import unittest
from unittest.mock import patch
import warnings

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
import requests
from urllib3 import HTTPSConnectionPool

from core.http_adapter import CABundleAdapter


def certificate(name, key, issuer=None, issuer_key=None, ca=False):
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = datetime.now(timezone.utc)
    builder = (x509.CertificateBuilder().subject_name(subject)
               .issuer_name(issuer.subject if issuer else subject)
               .public_key(key.public_key()).serial_number(x509.random_serial_number())
               .not_valid_before(now - timedelta(minutes=1))
               .not_valid_after(now + timedelta(days=1))
               .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True)
               .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
               .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(
                   (issuer_key or key).public_key()), critical=False)
               .add_extension(x509.KeyUsage(digital_signature=True, content_commitment=False,
                                            key_encipherment=True, data_encipherment=False,
                                            key_agreement=False, key_cert_sign=ca, crl_sign=ca,
                                            encipher_only=False, decipher_only=False), critical=True))
    if not ca:
        builder = builder.add_extension(x509.SubjectAlternativeName([x509.DNSName(name)]), critical=False)
    return builder.sign(issuer_key or key, hashes.SHA256())


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *args):
        pass


@unittest.skipUnless(hasattr(requests.adapters.HTTPAdapter, "build_connection_pool_key_attributes"),
                     "Older requests versions use the unchanged adapter path")
class CABundleAdapterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory()
        cls.root = Path(cls.directory.name)
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        ca = certificate("test CA", key, ca=True)
        cls.ca_data = ca.public_bytes(serialization.Encoding.PEM)
        other_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cls.other_ca = certificate("other test CA", other_key, ca=True).public_bytes(serialization.Encoding.PEM)
        leaf_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        leaf = certificate("localhost", leaf_key, ca, key)
        leaf_path = cls.root / "leaf.pem"
        key_path = cls.root / "leaf-key.pem"
        leaf_path.write_bytes(leaf.public_bytes(serialization.Encoding.PEM))
        key_path.write_bytes(leaf_key.private_bytes(serialization.Encoding.PEM,
                                                   serialization.PrivateFormat.PKCS8,
                                                   serialization.NoEncryption()))
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(leaf_path, key_path)
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.server.socket = context.wrap_socket(cls.server.socket, server_side=True)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)
        cls.directory.cleanup()

    def setUp(self):
        self.ca_path = self.root / f"{self._testMethodName}-ca.pem"
        self.ca_path.write_bytes(self.ca_data)
        patcher = patch("requests.adapters.DEFAULT_CA_BUNDLE_PATH", str(self.ca_path))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.session = requests.Session()
        self.session.trust_env = False
        self.adapter = CABundleAdapter()
        self.session.mount("https://", self.adapter)
        self.addCleanup(self.session.close)
        self.url = f"https://localhost:{self.server.server_port}/"

    def read(self, url=None, **kwargs):
        with self.session.get(url or self.url, timeout=3, **kwargs) as response:
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.text, "ok")

    def test_default_ca_is_read_once_for_concurrent_pools(self):
        request = requests.Request("GET", self.url).prepare()
        original_read = Path.read_text
        reads = []

        def read(path, *args, **kwargs):
            reads.append(path)
            return original_read(path, *args, **kwargs)

        with patch.object(Path, "read_text", read), ThreadPoolExecutor(max_workers=4) as executor:
            pools = list(executor.map(
                lambda _: self.adapter.build_connection_pool_key_attributes(request, True, None)[1], range(4)))
        self.assertEqual(reads, [self.ca_path])
        self.assertTrue(all(pool["ca_cert_data"] == self.ca_data.decode("ascii") for pool in pools))
        self.assertTrue(all(pool["cert_reqs"] == "CERT_REQUIRED" for pool in pools))
        self.assertTrue(all("ssl_context" not in pool for pool in pools))

    def test_trusted_connections_use_memory_bundle(self):
        self.read()
        pool = self.adapter.get_connection_with_tls_context(requests.Request("GET", self.url).prepare(), True)
        self.assertIsNone(pool.ca_certs)
        self.assertIsNone(pool.ca_cert_dir)
        self.assertEqual(pool.conn_kw["ca_cert_data"], self.ca_data.decode("ascii"))
        self.assertEqual(pool.cert_reqs, "CERT_REQUIRED")
        self.adapter.close()
        self.read()

    def test_hostname_mismatch_is_rejected(self):
        with self.assertRaises(requests.exceptions.SSLError):
            self.read(self.url.replace("localhost", "127.0.0.1"))

    def test_untrusted_certificate_is_rejected(self):
        self.ca_path.write_bytes(self.other_ca)
        with self.assertRaises(requests.exceptions.SSLError):
            self.read()

    def test_unverified_pool_cannot_change_verified_pool(self):
        wrong_hostname = self.url.replace("localhost", "127.0.0.1")
        self.read()
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            self.read(wrong_hostname, verify=False)
        with self.assertRaises(requests.exceptions.SSLError):
            self.read(wrong_hostname)
        self.read()

    def test_custom_ca_is_kept_separate(self):
        other = self.root / "custom-ca.pem"
        other.write_bytes(self.other_ca)
        self.read()
        with self.assertRaises(requests.exceptions.SSLError):
            self.read(verify=str(other))
        self.read()

    def test_ca_rotation_creates_new_trust_pool(self):
        self.read()
        self.ca_path.write_bytes(self.other_ca)
        with self.assertRaises(requests.exceptions.SSLError):
            self.read()

    def test_ca_change_between_pool_creation_and_verification_rejects_request(self):
        request = requests.Request("GET", self.url).prepare()
        pool = self.adapter.get_connection_with_tls_context(request, True)
        self.ca_path.write_bytes(self.other_ca)
        with self.assertRaises(requests.exceptions.SSLError):
            self.adapter.cert_verify(pool, self.url, True, None)

    def test_proxy_target_uses_verified_memory_bundle(self):
        request = requests.Request("GET", self.url).prepare()
        pool = self.adapter.get_connection_with_tls_context(
            request, True, proxies={"https": "http://proxy.example.invalid:8080"})
        self.adapter.cert_verify(pool, self.url, True, None)
        self.assertEqual(pool.conn_kw["ca_cert_data"], self.ca_data.decode("ascii"))
        self.assertEqual(pool.cert_reqs, "CERT_REQUIRED")

    def test_http_custom_ca_and_client_cert_keep_standard_options(self):
        cases = [("http://example.invalid", True, None), (self.url, False, None),
                 (self.url, str(self.ca_path), None), (self.url, True, ("cert.pem", "key.pem"))]
        for url, verify, cert in cases:
            with self.subTest(url=url, verify=verify, cert=cert):
                _, pool = self.adapter.build_connection_pool_key_attributes(
                    requests.Request("GET", url).prepare(), verify, cert)
                self.assertNotIn("ca_cert_data", pool)

    def test_legacy_pool_keeps_standard_file_verification(self):
        pool = HTTPSConnectionPool("localhost")
        self.addCleanup(pool.close)
        self.adapter.cert_verify(pool, self.url, True, None)
        self.assertEqual(pool.ca_certs, str(self.ca_path))
        self.assertEqual(pool.cert_reqs, "CERT_REQUIRED")
