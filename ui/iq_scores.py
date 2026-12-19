"""Consistent numeric scores and non-destructive policy comparisons."""

from html import escape
from datetime import datetime

from PyQt5.QtCore import Qt
from PyQt5.QtGui import QColor, QPainter
from PyQt5.QtWidgets import QComboBox, QStyledItemDelegate, QStyle, QStyleOptionComboBox

from core.aihub_visual_review import MAP_SCORE_THRESHOLD, score_assessment, valid_score
from core.aihub_quality import TASK_NAMES, parse_drawing, python_drawing, single_task_name
from core.iq_history_review import preview_record


RESULT_COLOR_ROLE = Qt.UserRole + 1


def fingerprint_display(record):
    """Return a compact marker, color and plain text for one historical round."""
    evidence = (record or {}).get("fingerprint")
    if not isinstance(evidence, dict):
        return "–", "#64748B", "未检测"
    status = evidence.get("status")
    model = evidence.get("prediction")
    requested = evidence.get("requested_model") or record.get("model")
    confidence = evidence.get("confidence")
    if status == "scored" and model:
        if type(confidence) in (int, float) and 0 <= confidence <= 1:
            if evidence.get("in_reference") is False:
                return "?", "#F59E0B", f"{model}（{confidence:.1%}）· 请求模型未入库"
            if not requested:
                return "?", "#F59E0B", f"{model}（{confidence:.1%}）· 请求模型未知"
            matches = model == requested
            return ("✓" if matches else "×", "#10B981" if matches else "#F87171",
                    f"{model}（{confidence:.1%}）")
        return "?", "#F59E0B", f"{model}（置信度不可用）"
    if not status:
        return "–", "#64748B", "未检测"
    messages = {
        "partial": f"有效样本 {evidence.get('used_outputs', 0)}/3，置信度不可用",
        "unscorable": "有效样本不足", "not_model": "数字序列缺少模型特征",
        "missing_sdk": "缺少 lmfpd 组件", "unavailable": "参考库不可用",
        "analysis_failed": "本地分析失败", "timeout": "采样超时",
        "restricted": "当前密钥未授权此指纹模型",
        "request_failed": "采样失败", "cancelled": "已取消", "unconfirmed": "分组归属未确认",
    }
    detail = messages.get(status, "无法判断")
    if status == "partial" and model and evidence.get("used_outputs"):
        detail = f"{model} · {detail}"
    if evidence.get("error_code"):
        detail += " · " + str(evidence["error_code"])
    return "?", "#F59E0B", detail


def fingerprint_html(record):
    icon, color, text = fingerprint_display(record)
    requested = ((record or {}).get("fingerprint") or {}).get("requested_model")
    label = "指纹"
    if requested and requested != record.get("model"):
        label += " " + escape(requested.removeprefix("gpt-"))
    return f'<b style="color:{color}">{label} {icon} {escape(text)}</b>'


def paint_result_dot(painter, rectangle, color):
    if not color:
        return
    painter.save()
    painter.setRenderHint(QPainter.Antialiasing)
    painter.setPen(Qt.NoPen)
    painter.setBrush(QColor(color))
    painter.drawEllipse(rectangle.right() - 13, rectangle.center().y() - 4, 8, 8)
    painter.restore()


class ResultDelegate(QStyledItemDelegate):
    def paint(self, painter, option, index):
        text_option = type(option)(option)
        text_option.rect.adjust(0, 0, -18, 0)
        super().paint(painter, text_option, index)
        paint_result_dot(painter, option.rect, index.data(RESULT_COLOR_ROLE))


class ResultComboBox(QComboBox):
    def paintEvent(self, event):
        painter = QPainter(self)
        option = QStyleOptionComboBox()
        self.initStyleOption(option)
        self.style().drawComplexControl(QStyle.CC_ComboBox, option, painter, self)
        field = self.style().subControlRect(QStyle.CC_ComboBox, option, QStyle.SC_ComboBoxEditField, self)
        option.rect = field.adjusted(0, 0, -18, 0)
        color = self.currentData(RESULT_COLOR_ROLE)
        if color and self.isEnabled():
            painter.setPen(QColor(color))
            text = painter.fontMetrics().elidedText(option.currentText, Qt.ElideRight, option.rect.width())
            painter.drawText(option.rect, Qt.AlignVCenter | Qt.AlignLeft, text)
        else:
            self.style().drawControl(QStyle.CE_ComboBoxLabel, option, painter, self)
        paint_result_dot(painter, field, self.currentData(RESULT_COLOR_ROLE))


def score_color(value):
    if not valid_score(value):
        return "#94a3b8"
    red, yellow, green = (248, 113, 113), (250, 204, 21), (74, 222, 128)
    start, end = (red, yellow) if value <= 50 else (yellow, green)
    fraction = value / 50 if value <= 50 else (value - 50) / 50
    channels = [round(a + (b - a) * fraction) for a, b in zip(start, end)]
    return "#" + "".join(f"{channel:02x}" for channel in channels)


def score_text(value):
    return f"{value:g} 分" if valid_score(value) else "暂无评分"


def score_html(value):
    return f'<b style="color:{score_color(value)}">{score_text(value)}</b>'


def _threshold_status(record, threshold, single_task, map_threshold):
    if not single_task:
        return preview_record(record, threshold, map_threshold)["threshold_status"]
    evidence = {**(record.get("score_evidence") or {}), "_review": {"single_task": single_task}}
    return score_assessment(evidence, threshold, record.get("score_review_completed", False),
                            map_threshold=map_threshold)["status"]


def record_status(record, threshold=None, map_threshold=MAP_SCORE_THRESHOLD):
    if record.get("status") == "running":
        return "running"
    if record.get("payload_archived_at"):
        return record.get("review_status") or record.get("status", "unknown")
    if threshold is not None:
        return _threshold_status(record, threshold, single_task_name(record.get("expected")), map_threshold)
    return record.get("review_status") or record.get("status") or record.get("text_status", "unknown")


def scores_html(record):
    scores = record.get("scores") or {}
    single_task = single_task_name(record.get("expected"))
    if single_task:
        return " · ".join(f"{name} " + (score_html(scores.get(name)) if name == single_task else "本轮未测")
                          for name in TASK_NAMES)
    return " · ".join(f"{name} {score_html(scores[name])}" for name in TASK_NAMES if name in scores)


def presentation_status(record, threshold=None, map_threshold=MAP_SCORE_THRESHOLD):
    status = record_status(record, threshold, map_threshold)
    return "inconclusive" if status == "unknown" else status


def stored_drawing(item):
    """Return a validated picture or the most specific failure already recorded."""
    if not isinstance(item, dict):
        return "", "记录无法读取"
    source = item.get("svg") or item.get("raw_output")
    if source and (item.get("svg") or not item.get("error")):
        try:
            return parse_drawing(source, False)[1], ""
        except (ValueError, TypeError):
            return "", "保存的图片无法读取"
    if item.get("error_code") == "drawing_format" and python_drawing(item.get("raw_output")):
        return "", "旧版已收到绘图代码，当轮未生成图片"
    return "", item.get("error") or "未返回图片"


def record_version(scope, record):
    return (scope, record["id"], record.get("finished"), record["status"],
            record.get("review_version"), record.get("reviewed_at"), record.get("routing_updated"))


def routing_html(record, names):
    run = record.get("routing_run")
    if not run:
        return '<span style="color:#94a3b8">本轮主 key／测试 key 操作归属未记录，无法核对</span>'
    at = datetime.fromtimestamp(run["started"]).strftime("%m-%d %H:%M:%S")
    names = {**names, **run.get("group_names", {})}
    lines = [f'<b style="color:#67d6ff">本次巡检执行记录 · {at}</b>']
    details = run.get("detail") or {}
    for role, label in (("main", "主 key"), ("test", "测试 key")):
        identity = run.get("roles", {}).get(role)
        if not identity:
            lines.append(f'{label} · <span style="color:#94a3b8">身份未记录</span>')
            continue
        events = [event for event in run.get("switches", []) if event.get("key_id") == identity["key_id"]]
        prefix = f'{label} {escape(identity["name"])}'
        before = identity.get("before_group_id")
        after = identity.get("after_group_id")
        def group(value):
            return escape(names.get(str(value), f"分组 #{value}") if value is not None else "待读取")
        if events:
            states = {"confirmed": ("已切换并确认", "#4ade80"), "pending": ("已提交，待确认", "#fbbf24"),
                      "cancelled": ("未发送，已取消", "#94a3b8"), "superseded": ("已被后续操作替代", "#94a3b8")}
            for event in events:
                text, color = states.get(event.get("status"), ("结果待核对", "#94a3b8"))
                reason = escape(event.get("reason") or "")
                lines.append(f'{prefix} · {group(event["old_group"])} → {group(event["new_group"])} '
                             f'<b style="color:{color}">{text}</b> · {reason}')
        elif after is None:
            lines.append(f'{prefix} · 起始 {group(before)} · <span style="color:#94a3b8">最终分组待读取</span>')
        elif str(before) != str(after):
            lines.append(f'{prefix} · {group(before)} → {group(after)} · '
                         '<span style="color:#fbbf24">绑定发生变化，操作来源未记录</span>')
        else:
            reason = details.get(role, "本次巡检未提交切组") if isinstance(details, dict) else str(details)
            lines.append(f'{prefix} · {group(after)} · <b style="color:#94a3b8">未切换</b> · {escape(reason)}')
    return "<br>".join(lines)


def threshold_text(threshold, map_threshold=MAP_SCORE_THRESHOLD):
    return f"地图 ≥ {map_threshold:g} 分 · 骨架 ≥ {threshold:g} 分"


def comparison_text(record, threshold, map_threshold=MAP_SCORE_THRESHOLD):
    labels = {"passed": "通过", "failed": "未通过", "partial": "部分通过",
              "inconclusive": "无法判断", "unknown": "无法判断", "running": "检测中"}
    single_task = single_task_name(record.get("expected"))
    if single_task:
        other_task = next(name for name in TASK_NAMES if name != single_task)
        minimum = map_threshold if single_task == "世界地图" else threshold
        rule = f"{single_task} ≥ {minimum:g} 分即通过 · {other_task} 本轮未测"
    else:
        rule = f"{threshold_text(threshold, map_threshold)} · 两题均达标才通过"
    status = _threshold_status(record, threshold, single_task, map_threshold)
    text = f"{rule} · {labels.get(status, '无法判断')} · 原检测 {labels.get(record.get('status'), '无法判断')}"
    if record.get("review_status") or record.get("text_status"):
        text += " · 文字复核 " + labels.get(record.get("review_status") or record.get("text_status"), "无法判断")
    if record.get("score_review_version") and not record.get("score_review_current"):
        text = "旧版评分，待按当前标准重评 · " + text
    if record.get("payload_archived_at"):
        text = ("图片已清理 · 历史结论 " + labels.get(record_status(record), "无法判断")
                + " · 当前门槛无法重新核验 · " + text)
    return text
