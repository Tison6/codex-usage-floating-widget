"""Store application passwords in Windows Credential Manager."""

import ctypes
from ctypes import wintypes
import hashlib
import json


class Credential(ctypes.Structure):
    _fields_ = [
        ("Flags", wintypes.DWORD), ("Type", wintypes.DWORD),
        ("TargetName", wintypes.LPWSTR), ("Comment", wintypes.LPWSTR),
        ("LastWritten", wintypes.FILETIME), ("CredentialBlobSize", wintypes.DWORD),
        ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
        ("Persist", wintypes.DWORD), ("AttributeCount", wintypes.DWORD),
        ("Attributes", ctypes.c_void_p), ("TargetAlias", wintypes.LPWSTR),
        ("UserName", wintypes.LPWSTR),
    ]


def _target(base_url, email):
    identity = base_url.rstrip("/").lower() + "\n" + email.strip().lower()
    return "AI Desktop Monitor/AIHub/" + hashlib.sha256(identity.encode()).hexdigest()


def _api():
    api = ctypes.WinDLL("Advapi32", use_last_error=True)
    api.CredReadW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                             ctypes.POINTER(ctypes.POINTER(Credential))]
    api.CredReadW.restype = wintypes.BOOL
    api.CredWriteW.argtypes = [ctypes.POINTER(Credential), wintypes.DWORD]
    api.CredWriteW.restype = wintypes.BOOL
    api.CredFree.argtypes = [ctypes.c_void_p]
    return api


def read_password(base_url, email):
    if not email:
        return ""
    return _read_secret(_target(base_url, email))


def _read_secret(target):
    api = _api()
    pointer = ctypes.POINTER(Credential)()
    if not api.CredReadW(target, 1, 0, ctypes.byref(pointer)):
        error = ctypes.get_last_error()
        if error == 1168:
            return ""
        raise OSError(error, "无法读取 Windows 凭据管理器")
    try:
        return ctypes.string_at(pointer.contents.CredentialBlob,
                                pointer.contents.CredentialBlobSize).decode("utf-8")
    finally:
        api.CredFree(pointer)


def save_password(base_url, email, password):
    _save_secret(_target(base_url, email), email, password)


def _save_secret(target, username, password):
    blob = password.encode("utf-8")
    if not blob or len(blob) > 2560:
        raise ValueError("密码为空或超出凭据存储长度")
    buffer = (ctypes.c_ubyte * len(blob)).from_buffer_copy(blob)
    credential = Credential()
    credential.Type = 1
    credential.TargetName = target
    credential.UserName = username
    credential.CredentialBlobSize = len(blob)
    credential.CredentialBlob = buffer
    credential.Persist = 2
    if not _api().CredWriteW(ctypes.byref(credential), 0):
        raise OSError(ctypes.get_last_error(), "无法保存到 Windows 凭据管理器")


def save_server_password(reference, username, password):
    _save_secret("AI Desktop Monitor/SSH/" + reference, username, password)
    if read_server_password(reference) != password:
        raise OSError("服务器凭据保存后校验失败")


def read_server_password(reference):
    if not reference:
        return ""
    return _read_secret("AI Desktop Monitor/SSH/" + reference)


def delete_server_password(reference):
    _delete_secret("AI Desktop Monitor/SSH/" + reference)


def save_square_credential(reference, payload):
    target = "AI Desktop Monitor/Square/" + reference
    encoded = json.dumps(payload, ensure_ascii=False)
    _save_secret(target, "", encoded)
    if _read_secret(target) != encoded:
        raise OSError("Square 凭据保存后校验失败")


def read_square_credential(reference):
    if not reference:
        return {}
    encoded = _read_secret("AI Desktop Monitor/Square/" + reference)
    payload = json.loads(encoded) if encoded else {}
    if not isinstance(payload, dict) or any(not isinstance(value, str) for value in payload.values()):
        raise ValueError("Square 凭据格式无效")
    return payload


def delete_square_credential(reference):
    _delete_secret("AI Desktop Monitor/Square/" + reference)


def _delete_secret(target):
    api = _api()
    api.CredDeleteW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
    api.CredDeleteW.restype = wintypes.BOOL
    if not api.CredDeleteW(target, 1, 0):
        error = ctypes.get_last_error()
        if error != 1168:
            raise OSError(error, "无法删除 Windows 凭据")
