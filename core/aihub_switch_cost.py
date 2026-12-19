"""Observe cache rebuild costs using attributable bills and explicit model evidence."""

from datetime import datetime
import hashlib
import math
from statistics import mean
import time


TOKEN_FIELDS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens")
COST_FIELDS = ("input_cost", "output_cost", "cache_read_cost", "cache_creation_cost")


def number(value):
    if isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    return result if math.isfinite(result) and result >= 0 else None


def same_price(left, right):
    return math.isclose(left, right, rel_tol=0.00001, abs_tol=0.000000001)


def attributed_bills(rows, key_id, group_id, model, now):
    bills = {}
    rejected = 0
    for row in rows:
        if not isinstance(row, dict) or (
                str(row.get("api_key_id")) != str(key_id)
                or str(row.get("group_id")) != str(group_id) or row.get("model") != model):
            continue
        try:
            timestamp = datetime.fromisoformat(str(row.get("created_at", "")).replace("Z", "+00:00"))
            at = timestamp.timestamp() if timestamp.tzinfo is not None else 0
        except (ValueError, TypeError, OverflowError, OSError):
            at = 0
        values = {field: number(row.get(field)) for field in TOKEN_FIELDS + COST_FIELDS + (
            "total_cost", "actual_cost", "rate_multiplier")}
        invalid = (not now - 7 * 86400 <= at <= now or any(value is None for value in values.values())
                   or row.get("billing_mode") != "token" or row.get("long_context_billing_applied") is not False
                   or any(number(row.get(field, 0)) != 0 for field in (
                       "image_count", "image_input_cost", "image_output_cost")))
        identifier = row.get("request_id") or row.get("id")
        if invalid or identifier is None:
            rejected += 1
            continue
        if (any(values[field] != int(values[field]) for field in TOKEN_FIELDS)
                or not same_price(sum(values[field] for field in COST_FIELDS), values["total_cost"])
                or not same_price(values["total_cost"] * values["rate_multiplier"], values["actual_cost"])):
            rejected += 1
            continue
        identity = hashlib.sha256(str(identifier).encode()).hexdigest()
        bill = {**values, "at": at}
        if identity in bills and bills[identity] != bill:
            bills[identity] = None
        elif identity not in bills:
            bills[identity] = bill
    return [bill for bill in bills.values() if bill is not None], rejected


def unit_price(bills, token_field, cost_field):
    rates = [bill[cost_field] / bill[token_field] for bill in bills if bill[token_field] > 0]
    if not rates or any(not math.isclose(rate, rates[0], rel_tol=0.00001, abs_tol=1e-12) for rate in rates):
        return None
    return mean(rates)


def break_even(cold, new, old):
    if old <= new:
        return None
    return max(1, math.ceil(max(0, cold - new) / (old - new) - 1e-10))


def analyze_cost(rows, key_id, group_id, model, candidate, now=None):
    now = time.time() if now is None else now
    bills, rejected = attributed_bills(rows, key_id, group_id, model, now)
    report = {"version": 1, "at": now, "source": "AIHub /usage，主 key 最近 100 条，最多七天",
              "group_id": group_id, "model": model, "candidate": candidate.get("code"),
              "candidate_group_id": candidate.get("group_id"), "sample_count": len(bills),
              "excluded_count": rejected, "missing": [], "scenarios": []}
    if not bills:
        report["missing"].append("当前主 key、分组和模型的可核对 token 账单")
        return report
    report.update(sample_start=min(bill["at"] for bill in bills), sample_end=max(bill["at"] for bill in bills),
                  observed_average=mean(bill["actual_cost"] for bill in bills))
    ordinary = [bill for bill in bills if bill["cache_read_tokens"] == bill["cache_creation_tokens"] == 0]
    input_price = unit_price(ordinary, "input_tokens", "input_cost")
    output_price = unit_price(bills, "output_tokens", "output_cost")
    read_price = unit_price(bills, "cache_read_tokens", "cache_read_cost")
    write_price = unit_price(bills, "cache_creation_tokens", "cache_creation_cost")
    if input_price is None or input_price <= 0:
        report["missing"].append("同模型未缓存账单的稳定输入单价")
    if output_price is None:
        report["missing"].append("同模型账单的稳定输出单价")
    target_multiplier = number(candidate.get("rate_multiplier"))
    target_cache = number(candidate.get("cache_hit_val")) if candidate.get("has_cache_rate") else None
    if candidate.get("reference_model") != model:
        report["missing"].append("候选分组与检测模型一致的参考数据")
    if target_multiplier is None:
        report["missing"].append("候选分组当前标称倍率")
    if target_cache is None or target_cache > 100:
        report["missing"].append("候选分组同模型的一小时实测缓存率")
    elif target_cache > 0 and read_price is None:
        report["missing"].append("同模型账单的稳定缓存读取单价")
    if report["missing"]:
        return report
    inputs = []
    for bill in bills:
        cached = bill["cache_read_tokens"] + bill["cache_creation_tokens"]
        exclusive = same_price(bill["input_tokens"] * input_price, bill["input_cost"])
        inclusive = (bill["input_tokens"] >= cached and same_price(
            (bill["input_tokens"] - cached) * input_price, bill["input_cost"]))
        if not exclusive and not inclusive:
            report["missing"].append("输入 token 是否包含缓存的可核对账单口径")
            return report
        inputs.append(bill["input_tokens"] + cached if exclusive else bill["input_tokens"])
    if any(not same_price(bill["rate_multiplier"], bills[0]["rate_multiplier"]) for bill in bills):
        report["missing"].append("主分组同一倍率的稳定账单样本")
        return report
    total_input = mean(inputs)
    output = mean(bill["output_tokens"] for bill in bills)
    if total_input <= 0:
        report["missing"].append("主 key 的有效输入 token 样本")
        return report
    hit = target_cache / 100
    old = report["observed_average"]
    new = (total_input * ((1 - hit) * input_price + hit * (read_price or 0))
           + output * output_price) * target_multiplier
    cold = (total_input * input_price + output * output_price) * target_multiplier
    report.update(average_input_tokens=total_input, average_output_tokens=output,
                  observed_cache_percent=sum(bill["cache_read_tokens"] for bill in bills) / sum(inputs) * 100,
                  target_cache_percent=target_cache, old_steady_cost=old, new_steady_cost=new,
                  saving_per_round=old - new, rates_per_million={
                      "input": input_price * 1e6, "output": output_price * 1e6,
                      "cache_read": read_price * 1e6 if read_price is not None else None,
                      "cache_write": write_price * 1e6 if write_price is not None else None})
    report["scenarios"].append({"label": "首轮按普通未命中输入计费", "cold_cost": cold,
                                "rebuild_increment": cold - new, "rounds": break_even(cold, new, old)})
    if write_price is not None:
        cold_write = (total_input * write_price + output * output_price) * target_multiplier
        report["scenarios"].append({"label": "首轮全部按已观测缓存写入单价计费", "cold_cost": cold_write,
                                    "rebuild_increment": cold_write - new,
                                    "rounds": break_even(cold_write, new, old)})
    else:
        report["missing"].append("缓存写入单价及期限，当前只显示普通未命中计费情景")
    report["assumptions"] = ["新旧分组使用同模型、同基础单价和相同平均 token 量",
                             "候选稳态采用官网同模型一小时缓存率，后续命中率可能变化",
                             "候选稳态未命中量按普通输入价格估算，额外写入费用依账单另核",
                             "回本轮数包含切换后的第一轮，无法节省时显示不回本",
                             "未取得会话缓存失效证据，观察结果供核对费用"]
    return report


def load_observation(config, snapshot, candidate, store):
    from core.aihub_automation import AccountAPI, AutomationError, options, scope_for
    from core.credential_store import read_password

    settings = options(config)
    key_id = settings["main_key_id"] or settings["key_id"]
    if not key_id or not settings["model"]:
        raise AutomationError("请先在设置中选择主 key 与检测模型")
    email = config.get("aihub_email", "")
    password = read_password(settings["base_url"], email) or config.get("aihub_password", "")
    api = AccountAPI(settings["base_url"], email, password)
    try:
        key = next((key for key in api.keys() if str(key["id"]) == str(key_id)), None)
        if not key or key.get("group_id") is None:
            raise AutomationError("无法读取主 key 当前分组，请刷新后重试")
        data = api.request("GET", "/usage", params={"page": 1, "page_size": 100, "api_key_id": int(key_id)})
        rows = data.get("items") if isinstance(data, dict) else data
        if not isinstance(rows, list):
            raise AutomationError("AIHub 用量账单格式异常")
        live_key = next((item for item in api.keys() if str(item["id"]) == str(key_id)), None)
        if not live_key or str(live_key.get("group_id")) != str(key["group_id"]):
            raise AutomationError("读取期间主 key 分组已变化，请重新读取费用观察")
        report = analyze_cost(rows, key_id, key["group_id"], settings["model"], candidate)
        report["group"] = next((row["code"] for row in snapshot.get("all_providers", [])
                                if str(row.get("group_id")) == str(key["group_id"])), str(key["group_id"]))
        scope = scope_for(settings, email)
        report["main_key_ref"] = hashlib.sha256(f"{scope}\n{key_id}".encode()).hexdigest()
        report["reference_fetched_at"] = snapshot.get("fetched_at")
        report["reference_stale"] = bool(snapshot.get("stale") or snapshot.get("warning") or snapshot.get("error"))
        store.record_cost_observation(scope, report)
        return report
    finally:
        api.close()
