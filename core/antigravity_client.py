"""Read Antigravity quota and active-task state from its loopback language server."""

import http.client
import json
import logging
import os
from pathlib import Path
import tempfile
import time

import psutil


LOG = logging.getLogger(__name__)
_QUOTA_PATH = "/exa.language_server_pb.LanguageServerService/RetrieveUserQuotaSummary"
_TRAJECTORIES_PATH = "/exa.language_server_pb.LanguageServerService/GetAllCascadeTrajectories"
_FIVE_HOUR_SECONDS = 5 * 60 * 60
_WEEK_SECONDS = 7 * 24 * 60 * 60
_BUCKET_KEYS = {
    "gemini-5h": "gemini_5h",
    "gemini-5-hour": "gemini_5h",
    "gemini-weekly": "gemini_weekly",
    "3p-5h": "claude_gpt_5h",
    "3p-weekly": "claude_gpt_weekly",
}
_POOL_WINDOWS = {
    "gemini_5h": _FIVE_HOUR_SECONDS,
    "gemini_weekly": _WEEK_SECONDS,
    "claude_gpt_5h": _FIVE_HOUR_SECONDS,
    "claude_gpt_weekly": _WEEK_SECONDS,
}
_ACTIVE_STATES = {"RUNNING", "BUSY", "CANCELING"}
_STATUS_KEYS = {"status", "runstatus", "cascaderunstatus", "cascadestatus"}


class AntigravityQuotaClient:
    """Read Antigravity quota windows from loopback."""

    def __init__(self, daemon_dir=None, history_path=None):
        self.daemon_dir = Path(daemon_dir) if daemon_dir else (
            Path.home() / ".gemini" / "antigravity" / "daemon"
        )
        self.history_path = Path(history_path) if history_path else (
            Path(__file__).resolve().parents[1] / "data" / "antigravity_quota_history.json"
        )

    def fetch(self):
        """Fetch both quota pools and retain bounded local history."""
        try:
            payload = self._post(_QUOTA_PATH)
            pools = self._quota_pools(payload)
            if not any(pools.values()):
                raise ValueError("Antigravity 未返回可识别的配额")

            now = int(time.time())
            history = self._load_history()
            snapshot = {"timestamp": now}
            for key, bucket in pools.items():
                if bucket:
                    snapshot[key] = bucket["remaining_percent"]
                    snapshot[f"{key}_reset_at"] = bucket.get("reset_at")
            history = [point for point in history if point.get("timestamp", 0) >= now - 8 * _WEEK_SECONDS]
            if not history or now - history[-1]["timestamp"] >= 60:
                history.append(snapshot)
                history = history[-2500:]
                try:
                    self._save_history(history)
                except OSError:
                    LOG.warning("Could not save Antigravity quota history")
            elif history:
                history = [*history, snapshot]
            return {
                "success": True,
                "source": "Antigravity 本地 Language Server",
                "updated_at": now,
                **self._display_pools(pools, history, now),
            }
        except Exception as exc:
            cached = self._cached_result()
            if cached:
                cached["stale"] = True
                cached["error"] = str(exc)
                return cached
            return {
                "success": False,
                "source": None,
                "error": str(exc),
            }

    def check_task_running(self):
        """Return True/False for a known task state, or None when the state is unknown."""
        try:
            payload = self._post(_TRAJECTORIES_PATH)
        except Exception:
            return None
        response = payload.get("response", payload)
        if response in ({}, []):
            return False
        if isinstance(response, dict) and response and all(
            key.lower() in {"trajectories", "trajectorysummaries", "cascadetrajectories"}
            and value in ({}, []) for key, value in response.items()
        ):
            return False
        statuses = []
        self._collect_statuses(response, statuses)
        if not statuses:
            return None
        return any(status in _ACTIVE_STATES for status in statuses)

    def _post(self, path):
        config = self._read_daemon_config()
        port = config.get("httpPort")
        token = config.get("csrfToken")
        if not isinstance(port, int) or not 1 <= port <= 65535 or not isinstance(token, str) or not token:
            raise ValueError("Antigravity 本地服务配置无效")

        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
        try:
            connection.request(
                "POST",
                path,
                body=b"{}",
                headers={
                    "Content-Type": "application/json",
                    "Connect-Protocol-Version": "1",
                    "X-Codeium-Csrf-Token": token,
                },
            )
            response = connection.getresponse()
            body = response.read(1_048_577)
            if response.status != 200:
                raise ValueError(f"Antigravity 本地服务返回 HTTP {response.status}")
            if len(body) > 1_048_576:
                raise ValueError("Antigravity 本地服务响应超出大小限制")
            payload = json.loads(body.decode("utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("Antigravity 本地服务响应格式无效")
            return payload
        finally:
            connection.close()

    def _read_daemon_config(self):
        candidates = []
        for path in self.daemon_dir.glob("hub_*.json"):
            try:
                with path.open("r", encoding="utf-8") as stream:
                    config = json.load(stream)
                if not isinstance(config, dict):
                    continue
                pid = config.get("pid")
                if type(pid) is not int or pid <= 0 or not psutil.pid_exists(pid):
                    continue
                if config.get("httpPort") and config.get("csrfToken"):
                    candidates.append((path.stat().st_mtime, config))
            except (OSError, ValueError, TypeError, psutil.Error):
                continue
        if candidates:
            return max(candidates, key=lambda item: item[0])[1]
        raise FileNotFoundError("未找到运行中的 Antigravity 本地服务")

    @staticmethod
    def _quota_pools(payload):
        groups = (payload.get("response") or {}).get("groups") or []
        result = dict.fromkeys(_POOL_WINDOWS)
        for group in groups:
            for bucket in group.get("buckets") or []:
                target = _BUCKET_KEYS.get(str(bucket.get("bucketId") or ""))
                if target:
                    try:
                        fraction = float(bucket.get("remainingFraction"))
                    except (TypeError, ValueError, OverflowError):
                        continue
                    if not 0 <= fraction <= 1:
                        continue
                    try:
                        reset_at = AntigravityQuotaClient._timestamp(bucket.get("resetTime"))
                    except (ValueError, OverflowError, OSError):
                        reset_at = None
                    result[target] = {
                        "remaining_percent": round(fraction * 100, 1),
                        "reset_at": reset_at,
                        "window_seconds": _POOL_WINDOWS[target],
                    }
        return result

    def _display_pools(self, pools, history, now):
        return {
            "gemini_5h": pools["gemini_5h"],
            "gemini_weekly": self._pool_result(pools["gemini_weekly"], history, "gemini_weekly", now, _WEEK_SECONDS),
            "claude_gpt_5h": pools["claude_gpt_5h"],
            "claude_gpt_weekly": self._pool_result(
                pools["claude_gpt_weekly"], history, "claude_gpt_weekly", now, _WEEK_SECONDS,
            ),
        }

    @staticmethod
    def _timestamp(value):
        if value is None or value == "":
            return None
        if isinstance(value, (int, float)):
            return int(value)
        from datetime import datetime

        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return int(parsed.timestamp())

    def _pool_result(self, pool, history, key, now, window_seconds):
        if not pool:
            return None
        reset_at = pool.get("reset_at")
        if reset_at is None:
            return {**pool, "curve_points": []}
        start = reset_at - window_seconds
        points = [
            (max(0.0, min(1.0, (int(item["timestamp"]) - start) / window_seconds)),
             float(item[key]))
            for item in history
            if key in item
            and item.get(f"{key}_reset_at") == reset_at
            and start <= int(item.get("timestamp", 0)) <= min(now, reset_at)
        ]
        return {
            **pool,
            "curve_points": points,
        }

    def _load_history(self):
        try:
            with self.history_path.open("r", encoding="utf-8") as stream:
                value = json.load(stream)
                if not isinstance(value, list):
                    return []
                history = []
                for point in value:
                    if not isinstance(point, dict) or type(point.get("timestamp")) is not int:
                        continue
                    clean = {"timestamp": point["timestamp"]}
                    for key in _POOL_WINDOWS:
                        percent = point.get(key)
                        if key == "gemini_weekly" and key not in point:
                            percent = point.get("gemini")
                        elif key == "claude_gpt_weekly" and key not in point:
                            percent = point.get("claude_gpt")
                        if type(percent) in (int, float) and 0 <= percent <= 100:
                            clean[key] = percent
                            reset_at = point.get(f"{key}_reset_at")
                            if type(reset_at) is int:
                                clean[f"{key}_reset_at"] = reset_at
                    if len(clean) > 1:
                        history.append(clean)
                return sorted(history, key=lambda point: point["timestamp"])
        except (OSError, ValueError, TypeError):
            return []

    def _save_history(self, history):
        self.history_path.parent.mkdir(parents=True, exist_ok=True)
        temporary_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.history_path.parent,
                prefix=".antigravity-quota-",
                suffix=".tmp",
                delete=False,
            ) as stream:
                temporary_path = Path(stream.name)
                json.dump(history, stream, ensure_ascii=True, separators=(",", ":"))
            os.replace(temporary_path, self.history_path)
        finally:
            if temporary_path and temporary_path.exists():
                temporary_path.unlink()

    def _cached_result(self):
        history = self._load_history()
        if not history:
            return None
        latest = history[-1]
        timestamp = int(latest.get("timestamp", 0))
        if not timestamp:
            return None
        pools = {}
        for key, window_seconds in _POOL_WINDOWS.items():
            pools[key] = ({
                "remaining_percent": latest[key],
                "reset_at": latest.get(f"{key}_reset_at"),
                "window_seconds": window_seconds,
            } if key in latest else None)
        return {
            "success": any(pools.values()),
            "source": "本地缓存",
            "updated_at": timestamp,
            **self._display_pools(pools, history, int(time.time())),
        }

    @classmethod
    def _collect_statuses(cls, value, result):
        if isinstance(value, dict):
            for key, item in value.items():
                if key.casefold() in _STATUS_KEYS and isinstance(item, str):
                    normalized = item.rsplit("_", 1)[-1].upper()
                    if normalized in _ACTIVE_STATES or normalized in {"IDLE", "COMPLETED", "FAILED", "CANCELLED"}:
                        result.append(normalized)
                cls._collect_statuses(item, result)
        elif isinstance(value, list):
            for item in value:
                cls._collect_statuses(item, result)
