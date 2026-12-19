"""Load the default CA bundle from memory for fresh HTTPS connections."""

from pathlib import Path
import threading

from requests import adapters
from requests.exceptions import SSLError
from requests.utils import extract_zipped_paths


class CABundleAdapter(adapters.HTTPAdapter):
    """Keep normal TLS contexts while avoiding repeated Windows PEM file reads."""

    def __init__(self, *args, **kwargs):
        self._ca_lock = threading.Lock()
        self._ca_identity = None
        self._ca_data = None
        super().__init__(*args, **kwargs)

    def _default_ca_data(self):
        path = Path(extract_zipped_paths(adapters.DEFAULT_CA_BUNDLE_PATH))
        stat = path.stat()
        identity = (str(path), stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
        with self._ca_lock:
            if identity != self._ca_identity:
                try:
                    data = path.read_text(encoding="ascii")
                except (UnicodeError, IsADirectoryError):
                    return None
                self._ca_identity = identity
                self._ca_data = data
            return self._ca_data

    def build_connection_pool_key_attributes(self, request, verify, cert=None):
        # Requests versions before 2.32.2 continue through their normal adapter path.
        host, pool = super().build_connection_pool_key_attributes(request, verify, cert)
        if host["scheme"] == "https" and verify is True and cert is None and not pool.get("ssl_context"):
            data = self._default_ca_data()
            if data is not None:
                pool["ca_cert_data"] = data
        return host, pool

    def cert_verify(self, conn, url, verify, cert):
        super().cert_verify(conn, url, verify, cert)
        data = conn.conn_kw.get("ca_cert_data")
        if url.lower().startswith("https") and verify is True and cert is None and data is not None:
            if data != self._default_ca_data():
                raise SSLError("The CA bundle changed while preparing the connection. Retry the request.")
            # urllib3 verifies against ca_cert_data using a fresh SSL context.
            conn.ca_certs = None
            conn.ca_cert_dir = None
