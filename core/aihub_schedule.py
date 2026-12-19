"""Build one independently due task per provider, with no network or database I/O."""
import math
import random

from core.aihub_client import corrected_multiplier


BANDS = ("low", "normal", "high")
IMAGES = ("map", "skeleton")
SCHEDULE_DEFAULTS = {
    f"{band}_{field}": minutes
    for field, values in {
        "image_minutes": (60, 30, 10),
        "standby_fp_minutes": (40, 20, 10),
        "standby_image_minutes": (90, 40, 20),
        "fp_ttl": (60, 30, 15),
        "recent_ttl": (120, 60, 30),
        "image_ttl": (240, 120, 60),
        "monitor_seconds": (30, 5, 5),
    }.items()
    for band, minutes in zip(BANDS, values)
}


def frequency(state, settings, calls, now):
    desired = "high" if calls >= settings["high_frequency_count"] else "normal" if calls >= 5 else "low"
    previous = state.get("probe_band", desired)
    if previous in BANDS and BANDS.index(desired) < BANDS.index(previous):
        since = state.setdefault("slower_since", now)
        if now - since < 300:
            return previous
    state.pop("slower_since", None)
    state["probe_band"] = desired
    return desired


def last_attempt(evidence, item):
    part = evidence.get(item) or {}
    return part.get("last_attempt_at") or part.get("at") or 0


def next_image(evidence):
    for name in IMAGES:
        if evidence.get(name, {}).get("status") == "failed":
            return name
    dates = [last_attempt(evidence, name) for name in IMAGES]
    if dates[0] == dates[1]:
        return random.choice(IMAGES)
    return IMAGES[dates.index(min(dates))]


def drawing_model(settings, band, main):
    if main and band == "high":
        return settings["high_probe_model"] or settings["fingerprint_model"] or settings["model"]
    return settings["model"]


def candidate_price(row):
    price = corrected_multiplier(row)
    return price if price is not None and price > 0 else math.inf


def best_standby(rows, evidence, qualification="eligible"):
    qualified = (row for row in rows if evidence.get(str(row["group_id"]), {}).get(qualification))
    return min(qualified, key=candidate_price, default=None)


def job(row, items, model, reason, *, main=False):
    return {"group": row["code"], "group_id": row["group_id"], "items": list(items),
            "model": model, "reason": reason, "state": "排队中", "main": main}


def maintenance(row, evidence, settings, band, now, main):
    model = drawing_model(settings, band, main)
    fp_minutes = settings[band + ("_interval_minutes" if main else "_standby_fp_minutes")]
    image_minutes = settings[band + ("_image_minutes" if main else "_standby_image_minutes")]
    items = []
    fp_at = last_attempt(evidence, "fingerprint")
    if not fp_at or now - fp_at >= min(fp_minutes, settings[band + "_fp_ttl"]) * 60:
        items.append("fingerprint")
    last_image = max((last_attempt(evidence, name) for name in IMAGES
                      if not main or evidence.get(name, {}).get("model") == model), default=0)
    image_minutes = min(image_minutes, settings[band + "_recent_ttl"], settings[band + "_image_ttl"])
    if not last_image or now - last_image >= image_minutes * 60:
        items.append(next_image(evidence))
    if items:
        if items == ["fingerprint"]:
            model = settings["fingerprint_model"] or settings["model"]
        return job(row, items, model, "主组巡检" if main else "备用维护", main=main)


def plan(rows, evidence, main_id, settings, band, now, emergency=False):
    patrol = settings["mode"] == "patrol"
    others = [row for row in rows if str(row["group_id"]) != str(main_id)]
    def record(row):
        return evidence.get(str(row["group_id"]), {})
    standby = best_standby(others, evidence)
    waiting = []
    if not patrol:
        main_row = next((row for row in rows if str(row["group_id"]) == str(main_id)), None)
        if emergency and main_row and record(main_row).get("failed"):
            data = record(main_row)
            failed = [key for key in ("fingerprint", *IMAGES)
                      if data[key]["status"] == "failed" and now - last_attempt(data, key) >= 600]
            if failed:
                model = drawing_model(settings, band, True)
                if failed == ["fingerprint"]:
                    model = settings["fingerprint_model"] or settings["model"]
                waiting.append(job(main_row, failed, model,
                                   "主组降智后复检", main=True))
        elif main_row and (not emergency or not standby):
            task = maintenance(main_row, record(main_row), settings, band, now, True)
            if task:
                waiting.append(task)
        if standby and not emergency:
            task = maintenance(standby, record(standby), settings, band, now, False)
            if task:
                waiting.append(task)
    deferred = []
    patrol_fingerprints = []
    patrol_audits = []
    for rank, row in enumerate(others):
        if row is standby and not patrol:
            continue
        data = record(row)
        fp_at = last_attempt(data, "fingerprint")
        image_at = max(last_attempt(data, k) for k in IMAGES)
        fp = data.get("fingerprint", {})
        if data.get("failed") and not patrol:
            failed = [name for name in ("fingerprint", *IMAGES)
                      if data[name]["status"] == "failed"]
            if any(now - last_attempt(data, name) < 600 for name in failed):
                continue
            model = settings["model"] if any(k in IMAGES for k in failed) else settings["fingerprint_model"] or settings["model"]
            deferred.append(((2, min(last_attempt(data, k) for k in failed), rank),
                             job(row, failed, model, "降智后复检")))
            continue
        items = []
        reason = "候选指纹"
        if patrol:
            effective_ttl = min(settings["patrol_result_ttl_minutes"],
                                settings[band + "_fp_ttl"]) * 60
            age = now - fp_at if fp_at else 0
            if not fp_at:
                patrol_fingerprints.append(((0, rank),
                                           job(row, ["fingerprint"],
                                               settings["fingerprint_model"] or settings["model"],
                                               "候选指纹")))
            elif age >= effective_ttl:
                patrol_fingerprints.append(((1, -age, rank),
                                           job(row, ["fingerprint"],
                                               settings["fingerprint_model"] or settings["model"],
                                               "候选指纹")))
            elif age >= effective_ttl * 0.8:
                patrol_fingerprints.append(((2, -age, rank),
                                           job(row, ["fingerprint"],
                                               settings["fingerprint_model"] or settings["model"],
                                               "候选指纹")))
            elif fp.get("valid") and now - image_at >= max(effective_ttl, 3 * 3600):
                patrol_audits.append(((image_at, rank),
                                     job(row, [next_image(data)], settings["model"], "巡查抽图")))
            continue
        elif not standby:
            missing = [name for name in IMAGES if not data.get(name, {}).get("valid")]
            if not fp.get("valid"):
                items.append("fingerprint")
            if missing:
                items.extend(missing)
            elif not data.get("recent"):
                items.append(next_image(data))
            if not items or any(now - last_attempt(data, k) < 120 and
                                data.get(k, {}).get("latest_status") == "unknown" for k in items):
                continue
            priority = (-int(bool(fp.get("valid"))) - (2 - len(missing)), rank)
            reason = "紧急补测" if emergency else "建立备用"
        else:
            if now - fp_at >= (3600 if rank < 5 else 10800):
                items.append("fingerprint")
            if rank < 5 and now - image_at >= 10800 and fp.get("status") != "failed":
                items.append(next_image(data))
                reason = "候选抽图"
            price = candidate_price(row)
            cheaper = price < candidate_price(standby)
            if cheaper and items and fp.get("valid"):
                missing = [name for name in IMAGES if not data.get(name, {}).get("valid")]
                if missing and any(name in items for name in IMAGES):
                    items = [name for name in items if name not in IMAGES] + [missing[0]]
            priority = (0 if cheaper else 1, price if cheaper else 0, fp_at, rank)
        if items:
            model = settings["model"] if any(k in IMAGES for k in items) else settings["fingerprint_model"] or settings["model"]
            deferred.append((priority, job(row, items, model, reason)))
    if patrol:
        deferred.extend(patrol_fingerprints)
        if not patrol_fingerprints:
            deferred.extend((priority, task) for priority, task in patrol_audits)
    waiting.extend(task for _, task in sorted(deferred, key=lambda pair: pair[0]))
    return standby, waiting
