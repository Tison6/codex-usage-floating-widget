"""
ChatGPT / Codex Usage & Rate Limit Client.
Directly interfaces with ~/.codex/auth.json and ChatGPT backend wham/usage endpoint.
Automatically parses 5H rolling limit, weekly quota, plan details, and reset timers.
Uses compact time units (d, h, m, 5H).
"""

import os
import json
import time
import hashlib
import math
import tempfile
from pathlib import Path
from contextlib import closing
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Dict, Any, Optional, List
import requests


def format_duration_compact(seconds: int) -> str:
    """Format duration in seconds into compact string (e.g. 1d18h, 3h7m, 45m)."""
    if seconds <= 0:
        return "即将重置"
    
    days = seconds // 86400
    hours = (seconds % 86400) // 3600
    minutes = (seconds % 3600) // 60
    
    parts = []
    if days > 0:
        parts.append(f"{days}d")
    if hours > 0:
        parts.append(f"{hours}h")
    if minutes > 0 and days == 0:
        parts.append(f"{minutes}m")
    if not parts:
        parts.append(f"{minutes}m" if minutes > 0 else "<1m")
    
    return "".join(parts)


def format_window_name_compact(window_seconds: int) -> str:
    """Translate window duration to display title."""
    if window_seconds <= 18000:  # <= 5 hours
        return "5H"
    elif window_seconds <= 86400:  # <= 24 hours
        return "24H"
    elif window_seconds <= 604800:  # <= 7 days
        return "周限额"
    else:
        return f"{window_seconds // 86400}d"


class CodexUsageClient:
    """Client for fetching ChatGPT Plus / Codex usage stats."""
    
    def __init__(self, auth_file_path: Optional[str] = None):
        if auth_file_path:
            self.auth_path = os.path.expanduser(auth_file_path)
        else:
            self.auth_path = os.path.expanduser("~/.codex/auth.json")
        
        self.cached_data: Optional[Dict[str, Any]] = None
        self.last_fetch_time: float = 0
        self.last_error: Optional[str] = None
        self._auth_mtime: float = 0
        self._access_token: Optional[str] = None
        self._account_id: Optional[str] = None
        self._credential_identity = None
        self._retry_at = 0.0

        self.session = requests.Session()
        adapter = requests.adapters.HTTPAdapter(pool_connections=8, pool_maxsize=8, max_retries=1)
        self.session.mount("https://", adapter)
        self.session.mount("http://", adapter)

    def reload_auth_if_needed(self) -> bool:
        """Check if auth.json was modified and reload tokens.
        If auth.json is missing tokens (e.g. CC Switch swapped to third-party proxy),
        fall back to CC Switch SQLite database (~/.cc-switch/cc-switch.db).
        """
        self._access_token = None
        self._account_id = None
        self._auth_mtime = 0
        try:
            with open(self.auth_path, "r", encoding="utf-8") as stream:
                data = json.load(stream)
            tokens = data.get("tokens") or {}
            if tokens.get("access_token"):
                self._access_token = tokens["access_token"]
                self._account_id = tokens.get("account_id")
                self._auth_mtime = os.path.getmtime(self.auth_path)
                self.last_error = None
                return True
        except (OSError, ValueError, AttributeError, TypeError):
            pass

        fallback = self._get_fallback_tokens_from_cc_switch()
        if fallback:
            self._access_token, self._account_id = fallback
            self.last_error = None
            return True
        self.last_error = "未找到有效的 ChatGPT OAuth 凭证 (auth.json 与 CC Switch 均无可用 Token)"
        return False

    def _get_fallback_tokens_from_cc_switch(self) -> Optional[tuple]:
        """Attempt to read official OpenAI OAuth tokens from CC Switch local database."""
        db_path = os.path.expanduser("~/.cc-switch/cc-switch.db")
        if not os.path.exists(db_path):
            return None
        try:
            import sqlite3
            with closing(sqlite3.connect(db_path)) as conn:
                rows = conn.execute(
                    "SELECT settings_config FROM providers WHERE app_type='codex' AND (name LIKE '%Official%' OR name LIKE '%OpenAI%')"
                ).fetchall()
            for (settings_raw,) in rows:
                if not settings_raw:
                    continue
                try:
                    settings = json.loads(settings_raw)
                    auth = settings.get("auth", {})
                    tokens = auth.get("tokens", {})
                    token = tokens.get("access_token")
                    acct_id = tokens.get("account_id")
                    if token:
                        return token, acct_id
                except Exception:
                    continue
        except Exception:
            pass
        return None

    def refresh_access_token(self) -> bool:
        """Refresh once without overwriting a login changed during the request."""
        from PyQt5.QtCore import QLockFile

        identity = os.path.normcase(os.path.realpath(self.auth_path))
        lock_name = "widget-auth-" + hashlib.sha256(identity.encode()).hexdigest() + ".lock"
        lock = QLockFile(os.path.join(tempfile.gettempdir(), lock_name))
        if not lock.tryLock(0):
            self.last_error = "登录正在刷新，请稍后重试"
            return False
        response = None
        temporary = None
        try:
            path = Path(self.auth_path)
            snapshot = path.read_bytes()
            data = json.loads(snapshot)
            tokens = data.get("tokens") or {}
            refresh_token = tokens.get("refresh_token")
            if not refresh_token:
                return False
            # A login may have changed after the original usage request failed.
            current_access = tokens.get("access_token")
            if current_access and self._access_token and current_access != self._access_token:
                return self.reload_auth_if_needed()
            response = self.session.post(
                "https://auth.openai.com/oauth/token",
                data={"client_id": "app_EMoamEEZ73f0CkXaXp7hrann",
                      "grant_type": "refresh_token", "refresh_token": refresh_token}, timeout=12)
            if response.status_code != 200:
                self.last_error = f"登录刷新未完成 ({response.status_code})"
                return False
            result = response.json()
            access_token = result.get("access_token")
            if not isinstance(access_token, str) or not access_token:
                self.last_error = "登录刷新返回格式异常"
                return False
            tokens["access_token"] = access_token
            tokens["refresh_token"] = result.get("refresh_token") or refresh_token
            if result.get("id_token"):
                tokens["id_token"] = result["id_token"]
            data["tokens"] = tokens
            data["last_refresh"] = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                             prefix=".widget-auth-", suffix=".tmp", delete=False) as stream:
                temporary = stream.name
                json.dump(data, stream, indent=2)
                stream.flush()
                os.fsync(stream.fileno())
            if path.read_bytes() != snapshot:
                # External login tools do not share our lock. Keep their newer file.
                return self.reload_auth_if_needed()
            os.replace(temporary, path)
            temporary = None
            self._access_token = access_token
            self._account_id = tokens.get("account_id")
            self._auth_mtime = path.stat().st_mtime
            self.last_error = None
            return True
        except (OSError, ValueError, AttributeError, TypeError, requests.RequestException):
            self.last_error = "登录刷新未完成，请稍后重试或重新登录"
            return False
        finally:
            if response is not None:
                response.close()
            if temporary is not None:
                try:
                    os.unlink(temporary)
                except OSError:
                    pass
            lock.unlock()

    def _cached_failure(self, error, plan_type):
        self.last_error = error
        retry = {"retry_at": self._retry_at} if self._retry_at else {}
        if self.cached_data:
            return {**self.cached_data, "stale": True, "error": error, "warning": error, **retry}
        return {"success": False, "error": error, "plan_type": plan_type, **retry}

    def _retry_delay(self, response):
        value = response.headers.get("Retry-After", "")
        try:
            delay = float(value)
        except (ValueError, TypeError):
            try:
                delay = parsedate_to_datetime(value).timestamp() - time.time()
            except (ValueError, TypeError, OverflowError, AttributeError):
                delay = 60
        if not math.isfinite(delay):
            delay = 60
        return min(86400, max(1, delay))

    def _usage_response(self, response):
        if response.status_code == 200:
            parsed = self._parse_response(response.json())
            self.last_error = None
            self._retry_at = 0
            self.cached_data = parsed
            self.last_fetch_time = time.time()
            return parsed
        if response.status_code == 401:
            self._access_token = None
            self._auth_mtime = 0
            self.last_error = "登录凭证失效 (401)"
            return {"success": False, "error": self.last_error, "plan_type": "未登录"}
        if response.status_code == 429:
            self._retry_at = time.time() + self._retry_delay(response)
            return self._cached_failure("请求频繁 (429)，等待重试", "限频")
        return self._cached_failure(f"API 错误 ({response.status_code})", "错误")

    def fetch_usage(self, force: bool = False, timeout: int = 15) -> Dict[str, Any]:
        """
        Fetch ChatGPT / Codex usage stats from backend-api/wham/usage.
        Returns parsed structured dictionary.
        """
        now = time.time()
        if not self.reload_auth_if_needed():
            self.cached_data = None
            self._credential_identity = None
            self._retry_at = 0
            return {
                "success": False,
                "error": self.last_error or "未认证",
                "plan_type": "未知",
                "primary_window": None,
                "secondary_window": None,
                "five_hour_window": None,
                "weekly_window": None,
                "reset_credits": 0,
            }

        identity = (self._account_id, self._access_token)
        if identity != self._credential_identity:
            self.cached_data = None
            self.last_fetch_time = 0
            self._retry_at = 0
            self._credential_identity = identity
        if now < self._retry_at:
            return self._cached_failure("请求频繁 (429)，等待重试", "限频")
        if not force and self.cached_data and now - self.last_fetch_time < 10:
            return self.cached_data
        
        url = "https://chatgpt.com/backend-api/wham/usage"
        headers = {
            "Authorization": f"Bearer {self._access_token}",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Accept": "application/json",
        }
        if self._account_id:
            headers["ChatGPT-Account-Id"] = self._account_id

        resp = None
        retry_resp = None
        try:
            resp = self.session.get(url, headers=headers, timeout=timeout)
            if resp.status_code == 401:
                # Try refreshing token once if 401 occurs
                resp.close()
                resp = None
                if self.refresh_access_token():
                    headers["Authorization"] = f"Bearer {self._access_token}"
                    self._credential_identity = (self._account_id, self._access_token)
                    self.cached_data = None
                    self.last_fetch_time = 0
                    headers.pop("ChatGPT-Account-Id", None)
                    if self._account_id:
                        headers["ChatGPT-Account-Id"] = self._account_id
                    retry_resp = self.session.get(url, headers=headers, timeout=timeout)
                    return self._usage_response(retry_resp)

                self.last_error = "登录凭证失效 (401)"
                self._access_token = None
                self._auth_mtime = 0
                return {"success": False, "error": self.last_error, "plan_type": "未登录"}
            return self._usage_response(resp)
        except (requests.exceptions.Timeout, requests.exceptions.RequestException) as e:
            # Quick 1-time retry for transient network / proxy hiccup
            if resp is not None:
                resp.close()
                resp = None
            if retry_resp is not None:
                retry_resp.close()
                retry_resp = None
            try:
                time.sleep(0.5)
                retry_resp = self.session.get(url, headers=headers, timeout=timeout)
                return self._usage_response(retry_resp)
            except Exception:
                pass

            err_str = "网络超时" if isinstance(e, requests.exceptions.Timeout) else "网络请求失败"
            return self._cached_failure(err_str, "超时" if "超时" in err_str else "异常")
        except (ValueError, TypeError, AttributeError):
            return self._cached_failure("额度接口返回格式异常", "异常")
        finally:
            if resp is not None:
                resp.close()
            if retry_resp is not None:
                retry_resp.close()

    def _parse_window(self, win: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        """Helper to parse a rate limit window object."""
        if not win or not isinstance(win, dict):
            return None
            
        used_pct = int(win.get("used_percent", 0))
        remain_pct = max(0, 100 - used_pct)
        win_secs = int(win.get("limit_window_seconds", 604800))
        reset_after = int(win.get("reset_after_seconds", 0))
        reset_at = win.get("reset_at")
        
        reset_at_str = ""
        if reset_at:
            try:
                dt = datetime.fromtimestamp(reset_at)
                reset_at_str = dt.strftime("%m-%d %H:%M")
            except Exception:
                pass
        
        if remain_pct > 30:
            bar_color = "#3B82F6"
        elif remain_pct > 10:
            bar_color = "#F59E0B"
        else:
            bar_color = "#EF4444"
            
        return {
            "name": format_window_name_compact(win_secs),
            "used_percent": used_pct,
            "remaining_percent": remain_pct,
            "window_seconds": win_secs,
            "reset_after_seconds": reset_after,
            "reset_countdown": format_duration_compact(reset_after),
            "reset_at_str": reset_at_str,
            "bar_color": bar_color,
            "reset_at": reset_at,
        }

    def _parse_response(self, raw: Dict[str, Any]) -> Dict[str, Any]:
        """Parse raw JSON response from wham/usage into structured models."""
        plan_type = raw.get("plan_type", "plus").upper()
        rate_limit = raw.get("rate_limit", {}) or {}
        
        pw_info = self._parse_window(rate_limit.get("primary_window"))
        sw_info = self._parse_window(rate_limit.get("secondary_window"))
        
        five_hour_info = None
        weekly_info = None
        
        all_windows = [w for w in [pw_info, sw_info] if w]
        
        add_limits = raw.get("additional_rate_limits")
        if isinstance(add_limits, list):
            for al in add_limits:
                parsed_al = self._parse_window(al)
                if parsed_al:
                    all_windows.append(parsed_al)
                    
        for w in all_windows:
            w_sec = w.get("window_seconds", 0)
            if w_sec <= 18000 and not five_hour_info:
                five_hour_info = w
            elif w_sec > 86400 and not weekly_info:
                weekly_info = w
            elif not weekly_info:
                weekly_info = w
                
        if not weekly_info and pw_info:
            weekly_info = pw_info

        reset_credits_obj = raw.get("rate_limit_reset_credits", {}) or {}
        reset_credits_count = reset_credits_obj.get("available_count", 0)

        credits_obj = raw.get("credits", {}) or {}
        has_credits = credits_obj.get("has_credits", False)
        balance = credits_obj.get("balance", "0")

        return {
            "success": True,
            "email": raw.get("email", ""),
            "plan_type": plan_type,
            "allowed": rate_limit.get("allowed", True),
            "limit_reached": rate_limit.get("limit_reached", False),
            "primary_window": pw_info,
            "secondary_window": sw_info,
            "five_hour_window": five_hour_info,
            "weekly_window": weekly_info,
            "reset_credits": reset_credits_count,
            "has_credits": has_credits,
            "balance": balance,
            "fetch_time": datetime.now().strftime("%H:%M:%S"),
            "fetched_at": time.time(),
            "account_key": hashlib.sha256(str(self._account_id or self._access_token or "unknown").encode()).hexdigest(),
        }


if __name__ == "__main__":
    client = CodexUsageClient()
    res = client.fetch_usage()
    print("Fetch Result:", json.dumps(res, indent=2, ensure_ascii=False))
