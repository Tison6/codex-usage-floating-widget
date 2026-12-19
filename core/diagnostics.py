"""Bounded, credential-redacted application logs and diagnostics."""

import logging
from logging.handlers import RotatingFileHandler
import re
import json
import os
from pathlib import Path
import platform
import tempfile
from datetime import datetime, timedelta, timezone


APPLICATION_LOG_NAME = "widget.log"
LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
DEFAULT_LOG_LEVEL = "INFO"
BEIJING_TIME = timezone(timedelta(hours=8))


def diagnostic_snapshot(storage):
    """Collect an allowlisted report, excluding configuration and log contents."""
    import psutil
    from PyQt5.QtCore import PYQT_VERSION_STR, QT_VERSION_STR

    process = psutil.Process()
    with process.oneshot():
        memory = process.memory_info()
        cpu = process.cpu_times()
        resources = {
            "rss_bytes": memory.rss,
            "cpu_seconds": cpu.user + cpu.system,
            "threads": process.num_threads(),
            "uptime_seconds": max(0, int(datetime.now().timestamp() - process.create_time())),
        }
        if hasattr(process, "num_handles"):
            resources["handles"] = process.num_handles()
        if hasattr(memory, "private"):
            resources["private_bytes"] = memory.private
        if hasattr(process, "io_counters"):
            resources["io_write_bytes"] = process.io_counters().write_bytes
    histories = []
    for source in storage.inspect():
        item = {key: source[key] for key in
                ("key", "exists", "bytes", "count", "first", "last", "numeric", "reusable_bytes", "last_cleanup")
                if key in source}
        for key in ("first", "last", "last_cleanup"):
            value = item.get(key)
            if value is None:
                continue
            try:
                if key == "last_cleanup" or source.get("numeric"):
                    datetime.fromtimestamp(float(value), timezone.utc)
                    item[key] = float(value)
                else:
                    item[key] = datetime.fromisoformat(value).isoformat(sep=" ")
            except (TypeError, ValueError, OverflowError, OSError):
                item[key] = None
        item["read_failed"] = bool(source.get("error"))
        histories.append(item)
    return {
        "schema_version": 1,
        "collected_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "runtime": {"system": platform.system(), "release": platform.release(),
                    "python": platform.python_version(), "qt": QT_VERSION_STR,
                    "pyqt": PYQT_VERSION_STR},
        "resources": resources,
        "history": histories,
    }


def save_diagnostic_report(path, report):
    """Atomically save a generated diagnostic report."""
    destination = Path(path)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=destination.parent,
                                         prefix=".widget-diagnostic-", suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(report, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, destination)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


SECRET_PATTERNS = (
    (re.compile(r"\bsk-[A-Za-z0-9_-]{8,}"), "[REDACTED]"),
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/-]+=*"), r"\1[REDACTED]"),
    (re.compile(r"(?is)([\"']?(?:password|passwd|access_token|refresh_token|api_key|authorization)[\"']?\s*[:=]\s*)([\"'])(.*?)(\2)"), r"\1\2[REDACTED]\4"),
    (re.compile(r"(?i)(\b(?:password|passwd|access_token|refresh_token|api_key|authorization)\s*[:=]\s*)(?![\"'])[^\s&,}]+"), r"\1[REDACTED]"),
    (re.compile(r"(https?://)[^\s/@]+:[^\s/@]+@"), r"\1[REDACTED]@"),
)


def redact(text):
    for pattern, replacement in SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


class RedactedFormatter(logging.Formatter):
    def format(self, record):
        return redact(super().format(record))


class ApplicationLogFormatter(RedactedFormatter):
    def formatTime(self, record, datefmt=None):
        return datetime.fromtimestamp(record.created, BEIJING_TIME).isoformat(
            sep=" ", timespec="milliseconds")


class DiagnosticStreamHandler(logging.StreamHandler):
    def handleError(self, record):
        # Avoid printing the unredacted arguments even when stderr is unavailable.
        pass


class DiagnosticFileHandler(RotatingFileHandler):
    def handleError(self, record):
        # The default handler prints the original message and arguments on write failure.
        fallback = DiagnosticStreamHandler()
        fallback.setFormatter(self.formatter)
        fallback.emit(record)


def _log_handler(path, formatter):
    try:
        handler = DiagnosticFileHandler(path, maxBytes=2 * 1024 * 1024,
                                        backupCount=3, encoding="utf-8")
    except OSError:
        # Diagnostics must not prevent the tray application from starting.
        handler = DiagnosticStreamHandler()
    handler.setFormatter(formatter)
    return handler


def error_logger(path):
    logger = logging.Logger("widget-errors")
    logger.addHandler(_log_handler(path, RedactedFormatter("%(asctime)s %(message)s")))
    return logger


def set_application_log_level(level):
    name = level.strip().upper() if isinstance(level, str) else DEFAULT_LOG_LEVEL
    if name not in LOG_LEVELS:
        name = DEFAULT_LOG_LEVEL
    logging.getLogger("widget").setLevel(name)
    return name


def configure_application_log(path):
    logger = logging.getLogger("widget")
    logger.propagate = False
    if not logger.handlers:
        formatter = ApplicationLogFormatter("%(asctime)s %(levelname)s [%(name)s] %(message)s")
        logger.addHandler(_log_handler(path, formatter))
    set_application_log_level(DEFAULT_LOG_LEVEL)
    return logger


def monitor_runtime(app, widget, path):
    """Record process and window liveness without configuration or account data."""
    import psutil
    from PyQt5.QtCore import QTimer

    logger = error_logger(path)
    process = psutil.Process()
    timer = QTimer(app)
    timer.setInterval(60000)

    def record(event):
        try:
            with process.oneshot():
                memory = process.memory_info()
                cpu = process.cpu_times()
                logger.info(
                    "event=%s pid=%s rss_mb=%.1f threads=%s visible=%s minimized=%s user_hidden=%s closing=%s "
                    "private_bytes=%s cpu_seconds=%.3f handles=%s io_write_bytes=%s "
                    "logical_size=%sx%s dpr=%.3f requested_scale=%s expanded_scale=%s mini_scale=%s",
                    event, process.pid, memory.rss / (1024 * 1024),
                    process.num_threads(), widget.isVisible(), widget.isMinimized(),
                    bool(getattr(widget, "_user_hidden", False)),
                    bool(getattr(widget, "_closing", False)),
                    getattr(memory, "private", None), cpu.user + cpu.system,
                    process.num_handles() if hasattr(process, "num_handles") else None,
                    process.io_counters().write_bytes if hasattr(process, "io_counters") else None,
                    widget.width(), widget.height(), widget.devicePixelRatioF(),
                    getattr(widget, "requested_scale", None),
                    getattr(widget, "widget_scale", None), getattr(widget, "mini_scale", None),
                )
        except (psutil.Error, RuntimeError, OSError):
            logger.exception("Runtime snapshot failed pid=%s", process.pid)

    def stop():
        timer.stop()
        record("shutdown")
        for handler in logger.handlers[:]:
            handler.close()
            logger.removeHandler(handler)

    timer.timeout.connect(lambda: record("heartbeat"))
    app.aboutToQuit.connect(stop)
    record("startup")
    timer.start()
    return timer
