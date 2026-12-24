"""Resume one pinned Gemini 2 corpus locally. No generation, training or model switch."""
import argparse
from datetime import datetime
import json
import math
import os
import shutil
import time
from uuid import uuid4
from zoneinfo import ZoneInfo

from dotenv import dotenv_values
import numpy as np

from src import adaptive_index as idx, studio_embeddings as studio
from src.config import BASE_DIR

MODEL = idx.GEMINI_2
BATCH = 100  # Part filenames must match the original build, including the short tail.
DAILY_LIMIT = 900  # Conservative local limit, including other Gemini 2 stages.
INTERVAL = 65
PACIFIC = ZoneInfo("America/Los_Angeles")


class Stop(Exception):
    """Only fixed, non-sensitive reason codes may be logged."""


class RetryLater(Stop):
    """The user timer can resume this failure without manual intervention."""


def day(timestamp):
    return datetime.fromtimestamp(timestamp, PACIFIC).date().isoformat()


def secret():
    key = dotenv_values(BASE_DIR / ".env", interpolate=False).get("GEMINI_API_KEY")
    if not key:
        raise Stop("missing_key")
    return key


def events(name):
    path = studio.USAGE_DIR / name
    if not path.exists():
        if name == "usage.jsonl":
            raise Stop("missing_usage")
        return []
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    if any(not isinstance(row, dict) for row in rows):
        raise Stop("invalid_ledger")
    return rows


def log(kind, **fields):
    row = {"timestamp": time.time(), "event": kind, **fields}
    with (studio.USAGE_DIR / "daily.jsonl").open("a", encoding="utf-8") as f:
        print(json.dumps(row), file=f, flush=True)
        os.fsync(f.fileno())


def budget(today):
    # Only release proven connection failures. Crashes and ambiguous timeouts
    # still count against the cap. Never count a matching success twice.
    journal = events("daily.jsonl")
    unsent = {r["id"] for r in journal if r["event"] == "not_sent"}
    attempts = {r["id"]: r for r in journal if r["event"] == "attempt"
                and r["id"] not in unsent and day(r["timestamp"]) == today}
    usage = [r for r in events("usage.jsonl") if r["model"] == MODEL
             and day(r["timestamp"]) == today]
    entries = list(attempts.values()) + [r for r in usage if r.get("attempt_id") not in attempts]
    if any(type(r["n"]) is not int or r["n"] < 1 for r in entries):
        raise Stop("invalid_usage")
    used = sum(r["n"] for r in entries)
    last = max((r["timestamp"] for r in entries + usage), default=0)
    blocked = any(r["event"] == "daily_quota" and day(r["timestamp"]) == today
                  for r in journal)
    return used, last, blocked


def pinned_key(pin):
    key = secret()
    if idx.fingerprint(key) != pin["key_digest"]:
        raise Stop("key_changed")
    return key


def send(texts, start, pin, today):
    retry_after = 0
    for attempt in range(2):
        while True:
            used, last, blocked = budget(today)
            if blocked:
                raise Stop("daily_quota")
            if used + len(texts) > DAILY_LIMIT:
                raise Stop("local_limit")
            now = time.time()
            if day(now) != today or day(now + 120) != today:
                raise Stop("day_boundary")
            wait = max(last + INTERVAL, retry_after) - now
            if wait <= 0:
                break
            if wait > 90:
                raise Stop("clock_mismatch")
            time.sleep(wait)
        key = pinned_key(pin)
        uid = uuid4().hex
        log("attempt", id=uid, start=start, n=len(texts))
        try:
            return studio.embed_studio(texts, MODEL, "index", key=key, attempt_id=uid)
        except studio.DailyQuota:
            log("daily_quota", id=uid)
            raise Stop("daily_quota") from None
        except studio.RateLimit as exc:
            log("rate_limit", id=uid)
            if attempt:
                raise RetryLater("rate_limited") from None
            retry_after = time.time() + max(INTERVAL, exc.delay)
        except studio.ConnectionFailed:
            log("not_sent", id=uid)
            raise RetryLater("offline") from None
        except studio.RetryableError:
            log("error", id=uid, reason="temporary")
            raise RetryLater("embedding_error") from None
        except idx.EmbeddingError as exc:
            log("error", id=uid, reason=type(exc).__name__)
            raise Stop("embedding_error") from None


def process(mode, report):
    _, texts, source = idx.documents()
    meta = idx.manifest(source, MODEL)
    digest = idx.fingerprint(meta)
    report.update(total=len(texts), saved=0, added=0)
    root = idx.ROOT / MODEL / digest
    target = root / "index.npz"
    if target.exists():
        idx.read(target, meta)
        report["saved"] = len(texts)
        return "complete"
    pin_path = studio.USAGE_DIR / "daily-pin.json"
    if not pin_path.exists() and mode != "init":
        raise Stop("missing_pin")
    pin = json.loads(pin_path.read_text()) if pin_path.exists() else None
    if pin is not None and not (studio.USAGE_DIR / "daily.jsonl").is_file():
        raise Stop("invalid_ledger")
    if pin is not None and pin["manifest"] != digest:
        raise Stop("corpus_changed")

    # Verify even later checkpoints before spending quota to fill any gap.
    parts = list(idx.batch_files(meta, BATCH))
    missing = []
    for start, path, partial in parts:
        if path.exists():
            report["saved"] += len(idx.read(path, partial))
        else:
            missing.append((start, path, partial))
    if mode == "init" and pin is None:
        budget(report["day"])
        if not report["saved"]:
            raise Stop("no_checkpoints")
        pin = {"manifest": digest, "key_digest": idx.fingerprint(secret()),
               "initial": report["saved"]}
        with open(pin_path, "x", opener=lambda p, flags: os.open(p, flags, 0o600)) as f:
            json.dump(pin, f)
    if pin is None:
        raise Stop("missing_pin")
    previous = max((r["saved"] for r in events("daily.jsonl") if r["event"] == "saved"),
                   default=pin["initial"])
    if report["saved"] < previous:
        raise Stop("checkpoint_lost")
    if missing:
        report["next_start"] = missing[0][0]
        pinned_key(pin)
    if mode == "init":
        return "pinned"
    if mode == "status":
        used, _, blocked = budget(report["day"])
        if missing and blocked:
            return "daily_quota"
        if missing and used + len(missing[0][2]["ids"]) > DAILY_LIMIT:
            return "local_limit"
        return "ready"

    # Reserve space for the remaining float32 batches and the final archive.
    required = (2 * len(texts) - report["saved"]) * idx.DIMS[MODEL] * 4
    if shutil.disk_usage(root).free < required + 16 * 1024**2:
        raise Stop("low_disk")
    for start, path, partial in missing:
        report["next_start"] = start
        vectors = send(texts[start:start+BATCH], start, pin, report["day"])
        idx.save(path, vectors, partial)
        count = len(idx.read(path, partial))
        report["saved"] += count
        report["added"] += count
        log("saved", start=start, n=count, saved=report["saved"])
        print(f'{report["saved"]}/{len(texts)}', flush=True)
    report.pop("next_start", None)
    # Assemble only from verified, ordered files. Verify staging before publishing.
    matrix = np.concatenate([idx.read(p, partial) for _, p, partial in parts])
    staging = root / "assembled.npz"
    idx.save(staging, matrix, meta)
    idx.read(staging, meta)
    staging.replace(target)
    return "complete"


def summarize(report):
    today = report["day"]
    used, _, blocked = budget(today)
    usage = [r for r in events("usage.jsonl") if r["model"] == MODEL
             and day(r["timestamp"]) == today]
    report.update(local_count=used, available=0 if blocked else max(0, DAILY_LIMIT-used),
                  successful_inputs=sum(r["n"] for r in usage),
                  known_tokens=sum(r["input"] or 0 for r in usage),
                  unmetered_inputs=sum(r["n"] for r in usage if r["input"] is None))
    if "saved" in report:
        remaining = report["total"] - report["saved"]
        report.update(remaining=remaining, full_days_needed=math.ceil(remaining/DAILY_LIMIT))


def write_summary(report):
    log("summary", **report)
    path = studio.USAGE_DIR / "daily.md"
    temp = path.with_suffix(".tmp")
    with temp.open("w", encoding="utf-8") as f:
        print("# متابعة فهرسة Gemini 2\n", file=f)
        print("الاستخدام تراكمي لكل مراحل Gemini 2 بتوقيت المحيط الهادئ. خدي آخر سطر لليوم، "
              "والمضاف يخص التشغيل وحده. التكلفة المتوقعة صفر بشرط استمرار الفئة المجانية.\n", file=f)
        print(f"السقف المحلي {DAILY_LIMIT} مدخل يوميًا. تعني `local_limit` أن المتاح لا يكفي "
              "الدفعة التالية. استهلاك يوم الإعداد يشمل التجارب السابقة.\n", file=f)
        print("| اليوم | التشغيل | الحالة | المحفوظ | المضاف | المتبقي | المحجوز والمستهلك | الناجح | توكنات معلومة | نصوص بلا عداد |", file=f)
        print("|---|---|---|---|---|---|---|---|---|---|", file=f)
        for r in events("daily.jsonl"):
            if r["event"] == "summary":
                fields = ("day", "mode", "status", "saved", "added", "remaining",
                          "local_count", "successful_inputs", "known_tokens", "unmetered_inputs")
                print("| " + " | ".join(str(r.get(k, "—")) for k in fields) + " |", file=f)
    temp.replace(path)


def execute(mode):
    started = time.monotonic()
    report = {"day": day(time.time()), "mode": mode}
    try:
        with idx.build_lock(MODEL):
            studio.USAGE_DIR.mkdir(parents=True, exist_ok=True)
            try:
                report["status"] = process(mode, report)
            except Stop as exc:
                report["status"] = str(exc)
                if isinstance(exc, RetryLater):
                    report["retryable"] = True
            except (ValueError, OSError, TypeError, KeyError) as exc:
                report["status"] = type(exc).__name__
            try:
                summarize(report)
            except (ValueError, OSError, TypeError, KeyError, Stop):
                report["status"] = "invalid_ledger"
            report["elapsed_seconds"] = round(time.monotonic() - started, 2)
            if mode != "status" and report["status"] != "invalid_ledger":
                write_summary(report)
    except BlockingIOError:
        report["status"] = "busy"
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    for option in ("status", "init", "run"):
        modes.add_argument("--" + option, action="store_const", dest="mode", const=option)
    result = execute(parser.parse_args().mode)
    print(json.dumps(result), flush=True)
    raise SystemExit(0 if result["status"] in {
        "busy", "complete", "pinned", "ready", "local_limit", "day_boundary", "daily_quota"
    } else 1)
