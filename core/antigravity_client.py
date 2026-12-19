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
_WEEK_SECONDS = 7 * 24 * 60 * 60
_ACTIVE_STATES = {"RUNNING", "BUSY", "CANCELING"}
_STATUS_KEYS = {"status", "runstatus", "cascaderunstatus", "cascadestatus"}


class AntigravityQuotaClient:
    """Read local weekly quota without sending credentials outside loopback."""

    def __init__(self, daemon_dir=None, history_path=None):
        self.daemon_dir = Path(daemon_dir) if daemon_dir else (
            Path.home() / ".gemini" / "antigravity" / "daemon"
        )
        self.history_path = Path(history_path) if history_path else (
            Path(__file__).resolve().parents[1] / "data" / "antigravity_quota_history.json"
        )

    def fetch(self):
        """Fetch weekly pools and retain a bounded local history for the seven-day chart."""
        try:
            payload = self._post(_QUOTA_PATH)
            pools = self._weekly_pools(payload)
            if not any(pools.values()):
                raise ValueError("Antigravity 未返回可识别的周配额")

            now = int(time.time())
            history = self._load_history()
            snapshot = {"timestamp": now}
            for key, bucket in pools.items():
                if bucket:
                    snapshot[key] = bucket["remaining_percent"]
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
                "gemini": self._pool_result(pools["gemini"], history, "gemini", now),
                "claude_gpt": self._pool_result(pools["claude_gpt"], history, "claude_gpt", now),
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
    def _weekly_pools(payload):
        groups = (payload.get("response") or {}).get("groups") or []
        result = {"gemini": None, "claude_gpt": None}
        for group in groups:
            for bucket in group.get("buckets") or []:
                bucket_id = str(bucket.get("bucketId") or "")
                target = (
                    "gemini" if bucket_id == "gemini-weekly"
                    else "claude_gpt" if bucket_id == "3p-weekly"
                    else None
                )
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
                    }
        return result

    @staticmethod
    def _timestamp(value):
        if value is None or value == "":
            return None
        if isinstance(value, (int, float)):
            return int(value)
        from datetime import datetime

        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return int(parsed.timestamp())

    def _pool_result(self, pool, history, key, now):
        if not pool:
            return None
        start = now - _WEEK_SECONDS
        points = [
            (max(0.0, min(1.0, (int(item["timestamp"]) - start) / _WEEK_SECONDS)),
             float(item[key]))
            for item in history
            if key in item and start <= int(item.get("timestamp", 0)) <= now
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
                    for key in ("gemini", "claude_gpt"):
                        percent = point.get(key)
                        if type(percent) in (int, float) and 0 <= percent <= 100:
                            clean[key] = percent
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
        pools = {
            "gemini": ({"remaining_percent": latest["gemini"], "reset_at": None}
                       if "gemini" in latest else None),
            "claude_gpt": ({"remaining_percent": latest["claude_gpt"], "reset_at": None}
                           if "claude_gpt" in latest else None),
        }
        return {
            "success": any(pools.values()),
            "source": "本地缓存",
            "updated_at": timestamp,
            "gemini": self._pool_result(pools["gemini"], history, "gemini", int(time.time())),
            "claude_gpt": self._pool_result(pools["claude_gpt"], history, "claude_gpt", int(time.time())),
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
