"""Non-blocking controls and status for AIHub automation."""

import copy
import json
import sqlite3
from datetime import datetime
from html import escape
from pathlib import Path
import threading
import time

from PyQt5.QtCore import QByteArray, QObject, QRectF, QTimer, QUrl, Qt, pyqtSignal, pyqtSlot
from PyQt5.QtGui import QColor, QImage, QPainter, QTextDocument, QTextImageFormat
from PyQt5.QtSvg import QSvgRenderer
from PyQt5.QtWidgets import (
    QApplication, QCheckBox, QColorDialog, QComboBox, QDialog, QDoubleSpinBox, QFormLayout, QHBoxLayout,
    QLabel, QLineEdit, QPushButton, QScrollArea, QSizePolicy, QSpinBox,
    QTextEdit, QVBoxLayout, QWidget,
)

from core.aihub_automation import (
    DEFAULTS, AccountAPI, AutomationEngine, AutomationError, AutomationStore, CCUsageSource,
    COVERAGE_HOURS, configured_key_status, options, scope_for,
)
from core.aihub_client import provider_rank_key, ranking_settings
from core.aihub_quality import EXPECTED, LEGACY_EXPECTED, TASKS
from core.aihub_alerts import (
    ALERT_KINDS, DEFAULT_ALERT_COLORS, acknowledge_alerts, alert_scope, colors_for,
    iq_role_colors, iq_role_states, pending_alerts, track_alerts,
)
from core.credential_store import read_password, save_password
from ui.styles import SCROLL_AREA_STYLE
from ui.aihub_model_selector import (
    ReferenceModelCombo, allowed_probe_models, is_allowed_probe_model,
)
from ui.aihub_probe_settings import ProbeSettingsDialog
from ui.display_geometry import DialogDisplayFit
from ui.iq_image_viewer import DrawingPreview
from ui.iq_scores import (fingerprint_html, RESULT_COLOR_ROLE, ResultComboBox, ResultDelegate, comparison_text,
                          presentation_status, record_status, record_version, routing_html, score_html, scores_html,
                          stored_drawing, threshold_text)
from ui.aihub_probe_controls import ManualProbeControls, ProbeQueueView
from core.iq_history_review import preview_record, review_history


AUTOMATION_MODE_LABELS = {
    "disabled": "关闭检测", "patrol": "巡查模式", "observe": "观察模式",
    "automatic": "正式切换", "off": "关闭检测",
}
CANDIDATE_POOL_LABELS = {
    "displayed": "当前显示池", "featured": "精选池", "top10_featured": "前10 + 精选",
}


def history_object(value):
    try:
        result = json.loads(value or "{}")
    except (ValueError, TypeError):
        return None
    return result if isinstance(result, dict) else None


def visual_record(record):
    expected = history_object(record.get("expected")) or {}
    return expected.get("suite") in (EXPECTED["suite"], LEGACY_EXPECTED["suite"])


def schedule_description(settings):
    return (
        f"当前设置 · 近 10 分钟达到 {settings['high_frequency_count']} 次为高频，每 {settings['high_interval_minutes']} 分钟测指纹，"
        f"主组每 {settings.get('high_image_minutes', 10)} 分钟测一道大题；"
        f"普通主组每 {settings['normal_interval_minutes']} 分钟测指纹，低频主组每 {settings['low_interval_minutes']} 分钟测指纹。"
        "一次明确指纹不匹配即判定降智，缺失样本最多补采一轮。任一大题明确失败即判定降智，执行出错可纠错一次，评分异常最多重新评分两次。"
        f"自动监测周期按高频／普通／低频设置为 {settings.get('high_monitor_seconds', 5)} / "
        f"{settings.get('normal_monitor_seconds', 5)} / {settings.get('low_monitor_seconds', 30)} 秒。"
        f"至少 5 次且少于 {settings['high_frequency_count']} 次为普通；少于 5 次为低频。"
        "空闲 30 分钟且无在途请求暂停检测。巡查模式使用可设置的独立结果有效期，默认 30 分钟。\n"
        f"默认值 · 高频 {DEFAULTS['high_frequency_count']} 次 / {DEFAULTS['high_interval_minutes']} 分钟；"
        f"普通阈值 5 次 / {DEFAULTS['normal_interval_minutes']} 分钟；低频 {DEFAULTS['low_interval_minutes']} 分钟；空闲 30 分钟。\n"
        + switch_description(settings) + "\n" + budget_description(settings))


def switch_description(settings):
    return (
        f"常规主 key 切组冷却 {settings['cooldown_minutes']} 分钟（默认 {DEFAULTS['cooldown_minutes']} 分钟），"
        f"最低费用改善 {settings['min_improvement_percent']}%（默认 {DEFAULTS['min_improvement_percent']}%），按同模型 1h 每百万输入 Token 校正后真实价格计算。指纹和图片分别按到期时间检测。"
        "主组降智、无法判断且缺少有效通过图片，或 CC Switch 检出持续或突发故障时，优先切换有效备用组，跳过冷却和费用门槛。"
        "主 key 切组会核对服务器回读结果。独立测试 key 的同轮候选扫描连续进行。")


def budget_description(settings):
    rounds = f"{settings['daily_test_limit']} 轮" if settings['daily_test_limit'] else "不限"
    budget = f"{settings['daily_budget_usd']:.3f} 美元" if settings['daily_budget_usd'] else "不限"
    return (
        f"当前每日检测上限 {rounds}（默认 {DEFAULTS['daily_test_limit']} 轮），"
        f"估算预算 {budget}（默认 {DEFAULTS['daily_budget_usd']:.3f} 美元）；"
        f"每次请求估算 {settings['test_reserve_usd']:.3f} 美元（默认 {DEFAULTS['test_reserve_usd']:.3f} 美元）。"
        "次数和预算上限设为 0 表示不限。")


def manual_detection_issue(config):
    settings = options(config)
    if not str(settings["key_id"] or "").strip():
        return "请先选择测试 key"
    if not str(settings["cc_provider_id"] or "").strip():
        return "请先选择 CC Switch 调用配置"
    if not str(settings["model"] or "").strip():
        return "请先配置 IQ 检测模型"
    if not str(config.get("aihub_email", "") or "").strip():
        return "请先配置 AIHub 账号"
    return ""


class BackgroundTask(QObject):
    completed = pyqtSignal(object, str)

    def __init__(self, work, parent=None):
        super().__init__(parent)
        self.work = work
        self._worker_thread = None

    def start(self):
        def run():
            result, error = None, ""
            try:
                result = self.work()
            except Exception as exception:
                error = str(exception) if isinstance(exception, AutomationError) else "操作失败，请检查网络或本机配置"
            try:
                self.completed.emit(result, error)
            except RuntimeError:
                pass
        self._worker_thread = threading.Thread(target=run, name="aihub-automation", daemon=True)
        self._worker_thread.start()


class AutomationController(QObject):
    updated = pyqtSignal(dict)
    progress = pyqtSignal(dict)
    manual_detection_finished = pyqtSignal(object, str)
    manual_tests_updated = pyqtSignal()
    provider_tests_updated = pyqtSignal(dict)
    configuration_changed = pyqtSignal()
    alerts_changed = pyqtSignal()
    keys_updated = pyqtSignal(dict, str)
    main_switch_finished = pyqtSignal(object, str)
    review_progress = pyqtSignal(dict)

    def __init__(self, config, aihub_client, parent=None):
        super().__init__(parent)
        self.config = config
        self.client = aihub_client
        self._settings_snapshot = self._settings_identity()
        self.provider_tests = {}
        self._provider_records = {}
        self._provider_expiry = QTimer(self)
        self._provider_expiry.setSingleShot(True)
        self._provider_expiry.setTimerType(Qt.PreciseTimer)
        self._provider_expiry.timeout.connect(self._publish_provider_tests)
        self._provider_tests_scope = None
        self._provider_tests_task = None
        self._provider_tests_pending = False
        self.store = AutomationStore(Path(config.config_path).parent / "data" / "aihub_automation.sqlite3")
        self.store.recover_interrupted()
        self.store.repair_visual_results()
        self.engine = AutomationEngine(self.store)
        self.status = {**configured_key_status(config), "iq": "unknown"}
        self.status["message"] = ("等待读取自动检测状态" if self.status["mode"] != "disabled"
                                  else "请在设置中配置 AIHub 自动检测")
        self._alert_states = copy.deepcopy(config.get("aihub_alert_history", {}))
        self.updated.connect(self._track_alerts)
        self.task = None
        self.management_task = None
        self.review_task = None
        self._usage_health_task = None
        self._usage_health_cancel = threading.Event()
        self._usage_health_error_at = None
        self._usage_health_scope = None
        self._usage_health_last_switch = None
        self._queue_resume_pending = False
        self._auto_queue_pending = False
        self._queue_resume_generation = 0
        self._stopped = False
        self._configuration_revision = 0
        self._main_switch_revision = 0
        self._review_revision = None
        self._pending_key_refresh = False
        self.review_progress.connect(self._review_progress)
        self._management_role = None
        self.main_switch_target = None
        self.key_state = {}
        self._manual_task = False
        self.manual_group_id = None
        self.manual_probe_items = None
        self.manual_probe_model = ""
        self._manual_queue = []
        self._manual_waiting = threading.Event()
        self._auto_pending = False
        self._resume_review = None
        self.cancellation = threading.Event()
        self.progress.connect(self._progress)
        self.timer = QTimer(self)
        self.timer.setInterval(30000)
        self.timer.timeout.connect(self.tick)
        self.timer.start()
        self.usage_health_timer = QTimer(self)
        self.usage_health_timer.setInterval(5000)
        self.usage_health_timer.timeout.connect(self._check_usage_health)
        self.usage_health_timer.start()
        self.startup_timer = QTimer(self)
        self.startup_timer.setSingleShot(True)
        self.startup_timer.timeout.connect(self.tick)
        self.startup_timer.start(1500)
        self.manual_tests_updated.connect(self.refresh_provider_tests)
        self.configuration_changed.connect(self._refresh_provider_tests_scope)
        self.refresh_provider_tests()

    def _current_provider_tests_scope(self):
        settings = options(self.config)
        return (scope_for(settings, self.config.get("aihub_email", "")),
                settings["fingerprint_model"] or settings["model"])

    def _refresh_provider_tests_scope(self):
        if self._current_provider_tests_scope() != self._provider_tests_scope:
            self.refresh_provider_tests()
        else:
            self._publish_provider_tests()

    def refresh_provider_tests(self):
        scope = self._current_provider_tests_scope()
        if not self._provider_tests_scope or scope[0] != self._provider_tests_scope[0]:
            self._provider_expiry.stop()
            self._provider_records = {}
            self.provider_tests = {}
            self.provider_tests_updated.emit(self.provider_tests)
        self._provider_tests_scope = scope
        self._publish_provider_tests()
        if self._provider_tests_task is not None:
            self._provider_tests_pending = True
            return
        task = BackgroundTask(lambda: self.store.latest_provider_tests(*scope), self)
        task.scope = scope
        self._provider_tests_task = task
        task.completed.connect(self._provider_tests_loaded)
        task.start()

    def _provider_tests_loaded(self, records, error):
        task, self._provider_tests_task = self._provider_tests_task, None
        if task.scope == self._current_provider_tests_scope() and not error:
            self._provider_records = records
            self._publish_provider_tests()
        task.deleteLater()
        if self._provider_tests_pending:
            self._provider_tests_pending = False
            self.refresh_provider_tests()

    def _publish_provider_tests(self):
        """Show the last verdict and track coverage age separately from routing validity."""
        if self._stopped or self._provider_tests_scope != self._current_provider_tests_scope():
            return
        settings = options(self.config)
        now = time.time()
        next_expiry = None
        visible = {}
        for group_id, row in self._provider_records.items():
            finished = row.get("finished") or 0
            expires = finished + COVERAGE_HOURS * 3600
            result = None
            if not row.get("payload_archived_at") and 0 < finished <= now:
                result = presentation_status(row, settings["score_threshold"], settings["map_score_threshold"])
                if now < expires:
                    next_expiry = expires if next_expiry is None else min(next_expiry, expires)
            visible[group_id] = {**row, "grid_status": result,
                                 "coverage_due": bool(result and now >= expires)}
        self._provider_expiry.stop()
        if next_expiry is not None:
            self._provider_expiry.start(max(1, int((next_expiry - now) * 1000)))
        if visible != self.provider_tests:
            self.provider_tests = visible
            self.provider_tests_updated.emit(visible)

    def alert_scope(self):
        return alert_scope(options(self.config), self.config.get("aihub_email", ""))

    def alert_state(self):
        return self._alert_states.get(self.alert_scope(), {})

    def _save_alert_state(self, scope, state):
        return self.config.set("aihub_alert_history", {
            **self.config.get("aihub_alert_history", {}), scope: state})

    def _track_alerts(self, status):
        scope = self.alert_scope()
        state = track_alerts(self._alert_states.get(scope, {}), status, time.time())
        self._alert_states[scope] = state
        persisted = self.config.get("aihub_alert_history", {}).get(scope, {})
        history = {key: value for key, value in state.items() if key != "active_degradation"}
        if history != persisted and not self._save_alert_state(scope, history):
            status["alert_error"] = "提醒保存失败，下次刷新重试"
        else:
            status.pop("alert_error", None)

    def acknowledge_alerts(self, scope, identities):
        state = acknowledge_alerts(self._alert_states.get(scope, {}), identities)
        history = {key: value for key, value in state.items() if key != "active_degradation"}
        if not self._save_alert_state(scope, history):
            return False
        self._alert_states[scope] = state
        self.alerts_changed.emit()
        self.updated.emit(self.status)
        return True

    def busy(self):
        return self.task is not None or self.management_task is not None or self.review_task is not None

    def manual_position(self, group_id):
        """Zero is active, positive positions count only pending manual requests."""
        if self._manual_task and str(self.manual_group_id) == str(group_id):
            return 0
        for position, request in enumerate(self._manual_queue, 1):
            if str(request["group_id"]) == str(group_id):
                return position
        return None

    def _manual_request_exists(self, group_id, probe_items, probe_model):
        items = list(probe_items) if isinstance(probe_items, (list, tuple)) else None
        model = str(probe_model or "").strip()
        if (self._manual_task and str(self.manual_group_id) == str(group_id)
                and self.manual_probe_items == items and self.manual_probe_model == model):
            return True
        return any(str(request["group_id"]) == str(group_id)
                   and request["probe_items"] == items and request["probe_model"] == model
                   for request in self._manual_queue)

    def _read_snapshot(self, config, reference_model=None):
        live = copy.deepcopy(self.client.cached_data or {})
        if reference_model is None:
            reference_model = (options(config).get("reference_model") or "").strip()
        if (live.get("reference_model") or "") != reference_model:
            live = {}
        excluded = set(self.client.get_excluded_providers())
        live["excluded_codes"] = list(excluded)
        live["monitored_providers"] = [row for row in live.get("monitored_providers", [])
                                       if row.get("code") not in excluded]
        ranking = ranking_settings(self.config)
        live["monitored_providers"].sort(key=lambda row: provider_rank_key(row, ranking))
        pool_settings = options(self.config)
        get_featured = getattr(self.client, "get_featured_providers", None)
        featured = get_featured() if callable(get_featured) else pool_settings["featured_providers"]
        if not isinstance(featured, (list, tuple, set)):
            featured = pool_settings["featured_providers"]
        featured = set(featured)
        get_pool = getattr(self.client, "get_candidate_pool", None)
        pool = get_pool() if callable(get_pool) else pool_settings["candidate_pool"]
        model = options(config)["model"]
        eligible = [row for row in live["monitored_providers"]
                    if row.get("published_models") is None or model in row["published_models"]]
        live["featured_codes"] = sorted(featured)
        live["candidate_pool"] = pool
        top_codes = {row.get("code") for row in eligible[:10]}
        live["candidate_providers"] = [
            row for row in eligible
            if (pool == "displayed" or row.get("code") in featured
                or (pool == "top10_featured" and row.get("code") in top_codes))]
        config.update(aihub_candidate_pool=pool, aihub_featured_providers=live["featured_codes"][:])
        return live

    def _publish_manual_queue(self):
        rows = []
        for position, request in enumerate(self._manual_queue, 1):
            group_id = request["group_id"]
            group = (self.status.get("group_names") or {}).get(str(group_id), str(group_id or "当前分组"))
            rows.append({
                "group": group, "group_id": group_id,
                "items": list(request["probe_items"] or []),
                "model": request["probe_model"] or options(self.config)["model"],
                "reason": "手动优先排队", "state": f"第 {position} 位",
            })
        rows.extend(
            row for row in self.status.get("probe_queue", [])
            if isinstance(row, dict) and row.get("reason") != "手动优先排队"
        )
        self.status["probe_queue"] = rows
        self.updated.emit(self.status)

    def tick(self, manual=False, manual_group_id=None, probe_items=None, probe_model=None):
        if self._stopped:
            return False
        if manual and self._manual_request_exists(manual_group_id, probe_items, probe_model):
            return True
        if self.busy():
            if manual:
                scope, _ = self._current_provider_tests_scope()
                self._manual_queue.append({
                    "scope": scope, "group_id": manual_group_id,
                    "probe_items": list(probe_items) if isinstance(probe_items, (list, tuple)) else None,
                    "probe_model": str(probe_model or "").strip(),
                })
                self._manual_waiting.set()
                if self.task is not None and not self._manual_task:
                    self._auto_pending = True
                self._publish_manual_queue()
            else:
                self._auto_pending = True
            return True
        return self._start_detection(manual, manual_group_id, probe_items, probe_model)

    def _dispatch(self):
        if self._stopped or self.busy():
            return
        while self._manual_queue:
            request = self._manual_queue.pop(0)
            if not self._manual_queue:
                self._manual_waiting.clear()
            self._publish_manual_queue()
            if request["scope"] != self._current_provider_tests_scope()[0]:
                self.manual_detection_finished.emit(
                    request["group_id"], "账号或测试密钥已更换，请重新指定检测目标")
                continue
            self._start_detection(
                True, request["group_id"], request["probe_items"], request["probe_model"])
            return
        if self._resume_review is not None:
            self.start_history_review()
        elif self._pending_key_refresh and self.timer.isActive():
            self._pending_key_refresh = False
            self.manage_keys()
        elif self._auto_queue_pending:
            if not self._queue_resume_pending:
                self._queue_resume_pending = True
                self._queue_resume_generation += 1
                generation = self._queue_resume_generation

                def resume_queue():
                    if (generation != self._queue_resume_generation or self._stopped
                            or not self._queue_resume_pending):
                        return
                    self._queue_resume_pending = False
                    if self.busy():
                        return
                    self._auto_queue_pending = False
                    self.tick()

                QTimer.singleShot(1000, resume_queue)
        elif self._auto_pending:
            self._auto_pending = False
            self.tick()

    def _start_detection(self, manual, manual_group_id, probe_items=None, probe_model=None):
        enabled = options(self.config)["enabled"]
        if not enabled and not manual and self.status.get("routing") == "已关闭":
            return False
        self.cancellation = threading.Event()
        cancellation = self.cancellation
        revision = self._configuration_revision
        switch_revision = self._main_switch_revision
        config = copy.deepcopy(self.config.config)
        if manual:
            config.setdefault("aihub_automation", {}).update(
                enabled=True, quality_enabled=True, mode="observe", auto_switch=False)
            enabled = True
        reference_model = (options(config).get("reference_model") or "").strip()
        read_snapshot = lambda: self._read_snapshot(config, reference_model)

        def publish(status):
            if not cancellation.is_set():
                self.progress.emit({**copy.deepcopy(status), "configuration_revision": revision,
                                    "main_switch_revision": switch_revision})

        task = BackgroundTask(lambda: self.engine.tick(
            config, read_snapshot() if enabled else {}, cancellation.is_set, manual=manual,
            progress=publish, snapshot_reader=read_snapshot, manual_group_id=manual_group_id,
            probe_items=probe_items, probe_model=probe_model,
            superseded=lambda: revision != self._configuration_revision or (self._stopped and not manual),
            manual_waiting=self._manual_waiting.is_set,
            manual_current=manual and manual_group_id is None), self)
        self.task = task
        task.configuration_revision = revision
        task.main_switch_revision = switch_revision
        self._manual_task = manual
        self.manual_group_id = manual_group_id if manual else None
        self.manual_probe_items = (list(probe_items)
                                   if manual and isinstance(probe_items, (list, tuple)) else None)
        self.manual_probe_model = str(probe_model or "").strip() if manual else ""
        task.completed.connect(self._finished)
        task.start()
        if manual:
            self.status = {**self.status, "message": "正在检测，请稍候"}
        self.updated.emit(self.status)
        return True

    def _check_usage_health(self):
        if (self._stopped or self._usage_health_task is not None
                or self.management_task is not None or self.review_task is not None):
            return
        settings = options(self.config)
        if settings["mode"] not in ("observe", "automatic"):
            return
        provider_id = str(settings.get("cc_provider_id") or "").strip()
        app_type = str(settings.get("cc_app_type") or "").strip()
        health = getattr(self.engine.usage, "health", None)
        if not provider_id or not app_type or not callable(health):
            return

        revision = self._configuration_revision
        identity = self._settings_identity()
        scope = scope_for(settings, self.config.get("aihub_email", ""))
        config = copy.deepcopy(self.config.config)
        self._usage_health_cancel = threading.Event()
        cancellation = self._usage_health_cancel

        emergency_check = getattr(self.engine, "emergency_check", None)

        def check():
            if cancellation.is_set() or self._stopped or revision != self._configuration_revision:
                return None
            main_last_switch = self.store.state(scope).get("main_last_switch", 0)

            def cancelled():
                if cancellation.is_set() or self._stopped or revision != self._configuration_revision:
                    return True
                try:
                    current_scope = scope_for(options(self.config), self.config.get("aihub_email", ""))
                    return (current_scope != scope
                            or self.store.state(scope).get("main_last_switch", 0) != main_last_switch)
                except (sqlite3.Error, OSError, TypeError, ValueError):
                    return True

            usage_health = health(provider_id, app_type, main_last_switch, time.time())
            emergency_status = None
            if (isinstance(usage_health, dict) and usage_health.get("unstable") is True
                    and callable(emergency_check) and not cancelled()):
                snapshot = self._read_snapshot(config)
                if not cancelled():
                    emergency_status = emergency_check(config, snapshot, cancelled)
            return {"health": usage_health, "emergency_status": emergency_status,
                    "main_last_switch": main_last_switch}

        task = BackgroundTask(check, self)
        task.configuration_revision = revision
        task.settings_identity = identity
        task.provider_id = provider_id
        task.app_type = app_type
        task.scope = scope
        task.cancel_event = cancellation
        self._usage_health_task = task
        task.completed.connect(self._usage_health_finished)
        task.start()

    def _set_usage_monitor_interval(self, health, now):
        from core.aihub_usage import monitor_interval

        settings = options(self.config)
        previous_error = self._usage_health_error_at
        base_interval = monitor_interval(
            health, bool(health.get("count_60s")),
            previous_error, now)
        if base_interval == 2:
            self.usage_health_timer.setInterval(2000)
            if previous_error is not None and now - previous_error > 30:
                self._usage_health_error_at = None
            return
        calls = self.status.get("calls_10m", 0)
        band = ("high" if calls >= settings["high_frequency_count"]
                else "normal" if calls >= 5 else "low")
        configured = (self.config.get("aihub_automation", {}) or {}).get(
            f"{band}_monitor_seconds")
        try:
            interval = int(configured)
        except (TypeError, ValueError, OverflowError):
            interval = base_interval
        try:
            interval = max(1, min(300, int(interval)))
        except (TypeError, ValueError, OverflowError):
            interval = base_interval
        self.usage_health_timer.setInterval(interval * 1000)
        if previous_error is not None and now - previous_error > 30:
            self._usage_health_error_at = None

    def _usage_health_finished(self, result, error):
        task = self._usage_health_task
        self._usage_health_task = None
        if task is None:
            return

        settings = options(self.config)
        current_context = (
            not self._stopped
            and task.configuration_revision == self._configuration_revision
            and task.settings_identity == self._settings_identity()
            and not self._usage_health_cancel.is_set()
            and settings["mode"] in ("observe", "automatic")
            and str(settings.get("cc_provider_id") or "").strip() == task.provider_id
            and str(settings.get("cc_app_type") or "").strip() == task.app_type
        )
        if current_context:
            now = time.time()
            if error or not isinstance(result, dict):
                self._usage_health_error_at = now
                try:
                    self._set_usage_monitor_interval({}, now)
                except (TypeError, ValueError, AttributeError):
                    pass
            else:
                usage_health = result.get("health") or {}
                try:
                    failed_streak = max(0, int(usage_health.get("failed_streak", 0)))
                except (AttributeError, TypeError, ValueError, OverflowError):
                    failed_streak = 0
                self._usage_health_error_at = now if failed_streak > 0 else None
                try:
                    self._set_usage_monitor_interval(usage_health, now)
                except (TypeError, ValueError, AttributeError):
                    self.usage_health_timer.setInterval(5000)
                emergency_status = result.get("emergency_status")
                if (isinstance(emergency_status, dict)
                        and not task.cancel_event.is_set()
                        and not self._stopped
                        and task.configuration_revision == self._configuration_revision):
                    try:
                        current_switch = self.store.state(task.scope).get("main_last_switch", 0)
                        returned_switch = emergency_status.get("main_last_switch")
                        still_current = returned_switch is not None and current_switch == returned_switch
                    except (sqlite3.Error, OSError, TypeError, ValueError):
                        still_current = False
                    if still_current:
                        if returned_switch != result.get("main_last_switch"):
                            self._main_switch_revision += 1
                        self.status.update(emergency_status)
                        self.updated.emit(self.status)
        task.deleteLater()

    def _progress(self, status):
        if (not self.cancellation.is_set()
                and status.get("configuration_revision", self._configuration_revision) == self._configuration_revision
                and status.get("main_switch_revision", self._main_switch_revision) == self._main_switch_revision):
            status = dict(status)
            if self.task is not None and status.get("scheduled"):
                self.task.scheduled = True
            status.pop("configuration_revision", None)
            status.pop("main_switch_revision", None)
            previous = self.status.get("last_test") or {}
            self.status = self._with_key_bindings(status)
            self.updated.emit(self.status)
            # A patrol may continue for many groups after this one has finished.
            latest = status.get("last_test") or {}
            if latest.get("finished") and (latest.get("id"), latest["finished"]) != (
                    previous.get("id"), previous.get("finished")):
                self.manual_tests_updated.emit()

    def _with_key_bindings(self, status):
        settings = options(self.config)
        # A manual probe uses observe internally. The summary describes the saved configuration.
        merged = {**configured_key_status(self.config), **status,
                  "mode": settings["mode"], "candidate_pool": settings["candidate_pool"]}
        keys = status.get("keys") or self.key_state.get("keys", [])
        for role, key_id in (("main", settings["main_key_id"] or settings["key_id"]),
                             ("test", settings["key_id"])):
            key = next((item for item in keys if str(item["id"]) == str(key_id)), None)
            if key and merged.get(role + "_group") in (None, "", "待读取", "当前分组待读取"):
                merged.update({role + "_key_name": key["name"], role + "_group": key["group"],
                               role + "_group_id": key["group_id"]})
                if role == "test" and merged.get("current_group") in (None, "", "待读取", "当前分组待读取"):
                    merged.update(current_group=key["group"], group_id=key["group_id"])
        return merged

    def _finished(self, result, error):
        task, self.task = self.task, None
        manual_group_id = self.manual_group_id
        self.manual_group_id = None
        self._manual_task = False
        self.manual_probe_items = None
        self.manual_probe_model = ""
        cancelled = (self.cancellation.is_set()
                     or getattr(task, "configuration_revision", self._configuration_revision) != self._configuration_revision
                     or getattr(task, "main_switch_revision", self._main_switch_revision) != self._main_switch_revision)
        if not cancelled:
            if isinstance(result, dict) and result.get("continue_queue"):
                self._auto_queue_pending = True
            self.status = self._with_key_bindings(
                result or {"iq": "unknown", "message": error or "读取自动检测状态失败"})
        self.updated.emit(self.status)
        if manual_group_id is not None:
            message = "设置已更新，请在原配置的检测记录查看结果" if cancelled else self.status.get("message", "")
            self.manual_detection_finished.emit(manual_group_id, message)
        self.manual_tests_updated.emit()
        if task:
            task.deleteLater()
        self._dispatch()

    def _settings_identity(self):
        settings = options(self.config)
        email = self.config.get("aihub_email", "")
        password = read_password(settings["base_url"], email) or self.config.get("aihub_password", "")
        return copy.deepcopy(settings), email, password

    def reconfigure_if_changed(self):
        if self._settings_identity() != self._settings_snapshot:
            self.reconfigure()

    def reconfigure(self):
        self._settings_snapshot = self._settings_identity()
        self._configuration_revision += 1
        self._usage_health_cancel.set()
        self._queue_resume_generation += 1
        self._queue_resume_pending = False
        self._auto_queue_pending = False
        if self.task is None and self.review_task is None:
            self.cancellation.set()
        self._resume_review = None
        self.key_state = {}
        self.client.access_token = None
        self.client.token_expiry = 0
        for state in self._alert_states.values():
            state.pop("active_degradation", None)
        message = "设置已更新，当前检测完成后生效" if self.busy() else "设置已更新，等待检测"
        self.status = {**configured_key_status(self.config), "iq": "unknown", "message": message}
        self.updated.emit(self.status)
        self.configuration_changed.emit()
        if self.busy():
            self._auto_pending = True
        else:
            self.tick()

    def manage_keys(self, role=None, group_id=None):
        # Once the scheduler has bound its account, main switches can use its
        # route lock without stopping the independent test key.
        concurrent = (role == "main" and getattr(self.task, "scheduled", False)
                      and self.task.configuration_revision == self._configuration_revision)
        if (self._stopped or self.management_task is not None
                or self.review_task is not None or (self.task is not None and not concurrent)):
            if role is None:
                self._pending_key_refresh = True
            message = "当前任务结束后会刷新分组" if role is None else "当前操作尚未结束，请稍后重试"
            self.keys_updated.emit({}, message)
            if role == "main":
                self.main_switch_finished.emit(group_id, message)
            return
        config = copy.deepcopy(self.config.config)
        if not concurrent:
            self.cancellation = threading.Event()
        self._management_role = role
        if role == "main":
            self.main_switch_target = group_id
            self._usage_health_cancel.set()
        revision = self._configuration_revision
        cancellation = self.cancellation
        def cancelled():
            return cancellation.is_set() or revision != self._configuration_revision
        work = (lambda: self.engine.manual_switch(config, role, group_id, cancelled)) if role else (
            lambda: self.engine.key_choices(config))
        self.management_task = BackgroundTask(work, self)
        self.management_task.configuration_revision = revision
        self.management_task.completed.connect(self._keys_finished)
        self.management_task.start()
        self.updated.emit(self.status)

    def _keys_finished(self, result, error):
        task, self.management_task = self.management_task, None
        target, self.main_switch_target = self.main_switch_target, None
        stale = (self.cancellation.is_set() or getattr(task, "configuration_revision", self._configuration_revision)
                 != self._configuration_revision)
        if not stale:
            if result:
                self.key_state = result
                self.status["keys"] = result["keys"]
                settings = options(self.config)
                for role, key_id in (("main", settings["main_key_id"] or settings["key_id"]),
                                     ("test", settings["key_id"])):
                    key = next((key for key in result["keys"] if key["id"] == str(key_id)), None)
                    if key:
                        self.status.update({role + "_key_name": key["name"], role + "_group": key["group"],
                                            role + "_group_id": key["group_id"]})
                        if role == "test":
                            if str(self.status.get("group_id")) != str(key["group_id"]):
                                self.status.update(iq="unknown", last_test=None, next_test=None)
                            self.status.update(current_group=key["group"], group_id=key["group_id"])
                scope = scope_for(settings, self.config.get("aihub_email", ""))
                self.status["scope"] = scope
                try:
                    _, switches = self.store.history(scope, 0, 1, summary=True)
                    self.status["recent_switch"] = switches[0] if switches else None
                    self.status["group_names"] = self.store.group_names(scope)
                    self.status.pop("history_error", None)
                except (sqlite3.Error, OSError):
                    self.status.update(recent_switch=None, group_names={},
                                       history_error="切组历史暂不可读取，请稍后刷新")
                if self._management_role:
                    self.status["message"] = "手动切组已读取确认"
                    if self._management_role == "main":
                        self._main_switch_revision += 1
                        for field in ("main_health", "main_health_group_id", "main_health_test_id", "standby_group"):
                            self.status.pop(field, None)
                        if self.task is not None:
                            self._auto_pending = True
                        self.status["main_message"] = "手动切组已确认，自动切组冷却中"
            self.keys_updated.emit(result or {}, error)
            self.updated.emit(self.status)
        self._management_role = None
        if target is not None:
            if stale:
                error = "配置已变化，请刷新核对主分组"
            elif not error and (not result or str(self.status.get("main_group_id")) != str(target)):
                error = "未确认主分组，请刷新核对"
            self.main_switch_finished.emit(target, error)
        if task:
            task.deleteLater()
        self._dispatch()

    def start_history_review(self):
        if self._stopped or self.busy():
            return
        remaining, self._resume_review = self._resume_review, None
        self.cancellation = threading.Event()
        cancellation = self.cancellation
        config = copy.deepcopy(self.config.config)
        self._review_revision = self._configuration_revision
        revision = self._review_revision

        def publish(summary):
            if not cancellation.is_set():
                self.review_progress.emit({**summary, "configuration_revision": revision})

        def pause_before_next():
            return (self._manual_waiting.is_set() or self._stopped or cancellation.is_set()
                    or revision != self._configuration_revision)

        self.review_task = BackgroundTask(lambda: review_history(
            self.engine, config, progress=publish, test_ids=remaining, pause_requested=pause_before_next), self)
        self.review_task.completed.connect(self._review_finished)
        self.status["review_message"] = "正在读取历史图片"
        self.updated.emit(self.status)
        self.review_task.start()

    def cancel_history_review(self):
        if self.review_task is not None:
            self.cancellation.set()
            self.status["review_message"] = "本条评分保存后停止重评"
            self.updated.emit(self.status)

    def _review_progress(self, summary):
        if (self.review_task is None or self.cancellation.is_set()
                or summary.get("configuration_revision") != self._configuration_revision):
            return
        done = summary["completed"] + summary["skipped"] + summary["failed"]
        self.status["review_message"] = (f"历史重评 {done}/{summary['total']} · 完成 {summary['completed']}"
                                         f" · 跳过 {summary['skipped']} · 失败 {summary['failed']}")
        if not summary.get("reviewing"):
            self._reload_review_history()
        self.updated.emit(self.status)

    def _reload_review_history(self):
        settings = options(self.config)
        scope = scope_for(settings, self.config.get("aihub_email", ""))
        try:
            tests, _ = self.store.history(scope, 100, 0, summary=True, since=time.time() - 1800)
            self.status.update(recent_tests=tests, history_revision=time.time(),
                               budget=self.store.budget(scope, settings, time.time()))
        except (sqlite3.Error, OSError):
            self.status["review_message"] = "评分已保存，列表刷新失败，请稍后重试"
        self.manual_tests_updated.emit()

    def _review_finished(self, result, error):
        task, self.review_task = self.review_task, None
        revision, self._review_revision = self._review_revision, None
        if revision != self._configuration_revision:
            if task:
                task.deleteLater()
            self._dispatch()
            return
        stopped = self.cancellation.is_set()
        summary = result or {}
        if not stopped and summary.get("remaining_ids"):
            self._resume_review = summary["remaining_ids"]
        outcome = "已停止，可继续" if stopped else summary.get("stop_reason") or "重评完成"
        self.status["review_message"] = error or (
            f"{outcome} · 完成 {summary.get('completed', 0)}"
            f" · 跳过 {summary.get('skipped', 0)} · 失败 {summary.get('failed', 0)}")
        self._reload_review_history()
        self.updated.emit(self.status)
        if task:
            task.deleteLater()
        self._dispatch()

    def select_keys(self, main_id, test_id):
        if self.task is not None or self.management_task is not None or self.review_task is not None:
            raise AutomationError("检测或切组正在进行，请完成后再更换 key")
        choices = {key["id"]: key for key in self.key_state.get("keys", [])}
        if str(main_id) not in choices or str(test_id) not in choices:
            raise AutomationError("请刷新并选择主 key 和测试 key")
        previous = copy.deepcopy(self.config.config)
        settings = options(self.config)
        settings.update(main_key_id=str(main_id), main_key_name=choices[str(main_id)]["name"],
                        key_id=str(test_id), key_name=choices[str(test_id)]["name"])
        self.config.set("aihub_automation", settings, auto_save=False)
        if not self.config.save_config():
            self.config.config.clear()
            self.config.config.update(previous)
            raise AutomationError("key 选择保存失败")
        self.reconfigure()

    def _stop_timers(self):
        self._provider_expiry.stop()
        self.timer.stop()
        self.usage_health_timer.stop()
        self.startup_timer.stop()

    def stop(self):
        self._stopped = True
        self._stop_timers()
        self._usage_health_cancel.set()
        self._queue_resume_generation += 1
        self._queue_resume_pending = False
        self._manual_queue.clear()
        self._manual_waiting.clear()
        self.cancellation.set()


def threshold_input(value, hint):
    field = QDoubleSpinBox()
    field.setRange(0, 100)
    field.setDecimals(1)
    field.setSuffix(" 分")
    field.setValue(value)
    field.setToolTip(hint)
    return field


class AutomationSettingsDialog(QDialog):
    saved = pyqtSignal()

    def __init__(self, config, parent=None):
        super().__init__(parent)
        self.config = config
        self.settings = options(config)
        self.loaded_account = None
        self.loaded_keys = []
        self.task = None
        self.setWindowTitle("AIHub 自动切组与质量检测")
        self.resize(970, 550)
        self.setMinimumSize(670, 360)
        self.setStyleSheet("""
            QDialog, QWidget#AutomationBody { background: #161B25; color: #E5E7EB; }
            QLabel, QCheckBox { color: #E5E7EB; }
            QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox {
                color: #E5E7EB; background: #242B38; border: 1px solid #475569;
                border-radius: 4px; padding: 5px;
            }
            QPushButton { color: #E5E7EB; background: #263B59; padding: 7px 12px; border-radius: 4px; }
            QPushButton:disabled { color: #64748B; }
        """)
        layout = QVBoxLayout(self)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setStyleSheet(SCROLL_AREA_STYLE)
        body = QWidget()
        body.setObjectName("AutomationBody")
        body_layout = QVBoxLayout(body)
        columns = QHBoxLayout()
        columns.setSpacing(20)
        form, timing = QFormLayout(), QFormLayout()
        for column in (form, timing):
            column.setHorizontalSpacing(8)
            column.setVerticalSpacing(5)
            column.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
            column.setRowWrapPolicy(QFormLayout.WrapLongRows)
            columns.addLayout(column, 1)
        body_layout.addLayout(columns)
        self.mode = QComboBox()
        for label, value in (("关闭检测", "disabled"), ("巡查模式 · 轮询候选分组", "patrol"),
                             ("观察模式 · 仅给出切换建议", "observe"), ("正式切换", "automatic")):
            self.mode.addItem(label, value)
        self.mode.setCurrentIndex(self.mode.findData(self.settings["mode"]))
        form.addRow("运行模式", self.mode)
        self.candidate_pool = QComboBox()
        for value, label in CANDIDATE_POOL_LABELS.items():
            self.candidate_pool.addItem(label, value)
        pool = config.get("aihub_candidate_pool", "featured")
        if pool not in ("displayed", "featured", "top10_featured"):
            pool = "featured"
        self.candidate_pool.setCurrentIndex(self.candidate_pool.findData(pool))
        self.candidate_pool.setAccessibleName("AIHub 候选选池")
        self.candidate_pool.setToolTip("可选当前显示池、精选池，或当前展示榜前10个分组与全部精选分组的并集。候选顺序沿用展示榜，剔除与执行资格继续生效。")
        form.addRow("选池", self.candidate_pool)
        self.mode.setToolTip("巡查、观察和正式切换会定时运行质量检测并产生 API 费用。关闭检测后不再自动巡检。")
        rule = "达到门槛即达标。双题轮需两题均达标才通过，单题轮只判断本轮题目。"
        self.map_score_threshold = threshold_input(self.settings["map_score_threshold"], "地图默认75分，可调整。" + rule)
        self.score_threshold = threshold_input(self.settings["score_threshold"], "骨架初始建议80分，可调整。" + rule)
        form.addRow("地图通过门槛", self.map_score_threshold)
        form.addRow("骨架通过门槛", self.score_threshold)
        self.site = QComboBox()
        self.site.addItems(["https://aihub.dog", "https://aihub.top"])
        self.site.setCurrentText(self.settings["base_url"])
        form.addRow("网站", self.site)
        self.email = QLineEdit(config.get("aihub_email", ""))
        form.addRow("账号邮箱", self.email)
        self.password = QLineEdit()
        self.password.setEchoMode(QLineEdit.Password)
        self.password.setPlaceholderText("已保存的密码可留空")
        form.addRow("密码", self.password)
        self.login_button = QPushButton("登录并读取 API 密钥")
        self.login_button.clicked.connect(self.load_account)
        form.addRow(self.login_button)
        self.key = QComboBox()
        if self.settings["key_id"]:
            self.key.addItem(self.settings["key_name"] or str(self.settings["key_id"]), str(self.settings["key_id"]))
        self.main_key = QComboBox()
        if self.settings["main_key_id"]:
            self.main_key.addItem(self.settings["main_key_name"] or str(self.settings["main_key_id"]),
                                  str(self.settings["main_key_id"]))
        form.addRow("主 key（日常使用）", self.main_key)
        form.addRow("测试 key（候选检测）", self.key)
        self.key_groups = QLabel()
        self.key_groups.setWordWrap(True)
        form.addRow(self.key_groups)
        self.key.currentIndexChanged.connect(self.show_key_groups)
        self.main_key.currentIndexChanged.connect(self.show_key_groups)
        self.provider = QComboBox()
        self.provider.addItem("选择 CC Switch 调用配置", None)
        try:
            providers = CCUsageSource().providers()
        except Exception:
            providers = []
        for provider in providers:
            self.provider.addItem(f"{provider['name']} · {provider['app_type']}", provider)
            if (provider["id"] == self.settings["cc_provider_id"]
                    and provider["app_type"] == self.settings["cc_app_type"]):
                self.provider.setCurrentIndex(self.provider.count() - 1)
        form.addRow("调用统计来源", self.provider)
        self.provider.setToolTip("按所选 CC Switch 配置统计调用频率，可使用另一把密钥。")
        self.model = QComboBox()
        self.model.setEditable(False)
        self.model.setInsertPolicy(QComboBox.NoInsert)
        self.fingerprint_model = QComboBox()
        self.fingerprint_model.setEditable(False)
        self.fingerprint_model.setInsertPolicy(QComboBox.NoInsert)
        self.fingerprint_model.setToolTip("单独选择指纹模型。选“跟随绘图模型”时使用本轮实际绘图模型。")
        self.reference_model = ReferenceModelCombo(config, self)
        self.provider.currentIndexChanged.connect(self.load_models)
        self.load_models()
        if self.settings["model"]:
            self.model.setCurrentText(self.settings["model"])
        if self.settings["fingerprint_model"]:
            self.fingerprint_model.setCurrentText(self.settings["fingerprint_model"])
        self.load_reference_models()
        form.addRow("指纹检测模型", self.fingerprint_model)
        form.addRow("绘图模型（地图和骨架）", self.model)
        form.addRow("AIHub 指标参考模型", self.reference_model)
        self.reference_model.currentTextChanged.connect(self.update_model_notes)
        self.model.currentTextChanged.connect(self.update_model_notes)
        self.update_model_notes()
        form.addRow("检测推理强度", QLabel("地图 / 骨架 low"))
        self.protocol = QComboBox()
        self.protocol.addItems(["responses", "chat/completions"])
        self.protocol.setCurrentText(self.settings["protocol"])
        form.addRow("检测接口", self.protocol)
        self.section_notes = {}

        def section(name, title, color):
            heading = QLabel(f'<b style="color:{color}">{title}</b>')
            timing.addRow(heading)
            description = QLabel()
            description.setWordWrap(True)
            description.setStyleSheet("color: #94A3B8; font-size: 11px;")
            timing.addRow(description)
            self.section_notes[name] = description

        self.spins = {}
        for name, label, minimum, maximum in (
            ("high_frequency_count", "高频阈值（近 10 分钟调用数）", 5, 10000),
            ("high_interval_minutes", "高频检测间隔（分钟）", 1, 1440),
            ("normal_interval_minutes", "普通检测间隔（分钟）", 1, 1440),
            ("low_interval_minutes", "低频检测间隔（分钟）", 1, 1440),
            ("cooldown_minutes", "常规切组冷却（分钟）", 1, 1440),
            ("patrol_result_ttl_minutes", "巡查结果有效期（分钟）", 1, 1440),
            ("min_improvement_percent", "常规切组最低费用改善（%）", 0, 95),
            ("rollback_failures", "切后连续失败次数", 1, 100),
            ("rollback_window_minutes", "切后观察窗口（分钟）", 1, 1440),
            ("unstable_minutes", "失败分组暂缓（分钟）", 1, 10080),
            ("daily_test_limit", "每日检测轮数上限（0 不限）", 0, 1000),
        ):
            if name == "high_frequency_count":
                section("high", "高频使用", "#FBBF24")
            elif name == "normal_interval_minutes":
                section("normal", "普通使用", "#4ADE80")
            elif name == "low_interval_minutes":
                section("low", "低频与空闲", "#94A3B8")
            elif name == "cooldown_minutes":
                section("switch", "切组与有效期", "#67D6FF")
            elif name == "daily_test_limit":
                section("budget", "检测费用", "#C4B5FD")
            elif name == "rollback_failures":
                section("rollback", "切后使用观察与回退", "#F59E0B")
                self.rollback_enabled = QCheckBox("连续真实失败时允许一次回退")
                self.rollback_enabled.setChecked(self.settings["rollback_enabled"])
                timing.addRow(self.rollback_enabled)
                self.rollback_types = {}
                error_types = QHBoxLayout()
                for kind, title in (("network", "超时"), ("server", "服务端错误"),
                                    ("rate_limit", "限流"), ("rejected", "其他请求拒绝")):
                    checkbox = QCheckBox(title)
                    checkbox.setChecked(kind in self.settings["rollback_error_types"])
                    self.rollback_types[kind] = checkbox
                    error_types.addWidget(checkbox)
                timing.addRow("计入连续失败", error_types)
            spin = QSpinBox()
            spin.setRange(minimum, maximum)
            spin.setValue(self.settings[name])
            if name == "daily_test_limit":
                spin.setSpecialValueText("不限")
            color = ("#FBBF24" if name in ("high_frequency_count", "high_interval_minutes") else
                     "#4ADE80" if name == "normal_interval_minutes" else
                     "#94A3B8" if name == "low_interval_minutes" else
                     "#C4B5FD" if name in ("daily_test_limit", "daily_budget_usd", "test_reserve_usd") else "#67D6FF")
            spin.setStyleSheet(f"color: {color}; font-weight: bold;")
            label_widget = QLabel(label)
            label_widget.setStyleSheet(f"color: {color};")
            timing.addRow(label_widget, spin)
            self.spins[name] = spin
        for name, label in (("daily_budget_usd", "每日检测估算预算（US$，0 不限）"),
                            ("test_reserve_usd", "每次请求费用估算（US$）")):
            spin = QDoubleSpinBox()
            spin.setDecimals(3)
            spin.setRange(0 if name == "daily_budget_usd" else 0.001, 1000)
            if name == "daily_budget_usd":
                spin.setSpecialValueText("不限")
            spin.setValue(self.settings[name])
            color = ("#FBBF24" if name in ("high_frequency_count", "high_interval_minutes") else
                     "#4ADE80" if name == "normal_interval_minutes" else
                     "#94A3B8" if name == "low_interval_minutes" else
                     "#C4B5FD" if name in ("daily_test_limit", "daily_budget_usd", "test_reserve_usd") else "#67D6FF")
            spin.setStyleSheet(f"color: {color}; font-weight: bold;")
            label_widget = QLabel(label)
            label_widget.setStyleSheet(f"color: {color};")
            timing.addRow(label_widget, spin)
            self.spins[name] = spin
        self.schedule_note = QLabel()
        self.schedule_note.setWordWrap(True)
        self.schedule_note.setStyleSheet("color: #94A3B8; font-size: 11px;")
        timing.addRow(self.schedule_note)
        probe_setting_names = {"high_probe_model"}
        probe_setting_names.update(
            f"{prefix}_{suffix}"
            for prefix in ("high", "normal", "low")
            for suffix in (
                "image_minutes", "standby_fp_minutes", "standby_image_minutes",
                "fp_ttl", "recent_ttl", "image_ttl", "monitor_seconds",
            )
        )
        self.probe_settings = {
            key: self.settings[key] for key in probe_setting_names if key in self.settings
        }
        self.probe_settings_button = QPushButton("检测间隔与有效期…")
        self.probe_settings_button.clicked.connect(self.edit_probe_settings)
        timing.addRow(self.probe_settings_button)
        for spin in self.spins.values():
            spin.valueChanged.connect(self.update_schedule_note)
        self.rollback_enabled.toggled.connect(self.update_schedule_note)
        for checkbox in self.rollback_types.values():
            checkbox.toggled.connect(self.update_schedule_note)
        self.update_schedule_note()
        self.selected_alert_colors = {kind: list(colors_for(self.settings, kind)) for kind in ALERT_KINDS}
        self.alert_color_buttons = {}
        for kind, label in (("degradation", "主分组降智闪烁颜色"),):
            row = QHBoxLayout()
            for index, color in enumerate(self.selected_alert_colors[kind]):
                button = QPushButton(color)
                button.setStyleSheet(f"color: {color};")
                button.clicked.connect(lambda checked=False, alert_kind=kind, position=index:
                                       self.choose_alert_color(alert_kind, position))
                self.alert_color_buttons[kind, index] = button
                row.addWidget(button)
            form.addRow(label, row)
        self.alert_note = QLabel()
        self.alert_note.setWordWrap(True)
        form.addRow(self.alert_note)
        self.update_alert_note()
        note = QLabel("主 key 用于日常请求，测试 key 用于巡检与候选检测。调用统计来源可使用另一把密钥。\n"
                      "每次指纹检测并行采集 3 条样本。指纹明确不匹配或任一大题低于门槛，立即判定降智。"
                      "紧急切组优先选完整通过的备用组，必要时可用指纹通过且有一张近期通过图片、其余项目无明确失败的临时备用。")
        note.setWordWrap(True)
        note.setStyleSheet("color: #94A3B8;")
        body_layout.addWidget(note)
        self.message = QLabel("")
        self.message.setWordWrap(True)
        body_layout.addWidget(self.message)
        body_layout.addStretch()
        scroll.setWidget(body)
        layout.addWidget(scroll)
        buttons = QHBoxLayout()
        cancel = QPushButton("取消")
        cancel.clicked.connect(self.reject)
        self.save_button = QPushButton("保存")
        self.save_button.clicked.connect(self.save)
        buttons.addStretch()
        buttons.addWidget(cancel)
        buttons.addWidget(self.save_button)
        layout.addLayout(buttons)
        if self.email.text().strip():
            QTimer.singleShot(0, self.load_account)

    def edit_probe_settings(self):
        models = [self.fingerprint_model.itemText(index)
                  for index in range(1, self.fingerprint_model.count())]
        dialog = ProbeSettingsDialog(self.probe_settings, models, self)
        if dialog.exec_() == QDialog.Accepted:
            self.probe_settings = dialog.values()
            self.update_schedule_note()

    def update_schedule_note(self):
        current = {**self.settings, **{name: spin.value() for name, spin in self.spins.items()}}
        self.schedule_note.setText(schedule_description(current))
        descriptions = {
            "high": (f"近 10 分钟达到 {current['high_frequency_count']} 次，每 {current['high_interval_minutes']} 分钟测指纹，"
                     f"主组每 {self.probe_settings.get('high_image_minutes', 10)} 分钟测一道大题。"
                     f"默认阈值 {DEFAULTS['high_frequency_count']} 次，间隔 {DEFAULTS['high_interval_minutes']} 分钟。"),
            "normal": (f"近 10 分钟至少 5 次且少于 {current['high_frequency_count']} 次，每 {current['normal_interval_minutes']} 分钟检测。"
                       f"默认高频阈值 {DEFAULTS['high_frequency_count']} 次，普通间隔 {DEFAULTS['normal_interval_minutes']} 分钟。"),
            "low": (f"近 10 分钟少于 5 次，每 {current['low_interval_minutes']} 分钟检测（默认 {DEFAULTS['low_interval_minutes']} 分钟）。"
                    "空闲 30 分钟且无在途请求时暂停检测。"),
            "switch": switch_description(current),
            "rollback": (f"切后 {current['rollback_window_minutes']} 分钟内连续 {current['rollback_failures']} 次可归属失败时评估回退，"
                         f"失败分组暂缓 {current['unstable_minutes']} 分钟。默认依次为 10 分钟、3 次、30 分钟。"
                         "备用分组须在当前允许池且质量结果有效。观察／关闭模式仅记建议，待确认回退只回读，不重复提交。"
                         "缺少失败状态的账单无法触发回退。"),
            "budget": budget_description(current),
        }
        for name, description in descriptions.items():
            self.section_notes[name].setText(description)
        self.main_key.setToolTip("日常使用的 key。" + descriptions["switch"])
        self.key.setToolTip(
            f"巡检主分组并依次检测候选。独立测试 key 可在主 key 近 10 分钟达到 {current['high_frequency_count']} 次调用时继续检测"
            f"（默认高频阈值 {DEFAULTS['high_frequency_count']} 次）。同轮候选连续扫描。")

    def update_alert_note(self):
        degradation = " / ".join(self.selected_alert_colors["degradation"])
        self.alert_note.setText(
            f"当前主分组降智颜色 {degradation}，默认荧光黄 {DEFAULT_ALERT_COLORS[0]} / 蓝 {DEFAULT_ALERT_COLORS[1]}。"
            "当前主分组明确未通过时，悬浮窗边框发出 AIHub 闪烁提醒。"
            "核查候选期间提醒持续，主分组恢复或切换确认后解除，也可手动确认。")

    def update_model_notes(self):
        self.reference_model.update_tooltip()
        model = self.model.currentText().strip() or "未配置"
        self.model.setToolTip(f"当前 IQ 检测模型 {model}，用于地图和骨架。可选择或输入完整模型名。")

    def choose_alert_color(self, kind, index):
        selected = QColorDialog.getColor(QColor(self.selected_alert_colors[kind][index]), self, "选择闪烁颜色")
        if selected.isValid():
            color = selected.name().upper()
            self.selected_alert_colors[kind][index] = color
            button = self.alert_color_buttons[kind, index]
            button.setText(color)
            button.setStyleSheet(f"color: {color};")
            self.update_alert_note()

    def selected_reference_model(self):
        return self.reference_model.selected_model()

    def load_reference_models(self, snapshot=None):
        self.reference_model.load_models(snapshot)

    def show_key_groups(self):
        keys = {str(key["id"]): key for key in self.loaded_keys}
        lines = []
        for label, combo in (("主 key", self.main_key), ("测试 key", self.key)):
            key = keys.get(str(combo.currentData()))
            group = (key or {}).get("group") or {}
            name = group.get("public_code") or group.get("name") or "待读取"
            lines.append(f"{label} 当前分组  {name}")
        self.key_groups.setText("\n".join(lines))

    def load_models(self):
        previous = self.model.currentText()
        fingerprint = self.fingerprint_model.currentText()
        provider = self.provider.currentData()
        self.model.clear()
        if provider:
            try:
                self.model.addItems(CCUsageSource().models(provider["id"], provider["app_type"]))
            except Exception:
                pass
        current = previous or self.model.currentText()
        models = [self.model.itemText(i) for i in range(self.model.count())]
        models = allowed_probe_models([*models, "gpt-6.3-astra", "gpt-6.2-sol"])
        self.model.clear()
        self.model.addItems(models)
        self.fingerprint_model.clear()
        self.fingerprint_model.addItem("跟随绘图模型")
        for model in dict.fromkeys(models):
            self.fingerprint_model.addItem(model)
            if self.model.findText(model) < 0:
                self.model.addItem(model)
        self.model.setCurrentText(current)
        if fingerprint:
            self.fingerprint_model.setCurrentText(fingerprint)
        self.load_reference_models()

    def account_credentials(self):
        base, email = self.site.currentText(), self.email.text().strip()
        password = self.password.text() or read_password(base, email)
        if not password and email == self.config.get("aihub_email", ""):
            password = self.config.get("aihub_password", "")
        return base, email, password

    def load_account(self):
        if self.task:
            return
        try:
            credentials = self.account_credentials()
        except Exception:
            self.message.setText("无法读取已保存密码，请重新填写")
            return
        self.login_button.setEnabled(False)
        self.save_button.setEnabled(False)
        self.message.setText("正在登录并读取密钥…")
        def load():
            api = AccountAPI(*credentials)
            try:
                return api.keys()
            finally:
                api.close()
        self.task = BackgroundTask(load, self)
        self.task.account_credentials = credentials
        self.task.completed.connect(self._account_finished)
        self.task.start()

    @pyqtSlot(object, str)
    def _account_finished(self, keys, error):
        task = self.sender()
        if task is self.task:
            self.account_loaded(task.account_credentials, keys, error)

    def account_loaded(self, credentials, keys, error):
        self.task.deleteLater()
        self.task = None
        self.login_button.setEnabled(True)
        self.save_button.setEnabled(True)
        if error:
            self.message.setText(error)
            return
        self.loaded_account = credentials
        self.loaded_keys = keys
        for combo, preferred in ((self.key, "测试"), (self.main_key, "自动")):
            selected = combo.currentData()
            combo.blockSignals(True)
            combo.clear()
            combo.addItem("请选择 key", "")
            for key in keys:
                group = key.get("group") or {}
                label = f"{key.get('name') or key['id']} · {group.get('public_code') or group.get('name') or '未分组'}"
                combo.addItem(label, str(key["id"]))
            if not selected:
                selected = next((str(key["id"]) for key in keys if key.get("name") == preferred), "")
            combo.setCurrentIndex(max(0, combo.findData(selected)))
            combo.blockSignals(False)
        self.show_key_groups()
        self.message.setText(f"已读取 {len(keys)} 把密钥，请选择需要管理的密钥")

    def save(self):
        try:
            credentials = self.account_credentials()
            mode = self.mode.currentData()
            settings = {**self.settings, "mode": mode, "enabled": mode != "disabled",
                        "auto_switch": mode == "automatic", "quality_enabled": mode != "disabled",
                        "base_url": self.site.currentText(), "key_id": self.key.currentData() or "",
                        "main_key_id": self.main_key.currentData() or "",
                        "main_key_name": next((key.get("name") or str(key["id"]) for key in self.loaded_keys
                                               if str(key["id"]) == str(self.main_key.currentData())), ""),
                        "key_name": self.key.currentText(), "model": self.model.currentText().strip(),
                        "reference_model": self.selected_reference_model(), "reference_model_explicit": True,
                        "protocol": self.protocol.currentText()}
            fingerprint = self.fingerprint_model.currentText().strip()
            settings["fingerprint_model"] = "" if fingerprint == self.fingerprint_model.itemText(0) else fingerprint
            settings["score_threshold"] = self.score_threshold.value()
            settings["map_score_threshold"] = self.map_score_threshold.value()
            settings["rollback_enabled"] = self.rollback_enabled.isChecked()
            settings["rollback_error_types"] = [kind for kind, checkbox in self.rollback_types.items()
                                                 if checkbox.isChecked()]
            settings.update({kind + "_alert_colors": colors for kind, colors in self.selected_alert_colors.items()})
            provider = self.provider.currentData() or {}
            settings.update({"cc_provider_id": provider.get("id", ""), "cc_app_type": provider.get("app_type", "codex")})
            settings.update({name: spin.value() for name, spin in self.spins.items()})
            settings.update(self.probe_settings)
            if not is_allowed_probe_model(settings.get("high_probe_model")):
                settings["high_probe_model"] = ""
            if not (settings["high_interval_minutes"] <= settings["normal_interval_minutes"] <= settings["low_interval_minutes"]):
                raise AutomationError("检测间隔应按高频、普通、低频依次增加或相等")
            if settings["enabled"]:
                if not self.loaded_account or credentials != self.loaded_account:
                    raise AutomationError("请先点击登录并读取 API 密钥，确认本次配置")
                key = next((k for k in self.loaded_keys if str(k["id"]) == settings["key_id"]), None)
                main = next((k for k in self.loaded_keys if str(k["id"]) == settings["main_key_id"]), None)
                if not key or not main or not provider or not settings["model"]:
                    raise AutomationError("请选择主 key、测试 key、CC Switch 配置和检测模型")
                CCUsageSource().activity(provider["id"], provider["app_type"], time.time())
            base, email, password = credentials
            if password:
                save_password(base, email, password)
            if settings["enabled"] and not password:
                raise AutomationError("请填写 AIHub 密码")
            previous_config = self.config.config.copy()
            self.config.set("aihub_automation", settings, auto_save=False)
            self.config.set("aihub_candidate_pool", self.candidate_pool.currentData(), auto_save=False)
            self.config.set("aihub_email", email, auto_save=False)
            if password:
                self.config.config.pop("aihub_password", None)
            if not self.config.save_config():
                self.config.config.clear()
                self.config.config.update(previous_config)
                raise AutomationError("设置未能保存，请检查配置文件")
            self.saved.emit()
            self.accept()
        except Exception as error:
            self.message.setText(str(error) if isinstance(error, AutomationError) else "保存失败，请检查凭据和 CC Switch 配置")


RESULT_LABELS = {"passed": ("通过", "#10B981"), "failed": ("未通过", "#EF4444"),
                 "renderer_unavailable": ("绘图环境不可用", "#FBBF24"), "render_failed": ("本机绘图失败", "#FBBF24"),
                 "delivery_failed": ("未交付图片", "#FBBF24"), "delivery_partial": ("图片不齐", "#FBBF24"),
                 "request_failed": ("请求未完成", "#FBBF24"), "review_pending": ("待复核", "#FBBF24"),
                 "partial": ("部分通过", "#F59E0B"),
                 "inconclusive": ("无法判断", "#94A3B8"), "unknown": ("无法判断", "#94A3B8"),
                 "running": ("检测中", "#67D6FF")}


def result_html(status):
    label, color = RESULT_LABELS.get(status, RESULT_LABELS["unknown"])
    return f'<b style="color:{color}">{label}</b>'


def status_html(text):
    text = str(text or "")
    color = "#A9B9CE"
    if any(word in text for word in ("失败", "错误", "已剔除", "上限", "拒绝")):
        color = "#F87171"
    elif any(word in text for word in ("冷却", "等待", "暂停", "处理中", "无法判断", "待更新")):
        color = "#FBBF24"
    elif any(word in text for word in ("检测", "确认中")):
        color = "#67D6FF"
    elif any(word in text for word in ("通过", "已确认", "监测中", "已解锁", "普通", "正常")):
        color = "#4ADE80"
    if "空闲" in text or "已关闭" in text:
        color = "#94A3B8"
    return f'<b style="color:{color}">{escape(text)}</b>'


DECISION_STATES = {
    "active": "有效", "invalidated": "已失效", "expired": "已过期",
    "superseded": "已替代", "executed": "已执行",
}

DECISION_MODES = {"off": "旧版关闭切组", "disabled": "关闭检测", "patrol": "巡查",
                  "observe": "观察", "automatic": "正式切换"}


def decision_state(decision, now=None):
    state = decision.get("state", "active")
    expiry = decision.get("expires")
    if state == "active" and expiry and expiry <= (time.time() if now is None else now):
        return "expired"
    return state


def decision_condition_text(decision, state, mode):
    blockers = "、".join(decision.get("blockers") or [])
    action = decision.get("action", "switch")
    mode = decision.get("mode") or mode
    if state != "active":
        condition = "本条决策已结束"
    elif action == "keep":
        condition = "建议保持当前分组"
    elif action == "wait":
        condition = "等待检测恢复后重新评估"
    elif action not in ("switch", "rollback"):
        condition = "等待确认决策动作"
    elif mode == "off":
        condition = "自动切换已关闭，仅记录推荐"
    elif mode == "patrol":
        condition = "巡查模式仅检测候选，不切换主分组"
    elif mode == "disabled":
        condition = "检测已关闭"
    elif mode == "observe":
        condition = "观察模式，仅记录建议和模拟切换"
    elif mode != "automatic":
        condition = "等待确认决策模式"
    elif blockers:
        condition = "等待条件满足后重新评估"
    elif (decision.get("earliest") or 0) > time.time():
        condition = "等待最早执行时间"
    else:
        condition = "执行条件已满足，切组前仍需复核"
    return condition + (" · " + blockers if blockers else "")


class ObservationHistoryDialog(QDialog):
    def __init__(self, controller, parent=None):
        super().__init__(parent)
        self.controller = controller
        self.task = None
        self._closed = False
        self._reload_pending = False
        self._history = None
        self._filter_timer = QTimer(self)
        self._filter_timer.setSingleShot(True)
        self._filter_timer.setInterval(120)
        self._filter_timer.timeout.connect(self.render_history)
        self.setWindowTitle("观察与切组决策记录")
        self.resize(900, 590)
        self.setStyleSheet(parent.styleSheet() if parent else "")
        layout = QVBoxLayout(self)
        filters = QHBoxLayout()
        self.search = QLineEdit()
        self.search.setPlaceholderText("搜索日期、分组、模型、策略或原因")
        filters.addWidget(self.search, 1)
        self.mode = QComboBox()
        self.mode.addItem("全部模式", None)
        for value, label in DECISION_MODES.items():
            self.mode.addItem(label, value)
        filters.addWidget(self.mode)
        self.state = QComboBox()
        self.state.addItem("全部状态", None)
        for value, label in DECISION_STATES.items():
            self.state.addItem(label, value)
        filters.addWidget(self.state)
        self.action = QComboBox()
        for label, value in (("全部决策", None), ("建议切换", "switch"), ("建议保持", "keep"), ("等待恢复", "wait")):
            self.action.addItem(label, value)
        filters.addWidget(self.action)
        layout.addLayout(filters)
        self.stats = QLabel()
        layout.addWidget(self.stats)
        self.records = QTextEdit()
        self.records.setReadOnly(True)
        layout.addWidget(self.records, 1)
        buttons = QHBoxLayout()
        costs = QPushButton("缓存切换费用")
        costs.clicked.connect(self.open_costs)
        buttons.addWidget(costs)
        buttons.addStretch()
        close = QPushButton("关闭")
        close.clicked.connect(self.accept)
        buttons.addWidget(close)
        layout.addLayout(buttons)
        self.search.textChanged.connect(lambda: self._filter_timer.start())
        for combo in (self.mode, self.state, self.action):
            combo.currentIndexChanged.connect(self.render_history)
        controller.updated.connect(self.refresh)
        self.finished.connect(self._finish_history)
        self.refresh()

    def open_costs(self):
        from ui.aihub_switch_cost import CostObservationDialog
        dialog = CostObservationDialog(self.controller, self)
        dialog.exec_()
        dialog.deleteLater()

    def refresh(self):
        if self._closed:
            return
        settings = options(self.controller.config)
        scope = scope_for(settings, self.controller.config.get("aihub_email", ""))
        if self._history is None or self._history[0] != scope:
            self._history = None
            self.records.clear()
            self.stats.setText("正在读取决策记录…")
        if self.task is not None:
            self._reload_pending = True
            return
        store = self.controller.store

        def load():
            rows = store.decisions(scope, 1000)
            names = store.group_names(scope)
            session = store.state(scope).get("observation")
            stats = store.observation_stats(scope, session) if session else {}
            archives = store.observation_sessions(scope)
            return scope, rows, names, session, stats, archives

        self.task = BackgroundTask(load, self)
        self.task.completed.connect(self._history_loaded)
        self.task.start()

    def _history_loaded(self, result, error):
        task, self.task = self.task, None
        if task is not None:
            task.deleteLater()
        if self._closed:
            return
        settings = options(self.controller.config)
        scope = scope_for(settings, self.controller.config.get("aihub_email", ""))
        if result is not None and result[0] != scope:
            self._reload_pending = True
        elif error:
            self.stats.setText("决策记录暂时无法读取，稍后刷新重试")
        elif result is not None:
            self._history = result
            self.render_history()
        if self._reload_pending:
            self._reload_pending = False
            self.refresh()

    def _finish_history(self):
        if self._closed:
            return
        self._closed = True
        self._filter_timer.stop()
        self.controller.updated.disconnect(self.refresh)

    def closeEvent(self, event):
        self._finish_history()
        super().closeEvent(event)

    def showEvent(self, event):
        if self._closed:
            self._closed = False
            self.controller.updated.connect(self.refresh)
            self.refresh()
        super().showEvent(event)

    def render_history(self):
        if self._closed or self._history is None:
            return
        _, rows, names, session, stats, archives = self._history
        settings = options(self.controller.config)
        lines = []
        counts = {key: 0 for key in DECISION_STATES}
        for row in rows:
            state = decision_state(row)
            counts[state] = counts.get(state, 0) + 1
            at = datetime.fromtimestamp(row["at"]).strftime("%Y-%m-%d %H:%M:%S")
            start = names.get(str(row.get("main_group_id")), str(row.get("main_group_id", "—")))
            target = names.get(str(row.get("target_group_id")), row.get("target", "—"))
            action = row.get("action", "switch")
            action_label = {"switch": "建议切换", "rollback": "建议回退", "keep": "建议保持", "wait": "等待恢复"}.get(action, action)
            mode = DECISION_MODES.get(row.get("mode"), "未知模式")
            model = str(row.get("model", "")).removeprefix("gpt-")
            details = " · ".join(filter(None, [row.get("reason"), row.get("end_reason"),
                                              "、".join(row.get("blockers") or [])]))
            text = f"{at} {start} {target} {model} {row.get('strategy', '')} {details}"
            if (self.search.text().casefold() not in text.casefold()
                    or self.mode.currentData() not in (None, row.get("mode"))
                    or self.state.currentData() not in (None, state)
                    or self.action.currentData() not in (None, action)):
                continue
            earliest = datetime.fromtimestamp(row["earliest"]).strftime("%m-%d %H:%M:%S") if row.get("earliest") else "待确认"
            color = "#38BDF8" if state == "active" else "#94A3B8"
            simulation = row.get("simulation")
            simulated = ""
            if simulation:
                old = names.get(str(simulation.get("old_group_id")), str(simulation.get("old_group_id", "—")))
                new = names.get(str(simulation.get("new_group_id")), str(simulation.get("new_group_id", "—")))
                simulated = f"<br>模拟切换 {escape(old)} → {escape(new)}"
            lines.append(f"<p><b>{escape(at)} · {escape(mode)} · {escape(action_label)}</b>"
                         f" &nbsp; <span style='color:{color}'>{escape(DECISION_STATES.get(state, state))}</span>"
                         f"<br>{escape(start)} → {escape(str(target))} · {escape(model)}"
                         f"<br>{escape(details)}<br>预计最早 {escape(earliest)} · 合并刷新 {row.get('repeats', 1)} 次"
                         f" · 策略 {escape(str(row.get('strategy', '')))}{simulated}</p>")
        summary = f"最近 {len(rows)} 条 · 当前显示 {len(lines)} 条 · 有效 {counts['active']} 条 · 已执行 {counts['executed']} 条"
        if settings["mode"] == "observe" and session:
            summary += (f"\n本次观察 {stats['duration_minutes']:.0f} 分钟 · 自动检测 {stats['completed_tests']} 轮 · 通过 {stats['passed_tests']} 轮"
                        f" · 手动 {stats['manual_tests']} 轮 · 有效结论 {stats['conclusions']} 轮 · 估算 {stats['estimated_cost']:.3f} 美元"
                        f" · 模拟切换 {stats.get('switches', 0)} 次 · 往返 {stats.get('reversals', 0)} 次"
                        f" · 建议变更 {stats.get('recommendation_changes', 0)} 次")
        archive_lines = []
        for archived in archives:
            if self.state.currentData() is not None or self.action.currentData() is not None:
                continue
            at = datetime.fromtimestamp(archived['started']).strftime('%Y-%m-%d %H:%M:%S')
            configuration = archived.get("configuration") or {}
            model = str(configuration.get("model", "")).removeprefix("gpt-")
            strategy = str(configuration.get("strategy_version", archived.get("strategy", "")))
            group = names.get(str(archived.get("actual_group_id")), str(archived.get("actual_group_id", "—")))
            text = (f"{at} · {group} · {model} · {strategy} · {archived.get('end_reason', '')} · {archived.get('duration_minutes', 0):.0f} 分钟"
                    f" · 自动 {archived.get('completed_tests', 0)} 轮 · 手动 {archived.get('manual_tests', 0)} 轮"
                    f" · 通过 {archived.get('passed_tests', 0)} 轮 · 模拟切换 {archived.get('switches', 0)} 次"
                    f" · 往返 {archived.get('reversals', 0)} 次 · 估算 {archived.get('estimated_cost', 0):.3f} 美元")
            if self.search.text().casefold() in text.casefold() and self.mode.currentData() in (None, 'observe'):
                archive_lines.append(f"<p>{escape(text)}</p>")
        self.stats.setText(summary)
        self.records.setHtml(("".join(lines) or "暂无符合条件的决策记录") +
                             ("<hr><b>已结束的观察会话</b>" + "".join(archive_lines) if archive_lines else ""))


class AutomationStatusDialog(QDialog):
    def __init__(self, controller, parent=None):
        super().__init__(parent)
        self.controller = controller
        self._closed = False
        self.task = None
        self.record_task = None
        self.loaded_record = None
        self.record_scope = None
        self.history_request_scope = None
        self.history_key = None
        self.switches = []
        self.names = {}
        self.setWindowTitle("AIHub IQ 检测与切组")
        self.resize(1140, 820)
        self._display_fit = DialogDisplayFit(self, 1140, 820, adjust_layout=self._fit_details)
        self.setMinimumSize(620, 430)
        self.setStyleSheet("""
            QDialog { background: #151923; }
            QLabel, QTextEdit, QComboBox, QDoubleSpinBox, QPushButton { color: #E3EBF5; font-family: "Segoe UI"; font-size: 13px; }
            QTextEdit, QComboBox, QDoubleSpinBox { background: #1d2533; border: 1px solid #344155; border-radius: 6px; padding: 6px; }
            QComboBox QAbstractItemView { background: #1d2533; color: #E3EBF5; selection-background-color: #2c67c5; }
            QPushButton { background: #27364b; border: 0; border-radius: 5px; padding: 7px 12px; }
            QPushButton:hover { background: #344b69; }
            QPushButton#RunIQ { background: #2c67c5; }
            QPushButton:disabled { color: #91a3bc; background: #242e3d; }
        """)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(8)
        self.summary = QLabel()
        self.summary.setTextFormat(Qt.RichText)
        self.summary.setWordWrap(True)
        layout.addWidget(self.summary)
        self.probe_controls = ManualProbeControls(self)
        layout.addWidget(self.probe_controls)
        self.probe_queue = ProbeQueueView(self)
        layout.addWidget(self.probe_queue)
        self.alert_summary = QLabel()
        self.alert_summary.setTextFormat(Qt.PlainText)
        self.alert_summary.setWordWrap(True)
        self.confirm_alerts = QPushButton("确认已查看的 AIHub 提醒")
        self.confirm_alerts.clicked.connect(self.confirm_shown_alerts)
        self.alert_message = QLabel()
        self.alert_message.setWordWrap(True)
        self.alert_summary.setMaximumHeight(38)
        layout.addWidget(self.alert_summary)
        alert_controls = QHBoxLayout()
        alert_controls.addWidget(self.confirm_alerts)
        alert_controls.addWidget(self.alert_message, 1)
        layout.addLayout(alert_controls)
        controller.alerts_changed.connect(self.refresh_alerts)
        self.details_toggle = QPushButton("分组与详情 ▸")
        self.details_toggle.setCheckable(True)
        layout.addWidget(self.details_toggle, 0, Qt.AlignLeft)
        self.details_scroll = QScrollArea()
        self.details_scroll.setWidgetResizable(True)
        self.details_scroll.setMaximumHeight(220)
        self.details_scroll.setStyleSheet(SCROLL_AREA_STYLE)
        self.details_body = QWidget()
        details_layout = QVBoxLayout(self.details_body)
        details_layout.setContentsMargins(6, 6, 6, 6)
        self.status_details = QLabel()
        self.status_details.setTextFormat(Qt.RichText)
        self.status_details.setWordWrap(True)
        self.status_details.setTextInteractionFlags(Qt.TextSelectableByMouse)
        details_layout.addWidget(self.status_details)
        self.details_scroll.setWidget(self.details_body)
        self.details_scroll.hide()
        self.details_toggle.toggled.connect(self.details_scroll.setVisible)
        self.details_toggle.toggled.connect(
            lambda checked: self.details_toggle.setText("分组与详情 ▾" if checked else "分组与详情 ▸"))
        layout.addWidget(self.details_scroll)
        self.key_labels = {}
        self.group_combos = {}
        self.group_buttons = {}
        self.key_group_labels = {}
        for role, label in (("main", "主 key"), ("test", "测试 key")):
            controls = QHBoxLayout()
            controls.addWidget(QLabel(label))
            key_label = QLabel()
            key_label.setMinimumWidth(130)
            key_label.setTextFormat(Qt.PlainText)
            group_label = QLabel("当前分组待读取")
            group_combo = QComboBox()
            group_combo.setMinimumWidth(140)
            switch = QPushButton("切换分组")
            switch.clicked.connect(lambda checked=False, key_role=role: self.switch_group(key_role))
            self.key_labels[role] = key_label
            self.group_combos[role] = group_combo
            self.group_buttons[role] = switch
            self.key_group_labels[role] = group_label
            controls.addWidget(key_label, 1)
            controls.addWidget(group_label, 1)
            controls.addWidget(group_combo, 1)
            controls.addWidget(switch)
            details_layout.addLayout(controls)
        actions = QHBoxLayout()
        self.refresh_keys = QPushButton("刷新 key 与分组")
        self.refresh_keys.clicked.connect(lambda: self.controller.manage_keys())
        self.key_message = QLabel()
        self.key_message.setWordWrap(True)
        actions.addWidget(self.refresh_keys)
        actions.addWidget(self.key_message, 1)
        details_layout.addLayout(actions)
        self._keys_loaded = False
        controller.keys_updated.connect(self.keys_loaded)
        self.rounds = ResultComboBox()
        self.rounds.setItemDelegate(ResultDelegate(self.rounds))
        self.rounds.currentIndexChanged.connect(self.render_record)
        layout.addWidget(self.rounds)
        self.threshold_summary = QLabel()
        self.threshold_summary.setWordWrap(True)
        self.threshold_summary.setMaximumHeight(44)
        details_layout.addWidget(self.threshold_summary)
        review_controls = QHBoxLayout()
        settings = options(controller.config)
        self._configured_threshold = settings["score_threshold"]
        self._configured_map_threshold = settings["map_score_threshold"]
        hint = "仅预览历史。实际通过门槛在设置中保存。"
        self.preview_map_threshold = threshold_input(self._configured_map_threshold, hint)
        self.preview_threshold = threshold_input(self._configured_threshold, hint)
        for label, field in (("地图对照", self.preview_map_threshold), ("骨架对照", self.preview_threshold)):
            review_controls.addWidget(QLabel(label))
            review_controls.addWidget(field)
            field.valueChanged.connect(self.update_threshold_preview)
        self.review_button = QPushButton("重评历史图片 / 继续")
        self.review_button.setToolTip("使用测试 key 对尚未评分的已保存图片重新评分，会产生 API 费用")
        self.review_button.clicked.connect(self.controller.start_history_review)
        self.cancel_review = QPushButton("停止重评")
        self.cancel_review.clicked.connect(self.controller.cancel_history_review)
        self.review_message = QLabel()
        self.review_message.setWordWrap(True)
        review_controls.addWidget(self.review_button)
        review_controls.addWidget(self.cancel_review)
        review_controls.addWidget(self.review_message, 1)
        details_layout.addLayout(review_controls)
        self.record_details = QTextEdit()
        self.record_details.setReadOnly(True)
        self.record_details.setFixedHeight(108)
        details_layout.addWidget(self.record_details)
        self.verdict = QLabel()
        self.verdict.setTextFormat(Qt.RichText)
        self.verdict.setWordWrap(True)
        self.verdict.setMaximumHeight(44)
        layout.addWidget(self.verdict)
        self.preview_row = QWidget()
        columns = QHBoxLayout(self.preview_row)
        columns.setContentsMargins(0, 0, 0, 0)
        self.previews = {}
        self.preview_titles = {}
        for name, effort, _ in TASKS:
            column = QVBoxLayout()
            title = QLabel(f"<b>{name}</b> &nbsp; <span style='color:#a9b9ce'>{effort}</span>")
            self.preview_titles[name] = title
            title.setMinimumHeight(30)
            column.addWidget(title)
            preview = DrawingPreview()
            preview.setReadOnly(True)
            preview.setMinimumWidth(0)
            preview.setMinimumHeight(100)
            preview.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Expanding)
            column.addWidget(preview)
            columns.addLayout(column, 1)
            self.previews[name] = preview
        layout.addWidget(self.preview_row, 1)
        self.legacy = QTextEdit()
        self.legacy.setReadOnly(True)
        self.legacy.hide()
        layout.addWidget(self.legacy, 1)
        self.switch_label = QLabel("<b>最近切组记录</b>")
        details_layout.addWidget(self.switch_label)
        self.switch_view = QTextEdit()
        self.switch_view.setReadOnly(True)
        self.switch_view.setFixedHeight(73)
        details_layout.addWidget(self.switch_view)
        buttons = QHBoxLayout()
        self.test = QPushButton("立即检测（地图和骨架）")
        self.test.setObjectName("RunIQ")
        self.test.clicked.connect(self._manual_probe)
        settings = QPushButton("账号与自动管理设置")
        settings.clicked.connect(self.open_settings)
        close = QPushButton("关闭")
        close.clicked.connect(self.accept)
        buttons.addWidget(self.test)
        buttons.addWidget(settings)
        history = QPushButton("观察决策记录")
        history.clicked.connect(self.open_decisions)
        buttons.addWidget(history)
        probe_cost = QPushButton("检测费用")
        probe_cost.clicked.connect(self.open_probe_cost)
        buttons.addWidget(probe_cost)
        buttons.addStretch()
        buttons.addWidget(close)
        layout.addLayout(buttons)
        self.refresh(controller.status)
        controller.updated.connect(self.refresh)
        self.finished.connect(self._finish_status)
        self.key_timer = QTimer(self)
        self.key_timer.setSingleShot(True)
        self.key_timer.timeout.connect(self._load_keys)
        self.key_timer.start(0)

    def _manual_probe(self):
        status = self.controller.status or {}
        group_id = status.get("test_group_id", status.get("group_id"))
        probe_items, probe_model = self.probe_controls.request_values()
        self.controller.tick(manual=True, manual_group_id=group_id,
                             probe_items=probe_items, probe_model=probe_model)

    def open_probe_cost(self):
        from ui.aihub_probe_cost import show_probe_cost
        show_probe_cost(self, self.controller.config.config, self.controller.store)

    def _fit_details(self, limit):
        self.setMinimumSize(min(620, limit.width()), min(430, limit.height()))
        self.details_scroll.setMaximumHeight(min(220, max(80, limit.height() // 3)))

    def showEvent(self, event):
        super().showEvent(event)
        self._display_fit.fit()

    @pyqtSlot()
    def _load_keys(self):
        if not self._closed:
            self.controller.manage_keys()

    @pyqtSlot()
    def _finish_status(self):
        if self._closed:
            return
        self._closed = True
        self.key_timer.stop()
        self.controller.updated.disconnect(self.refresh)
        self.controller.keys_updated.disconnect(self.keys_loaded)
        self.controller.alerts_changed.disconnect(self.refresh_alerts)

    def refresh_alerts(self):
        events = pending_alerts(self.controller.alert_state())
        self._shown_alert_scope = self.controller.alert_scope()
        self._shown_alert_ids = {event["id"] for event in events}
        lines = []
        for event in events:
            label = "主分组降智" if event["kind"] == "degradation" else "推荐分组"
            group = str(event["group_id"])
            if event["kind"] == "recommendation":
                group += " → " + str(event["target_group_id"])
            lines.append(f"{label} · {group} · {event['message']}")
        self.alert_summary.setText("\n".join(lines))
        self.alert_summary.setVisible(bool(events))
        self.confirm_alerts.setEnabled(bool(events))
        self.confirm_alerts.setVisible(bool(events))
        self.alert_message.setVisible(bool(events) or bool(self.alert_message.text()))

    def confirm_shown_alerts(self):
        if self._shown_alert_scope != self.controller.alert_scope():
            self.refresh_alerts()
            return
        if self.controller.acknowledge_alerts(self._shown_alert_scope, self._shown_alert_ids):
            self.alert_message.setText("已确认")
        else:
            self.alert_message.setText("确认保存失败，请重试")

    def closeEvent(self, event):
        self._finish_status()
        super().closeEvent(event)

    def open_decisions(self):
        dialog = ObservationHistoryDialog(self.controller, self)
        dialog.exec_()
        dialog.deleteLater()

    @pyqtSlot(object, str)
    def keys_loaded(self, result, error):
        if self._closed:
            return
        self.key_message.setText(error or "已读取当前分组，主 key 与测试 key 在设置中选择")
        if not result:
            return
        settings = options(self.controller.config)
        for role, setting in (("main", "main_key_id"), ("test", "key_id")):
            groups = self.group_combos[role]
            groups.clear()
            for group in result["groups"]:
                groups.addItem(group["name"], group["id"])
            self.update_selected_group(role)
        self._keys_loaded = True
        self.history_key = None

    def update_selected_group(self, role, select_target=True):
        settings = options(self.controller.config)
        key_id = (settings["main_key_id"] or settings["key_id"]) if role == "main" else settings["key_id"]
        key = next((item for item in self.controller.key_state.get("keys", []) if str(item["id"]) == str(key_id)), None)
        configured_name = settings.get("main_key_name" if role == "main" else "key_name")
        self.key_labels[role].setText(key["name"] if key else configured_name or ("待读取" if key_id else "未选择"))
        self.key_group_labels[role].setText("当前分组  " + (key["group"] if key else "待读取"))
        if key and select_target:
            combo = self.group_combos[role]
            index = combo.findData(key["group_id"])
            if index >= 0:
                combo.setCurrentIndex(index)

    def switch_group(self, role):
        settings = options(self.controller.config)
        expected = (settings["main_key_id"] or settings["key_id"]) if role == "main" else settings["key_id"]
        if not expected:
            self.key_message.setText("请先在设置中选择 key")
            return
        target = self.group_combos[role].currentData()
        if target is None:
            self.key_message.setText("请先刷新并选择目标分组")
            return
        self.key_message.setText("正在切换，完成后读取服务器确认…")
        self.controller.manage_keys(role, target)

    def open_settings(self):
        dialog = AutomationSettingsDialog(self.controller.config, self)
        dialog.saved.connect(self.controller.reconfigure)
        if dialog.exec_() == QDialog.Accepted:
            self._keys_loaded = False
        dialog.deleteLater()

    @pyqtSlot(object)
    def refresh(self, status):
        if self._closed:
            return
        self.refresh_alerts()
        self.probe_queue.set_queue(status.get("probe_queue", []))
        group_id = status.get("test_group_id", status.get("group_id"))
        evidence = (status.get("group_evidence") or {}).get(str(group_id), {})
        self.probe_controls.set_evidence(evidence)
        cached = getattr(getattr(self.controller, "client", None), "cached_data", {}) or {}
        if not isinstance(cached, dict):
            cached = {}
        self.probe_controls.set_models(cached.get("available_reference_models", []),
                                       status.get("probe_model", ""))
        group = escape(str(status.get("test_group") or status.get("current_group") or "—"))
        model = escape(str(status.get("probe_model") or status.get("model") or "未配置").removeprefix("gpt-"))
        message = status_html(status.get("message", ""))
        settings = options(self.controller.config)
        if self._configured_threshold != settings["score_threshold"]:
            self._configured_threshold = settings["score_threshold"]
            self.preview_threshold.setValue(self._configured_threshold)
        if self._configured_map_threshold != settings["map_score_threshold"]:
            self._configured_map_threshold = settings["map_score_threshold"]
            self.preview_map_threshold.setValue(self._configured_map_threshold)
        latest = next((row for row in status.get("recent_tests", [])
                       if row["group_id"] == status.get("group_id")
                       and row.get("model") == (status.get("probe_model") or status.get("model"))), None)
        verdict = ""
        if latest:
            result = record_status(latest, settings["score_threshold"], settings["map_score_threshold"])
            verdict = f" &nbsp; | &nbsp; 最近检测 {result_html(result)} {scores_html(latest)}"
        budget = status.get("budget") or {}
        budget_line = ""
        if budget:
            limit = f"{budget['limit']:.2f} 美元" if budget['limit'] > 0 else "不限"
            budget_line = (f"<br><span style='color:#a9b9ce'>今日检测估算 "
                           f"{budget['estimated']:.2f} 美元 / {limit}"
                           f" · 双题轮预留 {budget['per_round']:.2f} 美元"
                           " · 接口拒绝或未发送会释放预留，超时费用待确认</span>")
        main_name = escape(str(status.get("main_key_name", "未选择")))
        main_group = escape(str(status.get("main_group", "待读取")))
        main_message = status_html(status.get("main_message", ""))
        test_name = escape(str(status.get("test_key_name", "未选择")))
        main_color, test_color = iq_role_colors(status)
        main_state, _ = iq_role_states(status)
        main_health = f"<b style='color:{main_color}'>{RESULT_LABELS.get(main_state, RESULT_LABELS['unknown'])[0]}</b>"
        main_binding = f"<b style='color:{main_color}'>主 Key {main_name} · {main_group}</b>"
        test_binding = f"<b style='color:{test_color}'>测试 Key {test_name} · {group}</b>"
        mode_label = AUTOMATION_MODE_LABELS[settings["mode"]]
        pool_label = CANDIDATE_POOL_LABELS[settings["candidate_pool"]]
        configured_summary = f"{mode_label} · 候选池 {pool_label}"
        count = status.get("calls_10m")
        activity = status_html(status.get("activity") or "") if count is not None else ""
        calls = "近 10 分钟调用数未知" if count is None else f"近 10 分钟 {count} 次调用"
        usage = f"{activity} · {calls}" if activity else calls
        self.summary.setText(f"{main_binding} · 主分组质量 {main_health} · {main_message}<br>"
                             f"{test_binding} · 模型 {model} &nbsp; | &nbsp; {message}"
                             f" &nbsp; | &nbsp; {usage}{verdict}<br>{configured_summary}{budget_line}")
        decision = status.get("decision")
        if decision:
            state = decision_state(decision)
            earliest = datetime.fromtimestamp(decision["earliest"]).strftime("%H:%M:%S") if decision.get("earliest") else "待确认"
            conditions = decision_condition_text(decision, state, status.get("mode") or settings["mode"])
            self.summary.setText(self.summary.text() +
                                 f"<br><span style='color:{'#38BDF8' if state == 'active' else '#94A3B8'}'>"
                                 f"决策{escape(DECISION_STATES.get(state, state))} · {escape(str(decision.get('target', '')))}"
                                 f" · {escape(decision['reason'])} · 最早 {earliest} · {escape(conditions)}</span>")
        self.summary.setToolTip(schedule_description(settings))
        if status.get("alert_error"):
            self.alert_message.setText(status["alert_error"])
        if status.get("history_error"):
            self.summary.setText(self.summary.text() +
                                 "<br><span style='color:#F59E0B'>" +
                                 escape(str(status["history_error"])) + "</span>")
        if (status.get("use_observation") or {}).get("state") == "awaiting_usage":
            self.summary.setText(self.summary.text() +
                                 "<br><span style='color:#94A3B8'>切组后观察 · 等待可归属到主 key 的真实请求</span>")
        if (status.get("use_observation") or {}).get("state") == "output_observed":
            self.summary.setText(self.summary.text() +
                                 "<br><span style='color:#10B981'>切组后观察 · 已读取到主 key、当前分组和模型一致的输出记录</span>")
        if (status.get("use_observation") or {}).get("error"):
            self.summary.setText(self.summary.text() +
                                 "<br><span style='color:#F59E0B'>使用验证暂不可读取 · " +
                                 escape(status["use_observation"]["error"]) + "</span>")
        observation = status.get("use_observation") or {}
        if observation.get("message"):
            color = ("#10B981" if observation.get("state") == "rollback_confirmed" else
                     "#F59E0B" if observation.get("state") in ("rollback_recommended", "rollback_pending") else "#94A3B8")
            details = observation["message"]
            if observation.get("blockers"):
                details += " · " + " · ".join(observation["blockers"])
            self.summary.setText(self.summary.text() + f"<br><span style='color:{color}'>切后使用观察 · " +
                                 escape(details) + "</span>")
        full_status = self.summary.text()
        self.summary.setToolTip(full_status + "<br>" + escape(schedule_description(settings)))
        self.summary.setText(
            f"{main_binding}"
            f" &nbsp; {main_health} &nbsp; {activity}"
            f"<br><b style='color:#A9B9CE'>{configured_summary}</b> &nbsp; {test_binding}"
            f" &nbsp; <b style='color:#67D6FF'>{model}</b> &nbsp; {message}")
        self.summary.setMaximumHeight(60)
        self.status_details.setText(full_status)
        notice = status.get("history_error")
        if notice:
            self.summary.setText(self.summary.text() + " &nbsp; <b style='color:#F59E0B'>" + escape(str(notice)) + "</b>")
        busy = (self.controller.task is not None or self.controller.management_task is not None
                or self.controller.review_task is not None)
        manual_issue = manual_detection_issue(self.controller.config)
        position = self.controller.manual_position(group_id)
        title = "排队检测" if busy else "立即检测"
        if position is not None:
            title = f"排队第 {position} 位" if position else "检测中…"
        self.test.setText(title)
        self.test.setEnabled(position is None and not manual_issue and not self.controller._stopped)
        self.test.setToolTip(manual_issue or "手动任务优先，按所选项目并行检测，会产生 API 费用")
        self.review_button.setEnabled(bool(settings["key_id"]) and not busy)
        self.cancel_review.setEnabled(self.controller.review_task is not None and not self.controller.cancellation.is_set())
        self.review_message.setText(status.get("review_message", ""))
        for control in (self.refresh_keys, *self.group_buttons.values(), *self.group_combos.values()):
            control.setEnabled(not busy)
        if status.get("keys") and self._keys_loaded:
            self.controller.key_state["keys"] = status["keys"]
            for role in self.key_labels:
                self.update_selected_group(role, select_target=False)
        if not busy and not self._keys_loaded and self.isVisible():
            self.key_timer.start(0)
        scope = scope_for(settings, self.controller.config.get("aihub_email", ""))
        if self.record_scope != scope:
            self.record_scope = scope
            self.loaded_record = None
            self.rounds.blockSignals(True)
            self.rounds.clear()
            self.rounds.blockSignals(False)
            self.switch_view.clear()
            self.names = {}
            self.render_record()
        test = status.get("recent_test") or {}
        switch = status.get("recent_switch") or {}
        key = (scope, test.get("id"), test.get("status"), switch.get("at"), status.get("group_names"),
               status.get("group_id"), status.get("message"), status.get("history_revision"),
               test.get("review_version"), test.get("reviewed_at"), settings["score_threshold"], settings["map_score_threshold"])
        if self.task or key == self.history_key:
            return
        self.history_key = key
        store = self.controller.store
        self.task = BackgroundTask(lambda: (
            store.history(scope, test_limit=100, summary=True),
            store.group_names(scope)), self)
        self.history_request_scope = scope
        self.task.completed.connect(self.history_loaded)
        self.task.start()

    @pyqtSlot(object, str)
    def history_loaded(self, history, error):
        if self._closed or self.sender() is not self.task:
            return
        self.task.deleteLater()
        self.task = None
        settings = options(self.controller.config)
        current_scope = scope_for(settings, self.controller.config.get("aihub_email", ""))
        if self.history_request_scope != current_scope:
            self.history_key = None
            self.refresh(self.controller.status)
            return
        if error:
            self.history_key = None
            self.verdict.setText(escape(error))
            return
        (tests, switches), self.names = history
        self.loaded_record = None
        selected = self.rounds.currentData()
        selected_id = selected.get("id") if selected else None
        prior_latest = next((self.rounds.itemData(i) for i in range(self.rounds.count())
                             if self.rounds.itemData(i).get("group_id") == (selected or {}).get("group_id")), None)
        follow_latest = selected_id is None or (prior_latest and prior_latest["id"] == selected_id)
        self.rounds.blockSignals(True)
        self.rounds.clear()
        index = 0
        current_group = self.controller.status.get("group_id")
        selected_current = selected and selected.get("group_id") == current_group and not follow_latest
        matched_current = False
        for row in tests:
            at = datetime.fromtimestamp(row["started"]).strftime("%m-%d %H:%M")
            visual = visual_record(row)
            name = self.name_for(row["group_id"])
            kind = "" if visual else " · 旧版文字题"
            model = row["model"].removeprefix("gpt-")
            source = "手动" if row.get("manual") else "自动"
            outcome = presentation_status(row, self.preview_threshold.value(), self.preview_map_threshold.value())
            verdict_label = RESULT_LABELS.get(outcome, RESULT_LABELS["unknown"])[0]
            if row.get("payload_archived_at"):
                verdict_label += "（已归档原结论）"
            self.rounds.addItem(f"{at} · {name} · {model} · {source} · {verdict_label}{kind}", row)
            if not selected_current and not matched_current and row["group_id"] == current_group:
                index = self.rounds.count() - 1
                matched_current = True
            if selected_current and row["id"] == selected_id:
                index = self.rounds.count() - 1
        self.rounds.setCurrentIndex(index)
        self.rounds.blockSignals(False)
        confirmed = {}
        lines = []
        for row in switches:
            pair = (row["old_group"], row["new_group"])
            if row["status"] == "confirmed" and row.get("key_id") is None:
                confirmed[pair] = row["at"]
            elif (row.get("key_id") is None and row["status"] == "pending" and pair in confirmed
                  and 0 <= confirmed[pair] - row["at"] <= 120):
                confirmed.pop(pair)
                continue
            start = escape(self.name_for(pair[0]))
            end = escape(self.name_for(pair[1]))
            at = datetime.fromtimestamp(row["at"]).strftime("%m-%d %H:%M")
            outcomes = {"confirmed": '<b style="color:#4ade80">已确认</b>',
                        "superseded": '<span style="color:#94a3b8">已被后续操作替代</span>'}
            outcome = outcomes.get(row["status"], "待确认")
            reason = escape(row.get("reason") or "")
            role = {"main": "主 key", "test": "测试 key", "shared": "主／测试共用 key"}.get(
                row.get("key_role"), "角色未记录")
            identity = escape(role + (" · " + row["key_name"] if row.get("key_name") else ""))
            lines.append(f"{at} &nbsp; <b>{identity}</b> &nbsp; {start} → {end} &nbsp; {outcome} &nbsp; {reason}")
        self.switch_view.setHtml("<br>".join(lines) or "暂无切组记录")
        self.update_threshold_preview()
        self.render_record()

    def update_threshold_preview(self):
        threshold = self.preview_threshold.value()
        map_threshold = self.preview_map_threshold.value()
        passed, changed, unknown = 0, 0, 0
        for index in range(self.rounds.count()):
            row = self.rounds.itemData(index)
            assessed = preview_record(row, threshold, map_threshold)
            outcome = assessed["threshold_status"]
            passed += outcome == "passed"
            unknown += outcome == "inconclusive"
            changed += outcome != record_status(row)
            label, color = RESULT_LABELS.get(presentation_status(row, threshold, map_threshold), RESULT_LABELS["unknown"])
            self.rounds.setItemData(index, color, RESULT_COLOR_ROLE)
            self.rounds.setItemData(index, QColor(color), Qt.ForegroundRole)
            if row.get("payload_archived_at"):
                label += "（已归档原结论）"
            current = self.rounds.itemText(index)
            parts = current.split(" · ")
            if len(parts) >= 5:
                parts[4] = label
                self.rounds.setItemText(index, " · ".join(parts))
            self.rounds.setItemData(index, comparison_text(row, threshold, map_threshold) + "\n" + assessed["threshold_detail"], Qt.ToolTipRole)
        self.threshold_summary.setText(
            f"历史对照 · {threshold_text(threshold, map_threshold)} · 最近 {self.rounds.count()} 轮通过 {passed} 轮"
            f" · 无法判断 {unknown} 轮 · 与文字结论不同 {changed} 轮。")
        self.render_record()

    def name_for(self, group_id):
        return self.names.get(str(group_id), f"分组 #{group_id}")

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.render_record()

    def render_record(self):
        row = self.rounds.currentData()
        if row:
            identity = record_version(self.record_scope, row)
            if not self.loaded_record or self.loaded_record[0] != identity:
                if self.record_task is None:
                    scope, test_id = self.record_scope, row['id']
                    store = self.controller.store
                    self.record_task = BackgroundTask(
                        lambda: store.record(scope, test_id), self)
                    self.record_task.record_identity = identity
                    self.record_task.completed.connect(self._record_finished)
                    self.record_task.start()
                self.verdict.setText('正在读取所选检测记录…')
                self.legacy.clear()
                for preview in self.previews.values():
                    preview.clear()
                return
            row = self.loaded_record[1]
            if row is None:
                self.verdict.setText('记录无法读取，请重新选择或刷新')
                return
        visual = bool(row and visual_record(row))
        self.preview_row.setVisible(visual or not row)
        self.legacy.setVisible(bool(row) and not visual)
        threshold, map_threshold = self.preview_threshold.value(), self.preview_map_threshold.value()
        outcome = presentation_status(row, threshold, map_threshold) if row else None
        self.verdict.setText(
            f"历史记录 · <b>{escape(self.name_for(row['group_id']))}</b> · "
            f"{escape(row['model'].removeprefix('gpt-'))} · {result_html(outcome)} &nbsp; "
            f"{scores_html(row)}<br>{fingerprint_html(row)} · 括号内为参考库内置信度<br>检测时间 {datetime.fromtimestamp(row['started']).strftime('%Y-%m-%d %H:%M:%S')}"
            + (f" · 重评时间 {datetime.fromtimestamp(row['reviewed_at']).strftime('%Y-%m-%d %H:%M:%S')}"
               f" · 原结论 {result_html(row['status'])}" if row.get('reviewed_at') else "")
            + f"<br>{escape(row.get('review_detail') or row.get('detail') or '')}"
            + f"<br>{escape(comparison_text(row, threshold, map_threshold))}"
            + f"<br>{escape(preview_record(row, threshold, map_threshold)['threshold_detail'])}"
            + (f"<br>原检测记录 · {escape(row.get('detail') or '')}" if row.get('reviewed_at') else "")
            + "<br>" + routing_html(row, self.names)
            if row else "暂无检测记录")
        details_html = self.verdict.text()
        if row:
            stamp = datetime.fromtimestamp(row['started']).strftime('%m-%d %H:%M:%S')
            source = "手动" if row.get("manual") else "自动"
            self.verdict.setText(
                f"<b style='color:#67D6FF'>{escape(self.name_for(row['group_id']))}</b>"
                f" &nbsp; {result_html(outcome)}"
                f" &nbsp; <span style='color:#94A3B8'>{stamp} · {source} · {escape(row['model'])}</span> &nbsp; {fingerprint_html(row)}")
        self.record_details.setHtml(details_html)
        if row and not visual:
            self.legacy.setPlainText("旧图片与原始回答已清理，检测结论和费用记录已保留。" if row.get("payload_archived_at") else
                                    f"题目\n{row.get('prompt') or ''}\n\n"
                                     f"预期结果\n{row.get('expected') or ''}\n\n"
                                     f"原始回答\n{row.get('answer') or ''}")
            return
        results = history_object(row.get("answer")) if row else {}
        if results is None:
            self.verdict.setText(self.verdict.text() + " · 保存的图片内容无法读取")
            results = {}
        review = results.get("_review") if isinstance(results.get("_review"), dict) else {}
        for name, preview in self.previews.items():
            if row and row.get("payload_archived_at"):
                result = {**(row.get("score_evidence") or {}).get(name, {}),
                          "error": "图片已清理 · 历史结论和费用可查"}
            else:
                result = results.get(name) or {}
            if not isinstance(result, dict):
                result = {"error": "保存的图片内容无法读取"}
            if result.get("score") is None and review.get("error"):
                result = {**result, "assessment_error": review["error"]}
            self.render_drawing(name, preview, result)

    @pyqtSlot(object, str)
    def _record_finished(self, record, error):
        task = self.sender()
        if not self._closed and task is self.record_task:
            self.record_loaded(task.record_identity, record, error)

    def record_loaded(self, identity, record, error):
        self.record_task.deleteLater()
        self.record_task = None
        selected = self.rounds.currentData()
        current = (record_version(self.record_scope, selected)
                   if selected else None)
        if identity != current:
            self.render_record()
            return
        self.loaded_record = (identity, record if not error else None)
        self.render_record()

    def render_drawing(self, name, preview, result):
        preview.clear()
        title = self.preview_titles[name]
        assessment_error = str(result.get("assessment_error") or "")
        score_label = (f'<b style="color:#F59E0B">评分未完成</b>'
                       if result.get("score") is None and assessment_error else score_html(result.get("score")))
        title.setText(f"<b style='color:#67D6FF'>{name}</b> &nbsp; "
                      f"<span style='font-size:20px'>{score_label}</span>")
        title.setToolTip(str(result.get("reason") or result.get("error") or assessment_error or ""))
        assessment = score_label
        if result.get("reason"):
            assessment += " · " + escape(str(result["reason"]))
        if result.get("original_reason"):
            assessment += "<br>原复核 · " + escape(str(result["original_reason"]))
            assessment += " · " + score_html(result.get("original_score"))
        drawing, message = stored_drawing(result)
        if not drawing:
            preview.setHtml(assessment + "<br>" + escape(message))
            return
        preview.set_drawing(drawing)
        renderer = QSvgRenderer(QByteArray(drawing.encode("utf-8")))
        size = renderer.defaultSize()
        if not renderer.isValid() or size.isEmpty():
            preview.setPlainText("无法预览绘图")
            return
        available_width = min((self.width() - 80) // len(TASKS),
                              preview.viewport().width() - int(preview.document().documentMargin() * 2) - 4)
        size.scale(max(80, available_width), max(200, preview.viewport().height() - 18), Qt.KeepAspectRatio)
        image = QImage(size, QImage.Format_ARGB32_Premultiplied)
        image.fill(Qt.transparent)
        painter = QPainter(image)
        renderer.render(painter, QRectF(image.rect()))
        painter.end()
        cursor = preview.textCursor()
        preview.setToolTip(str(result.get("reason") or "") + "\n点击图片查看原图 · 滚轮缩放")
        block = cursor.blockFormat()
        block.setAlignment(Qt.AlignCenter)
        cursor.setBlockFormat(block)
        url = QUrl("iq-preview:result")
        preview.document().addResource(QTextDocument.ImageResource, url, image)
        fmt = QTextImageFormat()
        fmt.setName(url.toString())
        fmt.setWidth(size.width())
        fmt.setHeight(size.height())
        cursor.insertImage(fmt)
