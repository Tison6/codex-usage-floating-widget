"""Dubias probes use the widget's own transport. Only the reference bank is downloaded."""

from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import time


SAMPLE_COUNT = 3
SAMPLE_DEADLINE_SECONDS = 240
REFERENCE_TTL_SECONDS = 6 * 60 * 60


def fingerprint_match(evidence):
    """Only calibrated predictions for a known requested model can decide a match."""
    confidence = evidence.get("confidence")
    if (evidence.get("status") != "scored" or not evidence.get("prediction")
            or not evidence.get("requested_model") or evidence.get("in_reference") is False
            or type(confidence) not in (int, float) or not 0 <= confidence <= 1):
        return None
    return evidence["prediction"] == evidence["requested_model"]


def default_cache_path():
    base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    return base / "DesktopBatteryCodexWidget" / "lmfpd" / "reference.bin"


def run_fingerprint(request_sample, cancelled, *, model=None, sdk=None, cache_path=None,
                    parallel=False, reserve_extra=None, blocking_errors=(), on_mismatch=None):
    """Return compact evidence. Never persist prompts, samples, headers or SDK exceptions."""
    billing = ["rejected"] * SAMPLE_COUNT
    result = {"status": "unavailable", "billings": billing, "used_outputs": 0}
    if cancelled():
        return {**result, "status": "cancelled"}
    deadline = time.monotonic() + SAMPLE_DEADLINE_SECONDS
    try:
        if sdk is None:
            import lmfpd as sdk
        cache = Path(cache_path or default_cache_path())
        cache.parent.mkdir(parents=True, exist_ok=True)
        detector = sdk.load(cache=str(cache), ttl=REFERENCE_TTL_SECONDS)
        result["reference_built_at"] = detector.built_at
        challenges = sdk.generate_challenges(count=SAMPLE_COUNT)
    except ImportError:
        return {**result, "status": "missing_sdk"}
    except Exception:
        return result

    outputs = []

    def analyze_outputs(status=None):
        if not outputs:
            if status:
                result["status"] = status
            return result
        try:
            analysis = detector.analyze(outputs, strict=False)
            result.update(status=status or analysis["decision"], prediction=analysis["prediction"],
                          used_outputs=analysis["used_outputs"], model_version=analysis["model_version"])
            if model and analysis.get("results"):
                result["in_reference"] = any(candidate["model"] == model for candidate in analysis["results"])
            probability = analysis.get("probability")
            if (not status and result["status"] == "scored" and result["used_outputs"] == SAMPLE_COUNT
                    and analysis.get("probability_status") == "reference_calibrated"
                    and type(probability) in (int, float) and 0 <= probability <= 1):
                result["confidence"] = probability
        except Exception:
            result["status"] = "analysis_failed"
        return result

    if parallel:
        # Keep valid responses in challenge order and retry the missing slots first.
        completed, errors = {}, {}

        def sample(index):
            remaining = deadline - time.monotonic()
            if cancelled() or remaining < 1:
                return "rejected", None, "cancelled" if cancelled() else "request_timeout"
            challenge = challenges[index]
            try:
                output = request_sample(challenge["prompt"], index + 1, remaining)
            except Exception as error:
                return ("rejected" if getattr(error, "rejected", False) else "unknown",
                        None, getattr(error, "code", "") or "request_failed")
            return "received", {"text": output, "expected_count": challenge["expected_count"]}, ""

        def record(index, attempt):
            charge, output, error = attempt
            if error:
                errors[index] = error
            else:
                errors.pop(index, None)
                completed[index] = output
            return charge

        def reassess():
            outputs[:] = [completed[index] for index in sorted(completed)]
            result.pop("confidence", None)
            result.pop("error_code", None)
            result["requested_model"] = model
            codes = tuple(errors.values())
            blocked = next((code for code in codes if code in blocking_errors), None)
            if cancelled() or "cancelled" in codes:
                result["error_code"] = "cancelled"
                return analyze_outputs("cancelled")
            if codes:
                result["error_code"] = blocked or codes[0]
                status = "timeout" if codes[0] in ("network_timeout", "request_timeout") else "request_failed"
                return analyze_outputs("partial" if outputs else status)
            evidence = analyze_outputs()
            if fingerprint_match(evidence) is False and on_mismatch is not None:
                if on_mismatch() is not False:
                    result["mismatch_notified"] = True
            return evidence

        with ThreadPoolExecutor(max_workers=SAMPLE_COUNT, thread_name_prefix="iq-fingerprint") as executor:
            futures = [executor.submit(sample, index) for index in range(SAMPLE_COUNT)]
            for index, future in enumerate(futures):
                billing[index] = record(index, future.result())
        reassess()

        missing = [index for index in range(SAMPLE_COUNT) if index not in completed]
        if (missing and reserve_extra is not None and not cancelled()
                and deadline - time.monotonic() >= 1
                and result.get("error_code") not in blocking_errors
                and result["status"] not in ("cancelled", "analysis_failed")):
            try:
                reserve_extra(len(missing))
            except Exception:
                return result
            with ThreadPoolExecutor(max_workers=len(missing), thread_name_prefix="iq-fingerprint-retry") as executor:
                futures = {index: executor.submit(sample, index) for index in missing}
                for index in missing:
                    result.setdefault("extra_billings", []).append(record(index, futures[index].result()))
            reassess()
        return result

    for index, challenge in enumerate(challenges):
        if cancelled():
            return {**result, "status": "cancelled"}
        remaining = deadline - time.monotonic()
        if remaining < 1:
            result["error_code"] = "request_timeout"
            return analyze_outputs("partial" if outputs else "timeout")
        billing[index] = "unknown"
        try:
            text = request_sample(challenge["prompt"], index + 1, remaining)
        except Exception as error:
            if getattr(error, "rejected", False):
                billing[index] = "rejected"
            code = getattr(error, "code", "")
            status = "cancelled" if code == "cancelled" else "request_failed"
            if code in ("network_timeout", "request_timeout"):
                status = "timeout"
            if code:
                result["error_code"] = code
            return analyze_outputs("cancelled" if status == "cancelled" else
                                   "partial" if outputs else status)
        billing[index] = "received"
        outputs.append({"text": text, "expected_count": challenge["expected_count"]})

    if cancelled():
        return {**result, "status": "cancelled"}
    return analyze_outputs()
