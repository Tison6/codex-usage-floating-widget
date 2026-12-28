"""
Configuration and State Management.
Handles loading, updating, saving config.json, and Windows autostart registry toggle.
"""

import os
import json
import logging
import winreg
import tempfile
import copy
import sys
import uuid
from typing import Dict, Any
from core.diagnostics import DEFAULT_LOG_LEVEL
from core.metric_colors import DEFAULT_METRIC_COLOR_RANGES

from core.credential_store import (
    delete_server_password,
    delete_square_credential,
    read_square_credential,
    save_server_password,
    save_square_credential,
)

APP_NAME = "DesktopBatteryCodexWidget"
LOG = logging.getLogger("widget." + __name__)
CONFIG_FILE_NAME = "config.json"
SCALE_OPTIONS = (("80%", 0.96), ("100% (标准)", 1.20), ("120%", 1.44))

DEFAULT_CONFIG: Dict[str, Any] = {
    "window_pos": [100, 100],
    "is_mini_mode": False,
    "always_on_top": True,
    "lock_position": False,
    "auto_snap": True,
    "opacity": 0.95,
    "scale": 1.20,
    "theme": "dark",
    "log_level": DEFAULT_LOG_LEVEL,
    "aihub_metric_color_ranges": DEFAULT_METRIC_COLOR_RANGES,
    "bt_interval_sec": 10,
    "codex_interval_sec": 60,
    "antigravity_interval_sec": 300,
    "codex_quota_enabled": True,
    "claude_quota_enabled": True,
    "claude_interval_sec": 60,
    "claude_auth_file_path": "~/.claude/.credentials.json",
    "auth_file_path": "~/.codex/auth.json",
    "autostart": False,
}


class ConfigManager:
    """Manages application configurations and persistence."""
    
    def __init__(self, config_dir: str = None):
        if config_dir is None:
            config_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        self.config_path = os.path.join(config_dir, CONFIG_FILE_NAME)
        self.last_error = ""
        self.load_error = ""
        self.config = self.load_config()
        has_server_password = any(
            server.get("password") for server in self.config.get("servers", [])
            if isinstance(server, dict)
        )
        if not self.load_error and (has_server_password or self.config.get("square_api_key")):
            self.save_config()

    def load_config(self) -> Dict[str, Any]:
        """Load config from disk or return default."""
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        if os.path.exists(self.config_path):
            try:
                with open(self.config_path, "r", encoding="utf-8") as f:
                    saved = json.load(f)
                    if not isinstance(saved, dict):
                        raise ValueError("Configuration must be an object")
                    cfg.update(saved)
            except (OSError, ValueError) as error:
                self.load_error = "配置读取失败，原文件已保留。请修复配置文件后重新启动。"
                self.last_error = self.load_error
                LOG.error("Configuration load failed (%s)", type(error).__name__)
        return cfg

    def save_config(self) -> bool:
        """Save current config to disk."""
        if self.load_error:
            self.last_error = self.load_error
            return False
        temporary_path = None
        created_credentials = []
        try:
            saved_config = copy.deepcopy(self.config)
            legacy_square_key = saved_config.get("square_api_key")
            if legacy_square_key:
                reference = saved_config.get("square_credential")
                if reference:
                    credential = read_square_credential(reference)
                    if not (credential.get("username") or credential.get("legacy_key")):
                        raise OSError("Square 凭据不存在或无法用于登录")
                else:
                    reference = uuid.uuid4().hex
                    # Register before writing because readback can fail after creation.
                    created_credentials.append((delete_square_credential, reference))
                    save_square_credential(reference, {"legacy_key": legacy_square_key})
                    saved_config["square_credential"] = reference
            saved_config.pop("square_api_key", None)
            for server in saved_config.get("servers", []):
                if isinstance(server, dict) and server.get("password"):
                    # A new reference preserves the previous credential if replacing
                    # the configuration fails after the credential is written.
                    reference = uuid.uuid4().hex
                    created_credentials.append((delete_server_password, reference))
                    save_server_password(reference, server.get("user", ""), server["password"])
                    server["password_credential"] = reference
                    del server["password"]
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=os.path.dirname(self.config_path),
                                             prefix=".config-", suffix=".tmp", delete=False) as f:
                temporary_path = f.name
                json.dump(saved_config, f, indent=2, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            os.replace(temporary_path, self.config_path)
            self.config = saved_config
            self.last_error = ""
            return True
        except (OSError, TypeError, ValueError) as error:
            self.last_error = "设置未保存，请检查配置文件权限和剩余磁盘空间。"
            LOG.error("Configuration save failed (%s)", type(error).__name__)
            for delete_credential, reference in reversed(created_credentials):
                try:
                    delete_credential(reference)
                except (OSError, TypeError, ValueError) as cleanup_error:
                    self.last_error = "设置未保存，旧配置已保留，但部分新建凭据未能清理。"
                    LOG.error("Credential cleanup failed (%s)", type(cleanup_error).__name__)
            return False
        finally:
            if temporary_path:
                try:
                    os.unlink(temporary_path)
                except OSError:
                    pass

    def get(self, key: str, default: Any = None) -> Any:
        return self.config.get(key, default)

    def set(self, key: str, value: Any, auto_save: bool = True):
        previous = self.config.copy()
        self.config[key] = value
        if auto_save and not self.save_config():
            self.config = previous
            return False
        return True

    def set_autostart(self, enable: bool, exe_or_script_path: str) -> bool:
        """Persist settings and restore the registry entry if persistence fails."""
        key_path = r"Software\Microsoft\Windows\CurrentVersion\Run"
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0,
                                winreg.KEY_QUERY_VALUE | winreg.KEY_SET_VALUE) as key:
                try:
                    previous = winreg.QueryValueEx(key, APP_NAME)
                except FileNotFoundError:
                    previous = None
                if enable:
                    interpreter = sys.executable
                    windowless = os.path.join(os.path.dirname(interpreter), "pythonw.exe")
                    if os.path.isfile(windowless):
                        interpreter = windowless
                    command = (f'"{interpreter}" "{exe_or_script_path}"'
                               if exe_or_script_path.lower().endswith('.py')
                               else f'"{exe_or_script_path}"')
                    winreg.SetValueEx(key, APP_NAME, 0, winreg.REG_SZ, command)
                else:
                    try:
                        winreg.DeleteValue(key, APP_NAME)
                    except FileNotFoundError:
                        pass
                if self.set("autostart", enable):
                    return True
                if previous is not None:
                    winreg.SetValueEx(key, APP_NAME, 0, previous[1], previous[0])
                else:
                    try:
                        winreg.DeleteValue(key, APP_NAME)
                    except FileNotFoundError:
                        pass
        except OSError as error:
            self.last_error = "开机启动设置未保存，请检查系统权限。"
            LOG.error("Autostart settings update failed (%s)", type(error).__name__)
        return False

    def check_autostart_active(self) -> bool:
        """Check if registry key exists."""
        key_path = r"Software\Microsoft\Windows\CurrentVersion\Run"
        try:
            key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_READ)
            val, _ = winreg.QueryValueEx(key, APP_NAME)
            winreg.CloseKey(key)
            return bool(val)
        except FileNotFoundError:
            return False
        except Exception:
            return False
