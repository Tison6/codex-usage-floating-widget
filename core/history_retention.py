"""Persisted, cancellable daily maintenance independent of data collection."""

import copy
import threading
import time

from PyQt5.QtCore import QObject, QTimer, pyqtSignal, pyqtSlot

from core.history_storage import StorageError


RETENTION_SOURCES = (
    ("metrics", "AIHub 指标", 30),
    ("queries", "AIHub 查询记录", 30),
    ("gpu", "服务器占用明细", 30),
    ("gpu_summary", "服务器小时汇总", 180),
    ("iq_auto", "自动 IQ 图片与原始回答", 30),
    ("iq_manual", "手动 IQ 图片与原始回答", 90),
)


def retention_policy(config):
    saved = config.get("history_retention", {})
    saved = saved if isinstance(saved, dict) else {}
    policy = {"enabled": saved.get("enabled") is True, "sources": {}}
    sources = saved.get("sources", {})
    sources = sources if isinstance(sources, dict) else {}
    for key, label, default in RETENTION_SOURCES:
        item = sources.get(key, {})
        item = item if isinstance(item, dict) else {}
        days = item.get("days", default)
        days = days if type(days) is int and 1 <= days <= 3650 else default
        policy["sources"][key] = {"enabled": item.get("enabled", True) is True, "days": days}
    return policy


def preview_retention(storage, policy, cancelled, now=None):
    validate_retention_policy(policy)
    now = time.time() if now is None else now
    previews = []
    for key, label, default in RETENTION_SOURCES:
        if cancelled.is_set():
            raise StorageError("操作已取消")
        settings = policy["sources"][key]
        if not settings["enabled"]:
            continue
        path = storage.sources[key][0]
        if not path.is_file():
            previews.append({"key": key, "label": label, "missing": True, "days": settings["days"]})
            continue
        previews.append(storage.preview(key, settings["days"], now, cancelled))
    return previews


def maintain_history(storage, policy, cancelled, now=None):
    """Commit each source separately and report partial completion honestly."""
    if not policy["enabled"]:
        return {"results": [], "errors": [], "cancelled": False}
    validate_retention_policy(policy)
    now = time.time() if now is None else now
    results, errors = [], []
    for key, label, default in RETENTION_SOURCES:
        if cancelled.is_set():
            break
        settings = policy["sources"][key]
        if not settings["enabled"] or not storage.sources[key][0].is_file():
            continue
        try:
            preview = storage.preview(key, settings["days"], now, cancelled)
            if preview["count"]:
                results.append({"key": key, **storage.clean(preview, cancelled)})
        except StorageError as error:
            errors.append({"key": key, "label": label, "message": str(error)})
    return {"results": results, "errors": errors, "cancelled": cancelled.is_set()}


def validate_retention_policy(policy):
    sources = policy["sources"]
    if not any(item["enabled"] for item in sources.values()):
        raise StorageError("请至少选择一种自动维护记录。")
    if (sources["gpu"]["enabled"] and sources["gpu_summary"]["enabled"]
            and sources["gpu_summary"]["days"] < sources["gpu"]["days"]):
        raise StorageError("服务器汇总保留天数应至少覆盖明细保留天数。")


class HistoryRetention(QObject):
    updated = pyqtSignal(dict)
    completed = pyqtSignal(object)

    def __init__(self, config, storage, parent=None):
        super().__init__(parent)
        self.config = config
        self.storage = storage
        self.cancelled = threading.Event()
        self.thread = None
        self.closed = False
        self.last_attempt = 0
        self.policy = retention_policy(config)
        self.status = {"state": "idle" if self.policy["enabled"] else "disabled"}
        self.completed.connect(self._finished)
        self.timer = QTimer(self)
        self.timer.setInterval(60000)
        self.timer.timeout.connect(self.check)
        self.timer.start()
        QTimer.singleShot(15000, self.check)

    def reconfigure(self):
        policy = retention_policy(self.config)
        if policy != self.policy:
            self.cancelled.set()
            self.policy = policy
            self.last_attempt = 0
        if not self.policy["enabled"]:
            self.status = {"state": "disabled"}
            self.updated.emit(self.status)

    def check(self):
        if self.closed or (self.thread is not None and self.thread.is_alive()):
            return
        self.reconfigure()
        if not self.policy["enabled"]:
            return
        now = time.time()
        saved = self.config.get("history_retention_last_run", {})
        saved = saved if isinstance(saved, dict) else {}
        last = saved.get("at", 0) if saved.get("policy") == self.policy else 0
        last = last if type(last) in (int, float) and last <= now else 0
        if now - last < 86400 or now - self.last_attempt < 3600:
            return
        policy = copy.deepcopy(self.policy)
        self.cancelled = threading.Event()
        cancelled = self.cancelled
        self.last_attempt = now
        self.status = {"state": "running", "started": now}
        self.updated.emit(self.status)

        def run():
            try:
                result = maintain_history(self.storage, policy, cancelled, now)
            except StorageError as error:
                result = {"results": [], "errors": [{"message": str(error)}],
                          "cancelled": cancelled.is_set()}
            except Exception:
                result = {"results": [], "errors": [{"message": "历史维护失败，将稍后重试"}],
                          "cancelled": cancelled.is_set()}
            result.update(policy=policy, started=now)
            try:
                self.completed.emit(result)
            except RuntimeError:
                pass

        self.thread = threading.Thread(target=run, name="history-retention", daemon=True)
        self.thread.start()

    @pyqtSlot(object)
    def _finished(self, result):
        if self.closed:
            return
        self.reconfigure()
        if result["policy"] != self.policy:
            return
        self.status = {**result, "state": "cancelled" if result["cancelled"] else
                       "partial" if result["errors"] else "completed"}
        if not result["errors"] and not result["cancelled"]:
            saved = {"at": time.time(), "policy": result["policy"], "results": result["results"]}
            if not self.config.set("history_retention_last_run", saved):
                self.status["state"] = "partial"
                self.status["errors"] = [{"message": "维护已完成，执行时间保存失败，将稍后重试"}]
        self.updated.emit(self.status)

    def stop(self, timeout=3.5):
        self.closed = True
        self.timer.stop()
        self.cancelled.set()
        if self.thread is not None:
            self.thread.join(timeout=timeout)
