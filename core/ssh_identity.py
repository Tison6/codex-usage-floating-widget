"""Persist first-use SSH identities and reject replacements on later connections."""

import base64
from contextlib import closing
import hashlib
from pathlib import Path
import sqlite3
import time

import paramiko


IDENTITY_DB = Path(__file__).resolve().parent.parent / "data" / "ssh_host_keys.sqlite3"


class HostIdentityError(paramiko.SSHException):
    pass


def fingerprint(key):
    digest = hashlib.sha256(key.asbytes()).digest()
    return "SHA256:" + base64.b64encode(digest).decode("ascii").rstrip("=")


def identity_records(db_path=IDENTITY_DB):
    path = Path(db_path)
    if not path.exists():
        return []
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=3)) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(row) for row in conn.execute(
            "SELECT hostname,key_type,public_key,first_seen FROM identities ORDER BY hostname,key_type")]


class RememberHostIdentity(paramiko.MissingHostKeyPolicy):
    def __init__(self, db_path=IDENTITY_DB):
        self.db_path = Path(db_path)

    def missing_host_key(self, client, hostname, key):
        try:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(self.db_path, timeout=3)) as conn:
                with conn:
                    conn.execute("BEGIN IMMEDIATE")
                    conn.execute(
                        "CREATE TABLE IF NOT EXISTS identities (hostname TEXT NOT NULL, "
                        "key_type TEXT NOT NULL, public_key TEXT NOT NULL, first_seen REAL NOT NULL, "
                        "PRIMARY KEY(hostname,key_type))")
                    previous = conn.execute(
                        "SELECT key_type,public_key FROM identities WHERE hostname=?", (hostname,)
                    ).fetchall()
                    current = (key.get_name(), key.get_base64())
                    if previous and current not in previous:
                        raise HostIdentityError("服务器身份已变化，连接已阻止，请核对服务器指纹")
                    conn.execute(
                        "INSERT OR IGNORE INTO identities VALUES (?,?,?,?)",
                        (hostname, *current, time.time()))
            client.get_host_keys().add(hostname, key.get_name(), key)
        except (OSError, sqlite3.Error) as exc:
            raise HostIdentityError("服务器身份记录无法保存或读取，连接已停止") from exc


def configure_host_identity(client, db_path=IDENTITY_DB, known_hosts=None):
    """Use existing OpenSSH trust, then local pins, then persisted first-use enrollment."""
    system_path = Path(known_hosts) if known_hosts is not None else Path.home() / ".ssh" / "known_hosts"
    try:
        if system_path.exists():
            client.load_host_keys(str(system_path))
        keys = client.get_host_keys()
        for row in identity_records(db_path):
            key = paramiko.PKey.from_type_string(row["key_type"], base64.b64decode(row["public_key"]))
            existing = keys.lookup(row["hostname"])
            if existing and row["key_type"] in existing and existing[row["key_type"]] != key:
                raise HostIdentityError("系统与插件的服务器身份记录冲突，请核对服务器指纹")
            keys.add(row["hostname"], row["key_type"], key)
        client.set_missing_host_key_policy(RememberHostIdentity(db_path))
    except HostIdentityError:
        raise
    except Exception as exc:
        raise HostIdentityError("服务器身份记录无法读取，连接已停止") from exc


def connection_error_message(error):
    if isinstance(error, paramiko.BadHostKeyException):
        return "服务器身份已变化，连接已阻止，请在设置中核对服务器指纹"
    if isinstance(error, HostIdentityError):
        return str(error)
    if isinstance(error, paramiko.AuthenticationException):
        return "服务器认证失败，请检查登录凭据"
    return "服务器连接或采样失败，正在重试"
