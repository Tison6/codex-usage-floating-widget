"""Read-only, bounded-cost attribution for AIHub quality probes."""

from collections import OrderedDict
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import threading
import time


BEIJING = timezone(timedelta(hours=8))
WINDOWS = (("今日", "today"), ("24 小时", "24h"), ("7 天", "7d"))
STAGES = ("指纹", "地图", "骨架", "评分", "重试", "未归属")
_CACHE = OrderedDict()
_CACHE_LOCK = threading.Lock()
_CACHE_TTL = 300
_CACHE_LIMIT = 8
_MAX_PAGES = 100
_MAX_KEYS = 12


def _number(value):
    if isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if math.isfinite(result) and result >= 0 else None


def _timestamp(value):
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed.timestamp() if parsed.tzinfo else None
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _key_fingerprint(key_id):
    return hashlib.sha256(str(key_id).encode("utf-8")).hexdigest()[:12]


def _period_start(now, period):
    if period == "today":
        return datetime.fromtimestamp(now, BEIJING).replace(
            hour=0, minute=0, second=0, microsecond=0).timestamp()
    return now - (86400 if period == "24h" else 7 * 86400)


def _tests_and_reviews(store, scope, since):
    with store.connect() as connection:
        tests = connection.execute(
            "SELECT id,scope,group_id,model,started,finished,status,reserved,accounted,run_id,answer,expected "
            "FROM tests WHERE started>=? AND status!='cleared' "
            "AND (scope=? OR scope IN (SELECT scope FROM account_scopes WHERE account="
            "(SELECT account FROM account_scopes WHERE scope=?))) ORDER BY started LIMIT 5000",
            (since, scope, scope)).fetchall()
        reviews = connection.execute(
            "SELECT id,test_id,scope,started,finished,state,model,reserved,accounted FROM iq_reviews "
            "WHERE started>=? AND (scope=? OR scope IN (SELECT scope FROM account_scopes WHERE account="
            "(SELECT account FROM account_scopes WHERE scope=?))) ORDER BY started LIMIT 5000",
            (since, scope, scope)).fetchall()
        runs = {row[0]: row[1] for row in connection.execute(
            "SELECT id,payload FROM routing_runs WHERE id IN "
            "(SELECT DISTINCT run_id FROM tests WHERE started>=? AND run_id IS NOT NULL)", (since,))}
    # The compact answer already contains billing metadata alongside the asset references.
    return [dict(row) for row in tests], [dict(row) for row in reviews], runs


def _object(value):
    try:
        parsed = json.loads(value or "{}")
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _role_key(run_payload, group_id, source_key=None):
    roles = _object(run_payload).get("roles")
    if not isinstance(roles, dict):
        return None, None
    matches = []
    for role in ("main", "test"):
        value = roles.get(role)
        if not isinstance(value, dict):
            continue
        key_id = str(value.get("key_id") or "")
        if not key_id.isdecimal():
            continue
        before = value.get("before_group_id")
        after = value.get("after_group_id")
        if source_key is not None:
            if key_id == str(source_key):
                matches.append((key_id, role))
        elif str(before) == str(group_id) or str(after) == str(group_id):
            matches.append((key_id, role))
    key_ids = {key_id for key_id, _ in matches}
    if len(key_ids) != 1:
        return None, None
    key_id = next(iter(key_ids))
    roles = {role for matched_id, role in matches if matched_id == key_id}
    role = "shared" if len(roles) > 1 else next(iter(roles))
    return key_id, role


def _source(record, run_payloads, *, resumed=False):
    review = _object(record.get("answer")).get("_review")
    review = review if isinstance(review, dict) else {}
    group_id = record["group_id"]
    if review.get("binding_unconfirmed") or str(review.get("source_group_id", group_id)) != str(group_id):
        return None, None, None
    source_key = review.get("source_key_id")
    if resumed and review.get("review_key_id") is not None:
        group_id = review.get("review_group_id")
        source_key = review["review_key_id"]
    key_id, role = _role_key(run_payloads.get(record.get("run_id")), group_id, source_key)
    return key_id, role, str(group_id)


def _phases(record):
    answer = _object(record.get("answer"))
    started = record["started"]
    finished = record["finished"] or started
    fingerprint = answer.get("_fingerprint")
    if isinstance(fingerprint, dict) and not fingerprint.get("reused"):
        requested = fingerprint.get("requested_model") or record["model"]
        for billing in fingerprint.get("billings") or ():
            yield "指纹", requested, started, finished, billing
        for billing in fingerprint.get("extra_billings") or ():
            yield "重试", requested, started, finished, billing
    tasks = (("世界地图", "地图"), ("人体骨架", "骨架"))
    planned = _object(record.get("expected"))
    if planned.get("fingerprint_only") or record.get("status") == "fingerprint":
        return
    single_task = planned.get("single_task")
    if single_task in ("世界地图", "人体骨架"):
        tasks = tuple(task for task in tasks if task[0] == single_task)
    for name, stage in tasks:
        result = answer.get(name)
        if isinstance(result, dict):
            yield stage, record["model"], started, finished, result.get("billing", "unknown")
            for billing in result.get("extra_billings") or ():
                yield "重试", record["model"], started, finished, billing
            if result.get("correction_billing"):
                yield "重试", record["model"], started, finished, result["correction_billing"]
    review = answer.get("_review")
    if isinstance(review, dict) and "billing" in review:
        model = review.get("model") or record["model"]
        yield "评分", model, started, finished, review["billing"]
        for billing in review.get("extra_billings") or ():
            yield "评分重试", model, started, finished, billing


def _fetch_bills(api, key_ids, now, since, cancelled):
    bills = []
    start_date = datetime.fromtimestamp(since, BEIJING).date().isoformat()
    end_date = datetime.fromtimestamp(now, BEIJING).date().isoformat()
    for key_id in key_ids[:_MAX_KEYS]:
        for page in range(1, _MAX_PAGES + 1):
            if cancelled():
                raise RuntimeError("费用读取已取消")
            payload = api.request("GET", "/usage", params={
                "page": page, "page_size": 100, "api_key_id": int(key_id),
                "start_date": start_date, "end_date": end_date})
            rows = payload.get("items") if isinstance(payload, dict) else payload
            if not isinstance(rows, list):
                raise ValueError("AIHub 用量账单格式异常")
            bills.extend(row for row in rows if isinstance(row, dict))
            pages = int(payload.get("pages") or 1) if isinstance(payload, dict) else 1
            if pages < 1 or pages > _MAX_PAGES:
                raise ValueError("AIHub 账单页数超过单次安全读取上限")
            if page >= pages:
                break
    return bills


def _assign(bills, records, run_payloads, reviews, since, now):
    windows = {label: {stage: {"usd": 0.0, "count": 0} for stage in STAGES}
               for label, _ in WINDOWS}
    estimated = {label: {stage: 0.0 for stage in STAGES} for label, _ in WINDOWS}
    estimated_samples = {label: {stage: 0 for stage in STAGES} for label, _ in WINDOWS}
    candidates = []
    eligible_keys = set()
    attempts = {}
    for record in records:
        run_key, role, group = _source(record, run_payloads)
        # The active main key is omitted unless the saved routing run proves the request used it.
        if run_key is None:
            continue
        key_id = run_key
        eligible_keys.add(key_id)
        start = max(record["started"], since)
        end = min(record.get("finished") or record["started"], now)
        if end < start:
            continue
        phases = [phase for phase in _phases(record) if phase[-1] in ("received", "unknown")]
        attempt_key = (record.get("run_id") or ("test", record["id"]), record["group_id"])
        attempts[attempt_key] = attempts.get(attempt_key, 0) + 1
        retry = attempts[attempt_key] > 1
        chargeable = ["重试" if retry or phase == "评分重试" else phase for phase, *_ in phases]
        for stage, (phase, model, phase_start, phase_end, _) in zip(chargeable, phases):
            origin = (run_key, role, group)
            if phase in ("评分", "评分重试"):
                origin = _source(record, run_payloads, resumed=True)
            source_key, source_role, source_group = origin
            if source_key:
                eligible_keys.add(source_key)
                candidates.append((source_key, source_group, str(model),
                                   max(start, phase_start), min(end, phase_end), stage, source_role))
        for label, period in WINDOWS:
            left = max(start, _period_start(now, period))
            if left > end:
                continue
            accounted = record.get("accounted")
            if accounted is None:
                accounted = record.get("reserved")
            if accounted is not None and chargeable:
                per_request = float(accounted or 0) / len(chargeable)
                for stage in chargeable:
                    estimated_samples[label][stage] += 1
                    estimated[label][stage] += per_request
    # A review can belong to a key only through its saved parent test's routing run.
    record_by_id = {record["id"]: record for record in records}
    for review in reviews:
        parent = record_by_id.get(review["test_id"])
        if not parent:
            continue
        key_id, role, group = _source(parent, run_payloads)
        if key_id is None:
            continue
        eligible_keys.add(key_id)
        if review["state"] not in ("completed", "failed"):
            continue
        candidates.append((key_id, group, str(review.get("model") or parent["model"]),
                           review["started"], review.get("finished") or review["started"],
                           "评分", role))
        amount = review.get("accounted")
        if amount is None:
            amount = review.get("reserved")
        for label, period in WINDOWS:
            if amount is not None and max(since, _period_start(now, period)) <= review["started"] <= now:
                estimated[label]["评分"] += float(amount)
                estimated_samples[label]["评分"] += 1
    matched_ids = set()
    for bill in bills:
        key_id = str(bill.get("api_key_id", ""))
        at = _timestamp(bill.get("created_at"))
        cost = _number(bill.get("actual_cost"))
        if key_id not in eligible_keys or at is None or cost is None or not since <= at <= now:
            continue
        matches = [item for item in candidates if item[0] == key_id and item[1] == str(bill.get("group_id"))
                   and item[2] == str(bill.get("model")) and item[3] <= at <= item[4]]
        if not matches:
            # Ordinary main-key usage has no locally recorded probe window and stays out.
            continue
        unique_stages = {item[5] for item in matches}
        roles = {item[6] for item in matches}
        stage = (next(iter(unique_stages)) if len(unique_stages) == 1 and roles == {"test"}
                 else "未归属")
        identifier = bill.get("request_id") or bill.get("id")
        identity = str(identifier) if identifier is not None else f"{key_id}:{at}:{cost}:{bill.get('model')}"
        if identity in matched_ids:
            continue
        matched_ids.add(identity)
        for label, period in WINDOWS:
            if at >= _period_start(now, period):
                cell = windows[label][stage]
                cell["usd"] += cost
                cell["count"] += 1
    return windows, estimated, estimated_samples


def build_report(config, store, now=None, cancelled=lambda: False):
    """Read bounded /usage pages and local probe history without mutating account data."""
    from core.aihub_automation import AccountAPI, AutomationError, options, scope_for
    from core.credential_store import read_password

    now = time.time() if now is None else now
    settings = options(config)
    main_id = str(settings.get("main_key_id") or settings.get("key_id") or "")
    test_id = str(settings.get("key_id") or "")
    key_ids = list(dict.fromkeys(value for value in (main_id, test_id) if value))
    if not key_ids or not config.get("aihub_email"):
        raise AutomationError("请先配置 AIHub 账号与主 key 或检测 key")
    scope = scope_for(settings, config["aihub_email"])
    since = now - 7 * 86400
    records, reviews, run_payloads = _tests_and_reviews(store, scope, since)
    for record in records:
        for resumed in (False, True):
            key_id, _, _ = _source(record, run_payloads, resumed=resumed)
            if key_id and key_id not in key_ids:
                key_ids.append(key_id)
    key_ids = key_ids[:_MAX_KEYS]
    password = read_password(settings["base_url"], config["aihub_email"])
    if not password:
        raise AutomationError("AIHub 登录凭据不可用")
    api = AccountAPI(settings["base_url"], config["aihub_email"], password)
    try:
        bills = _fetch_bills(api, key_ids, now, since, cancelled)
        live_keys = {str(key.get("id")): key for key in api.keys() if isinstance(key, dict)}
        for key_id in key_ids:
            if key_id not in live_keys:
                raise AutomationError("所选 key 已不可读取，无法核对费用")
        windows, estimated, estimated_samples = _assign(
            bills, records, run_payloads, reviews, since, now)
    finally:
        api.close()
    return {"as_of": now, "timezone": "Asia/Shanghai", "currency": "USD",
            "source": "AIHub /usage 实际扣费与本地检测预留/记账估值分开统计。估值按记录的计费请求数平均分配。",
            "keys": [{"key_ref": _key_fingerprint(key_id),
                      "role": "当前主 key" if key_id == main_id else "当前检测 key" if key_id == test_id else "历史检测 key"}
                     for key_id in key_ids], "windows": windows, "estimated": estimated,
            "estimated_samples": estimated_samples,
            "limits": {"max_pages_per_key": _MAX_PAGES, "max_keys": _MAX_KEYS}}


def cached_report(config, store, cancelled=lambda: False):
    """Return a bounded in-memory snapshot, refreshing after five minutes."""
    from core.aihub_automation import options

    settings = options(config)
    identity = hashlib.sha256((str(settings["base_url"]) + "\n" + str(config.get("aihub_email", "")) +
                               "\n" + str(settings.get("main_key_id")) + "\n" +
                               str(settings.get("key_id"))).encode()).hexdigest()
    now = time.time()
    with _CACHE_LOCK:
        cached = _CACHE.get(identity)
        if cached and now - cached[0] < _CACHE_TTL:
            _CACHE.move_to_end(identity)
            return cached[1]
    report = build_report(config, store, now, cancelled)
    if not cancelled():
        with _CACHE_LOCK:
            _CACHE[identity] = (now, report)
            _CACHE.move_to_end(identity)
            while len(_CACHE) > _CACHE_LIMIT:
                _CACHE.popitem(last=False)
    return report
