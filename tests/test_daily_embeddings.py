"""Exercise real checkpoint and usage formats without a live Gemini request."""
from datetime import datetime
import shutil
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import numpy as np
import pytest

from src import adaptive_index as idx, daily_embeddings as daily, studio_embeddings as studio


@pytest.fixture
def job(tmp_path, monkeypatch):
    monkeypatch.setattr(idx, "ROOT", tmp_path)
    monkeypatch.setattr(daily, "BASE_DIR", tmp_path)
    monkeypatch.setattr(studio, "USAGE_DIR", tmp_path / "studio")
    studio.USAGE_DIR.mkdir()
    (studio.USAGE_DIR / "usage.jsonl").touch()
    (tmp_path / ".env").write_text("GEMINI_API_KEY=pinned-secret\n")
    monkeypatch.setenv("GEMINI_API_KEY", "ambient-secret")
    clock = SimpleNamespace(now=1797887200)
    def sleep(delay):
        clock.now += delay
    monkeypatch.setattr(daily, "time", SimpleNamespace(time=lambda: clock.now, monotonic=lambda: clock.now, sleep=sleep))
    # Timestamp usage with the fake clock without modifying global time.
    monkeypatch.setattr(idx, "time", daily.time)
    post = Mock(side_effect=AssertionError("unexpected request"))
    monkeypatch.setattr(studio.httpx, "post", post)
    return clock, post, tmp_path


def vectors(n):
    return np.eye(n, 3072, dtype=np.float32)


def seed(monkeypatch, n=210):
    data = ([], [f"text-{i}" for i in range(n)], {"ids": list(range(n))})
    monkeypatch.setattr(idx, "documents", lambda: data)
    meta = idx.manifest(data[2], daily.MODEL)
    parts = list(idx.batch_files(meta, daily.BATCH))
    _, first, partial = parts[0]
    idx.save(first, vectors(100), partial)
    assert daily.execute("init")["status"] == "pinned"
    return parts, meta


def ok(n):
    return httpx.Response(200, json={"embeddings": [{"values": v.tolist()} for v in vectors(n)],
                                     "usageMetadata": {"promptTokenCount": n * 2}})


def quota(period):
    return httpx.Response(429, json={"error": {"details": [
        {"violations": [{"quotaId": "RequestsPer" + period + "-FreeTier"}]},
        {"retryDelay": "70s"}]}})


def test_resume_publish_and_replay(job, monkeypatch):
    clock, post, root = job
    parts, meta = seed(monkeypatch)
    post.side_effect = [ok(100), ok(10)]
    report = daily.execute("run")
    assert report["status"] == "complete" and report["added"] == 110
    assert report["local_count"] == report["successful_inputs"] == 110
    assert report["known_tokens"] == 220
    assert clock.now == 1797887200 + daily.INTERVAL
    path = parts[0][1].parent / "index.npz"
    assert np.array_equal(idx.read(path, meta), np.concatenate([vectors(100), vectors(100), vectors(10)]))
    assert daily.execute("run")["added"] == 0
    assert post.call_count == 2
    assert post.call_args.kwargs["headers"] == {"x-goog-api-key": "pinned-secret"}
    for file in (root / "studio").iterdir():
        assert "secret" not in file.read_text() and "text-" not in file.read_text()


def test_quota_persists_across_runs(job, monkeypatch):
    clock, post, _ = job
    parts, _ = seed(monkeypatch)
    post.side_effect = [ok(100), quota("Day"), ok(10)]
    assert daily.execute("run")["status"] == "daily_quota"
    assert not (parts[0][1].parent / "index.npz").exists()
    same_day = daily.execute("run")
    assert same_day["saved"] == 200 and same_day["available"] == 0
    assert post.call_count == 2
    clock.now += 86400
    assert daily.execute("run")["added"] == 10
    assert post.call_count == 3


def test_minute_backoff_is_bounded_and_counted(job, monkeypatch):
    clock, post, _ = job
    seed(monkeypatch, 200)
    post.side_effect = [quota("Minute"), quota("Minute")]
    result = daily.execute("run")
    assert result["status"] == "rate_limited" and post.call_count == 2
    assert clock.now == 1797887200 + 71
    assert result["local_count"] == 200 and result["successful_inputs"] == 0


def test_interrupted_request_and_recovery(job, monkeypatch):
    clock, post, _ = job
    seed(monkeypatch)
    post.side_effect = [ok(100), httpx.ReadTimeout("untrusted-body"), ok(10)]
    report = daily.execute("run")
    assert report["status"] == "embedding_error" and report["saved"] == 200
    assert report["local_count"] == 110
    result = daily.execute("run")
    assert result["added"] == 10 and result["local_count"] == 120
    assert "untrusted-body" not in (studio.USAGE_DIR / "daily.jsonl").read_text()


@pytest.mark.parametrize("failure,reason", [
    ("changed", "key_changed"), ("missing", "missing_key"), ("corpus", "corpus_changed"),
    ("loss", "checkpoint_lost"), ("ledger", "invalid_ledger"), ("corrupt", "ValueError"),
    ("pin", "missing_pin"),
])
def test_safety_stops_before_network(job, monkeypatch, failure, reason):
    _, post, root = job
    parts, _ = seed(monkeypatch)
    if failure == "changed":
        (root / ".env").write_text("GEMINI_API_KEY=new-secret")
        assert daily.execute("init")["status"] == "key_changed"
    elif failure == "missing":
        (root / ".env").unlink()
    elif failure == "corpus":
        monkeypatch.setattr(idx, "documents", lambda: ([], ["x"], {"ids": [1]}))
    elif failure == "loss":
        parts[0][1].unlink()
    elif failure == "ledger":
        (studio.USAGE_DIR / "usage.jsonl").write_text("broken")
    elif failure == "pin":
        (studio.USAGE_DIR / "daily-pin.json").unlink()
    else:
        parts[-1][1].write_bytes(b"broken")
    assert daily.execute("run")["status"] == reason
    post.assert_not_called()


def test_lock_excludes_daily_and_manual_build(job, monkeypatch):
    seed(monkeypatch)
    with idx.build_lock(daily.MODEL):
        assert daily.execute("run")["status"] == "busy"
        with pytest.raises(BlockingIOError):
            idx.build(daily.MODEL)


def test_key_checked_again_between_batches(job, monkeypatch):
    _, post, root = job
    seed(monkeypatch)
    def replace(*args, **kwargs):
        (root / ".env").write_text("GEMINI_API_KEY=new-secret")
        return ok(100)
    post.side_effect = replace
    result = daily.execute("run")
    assert result["status"] == "key_changed" and result["saved"] == 200
    assert post.call_count == 1


@pytest.mark.parametrize("month,hour", [(1,8), (7,7)])
def test_midnight_pacific_including_dst(job, monkeypatch, month, hour):
    clock, post, _ = job
    seed(monkeypatch, 200)
    clock.now = datetime.fromisoformat(f"2026-{month:02d}-15T{hour:02d}:00:00+00:00").timestamp()-60
    assert daily.execute("run")["status"] == "day_boundary"
    clock.now += 60
    post.side_effect = [ok(100)]
    assert daily.execute("run")["status"] == "complete"


def test_usage_and_unfinished_reservation(job, monkeypatch):
    clock, post, _ = job
    seed(monkeypatch, 200)
    for model, count in [(idx.GEMINI_001, 800), (daily.MODEL, 750)]:
        idx.record_usage(dict(model=model, n=count, stage="query", input=None), studio.USAGE_DIR)
    daily.log("attempt", id="orphan", start=100, n=100)
    report = daily.execute("run")
    assert report["status"] == "local_limit" and report["available"] == 50
    assert report["unmetered_inputs"] == 750
    post.assert_not_called()


@pytest.mark.requires_data
def test_real_corpus_simulated_week(job, monkeypatch):
    """Use source IDs and saved embeddings, write synthetic continuations only in tmp."""
    clock, post, root = job
    _, texts, source = idx.documents()
    meta = idx.manifest(source, daily.MODEL)
    assert len(texts) == 7110
    monkeypatch.setattr(idx, "documents", lambda: ([], texts, source))
    old = idx.PROCESSED_DIR / "adaptive" / daily.MODEL / idx.fingerprint(meta)
    parts = list(idx.batch_files(meta, daily.BATCH))
    if not (old / parts[8][1].name).exists():
        pytest.skip("original Gemini 2 partial index unavailable")
    parts[0][1].parent.mkdir(parents=True)
    for _, part, _ in parts[:9]:
        shutil.copyfile(old / part.name, part)
    assert daily.execute("init")["saved"] == 900
    seen = []
    def offline(batch, model, purpose, **kwargs):
        assert model == daily.MODEL and purpose == "index"
        seen.extend(batch)
        idx.record_usage(dict(model=model, n=len(batch), stage=purpose, input=None,
                              attempt_id=kwargs["attempt_id"]), studio.USAGE_DIR)
        return vectors(len(batch))
    monkeypatch.setattr(studio, "embed_studio", offline)
    for count in [900]*6 + [810]:
        clock.now += 86400
        result = daily.execute("run")
        assert result["added"] == count
        assert result["local_count"] == count
    assert seen == texts[900:]
    assert result["status"] == "complete" and result["remaining"] == 0
    assert daily.execute("run")["added"] == 0
    post.assert_not_called()
    # Do not retain a full-size synthetic index in pytest storage.
    for _, file, _ in parts:
        file.unlink()
    (parts[0][1].parent / "index.npz").unlink()


def test_no_quota_spend_when_disk_full(job, monkeypatch):
    _, post, _ = job
    seed(monkeypatch)
    monkeypatch.setattr(daily.shutil, "disk_usage", lambda p: SimpleNamespace(free=1024))
    assert daily.execute("run")["status"] == "low_disk"
    post.assert_not_called()


def test_broken_journal_preserved(job, monkeypatch):
    _, post, _ = job
    seed(monkeypatch)
    journal = studio.USAGE_DIR / "daily.jsonl"
    journal.write_text('{"timestamp":')
    assert daily.execute("run")["status"] == "invalid_ledger"
    assert journal.read_text() == '{"timestamp":'
    post.assert_not_called()


def test_invalid_response_charged_once_and_never_published(job, monkeypatch):
    _, post, _ = job
    parts, _ = seed(monkeypatch, 200)
    post.side_effect = [ok(1)]
    report = daily.execute("run")
    assert report["status"] == "embedding_error"
    assert report["local_count"] == 100 and not parts[1][1].exists()
    assert not (parts[1][1].parent / "index.npz").exists()


def test_status_respects_cap_without_journal_writes(job, monkeypatch):
    _, post, _ = job
    seed(monkeypatch)
    journal = studio.USAGE_DIR / "daily.jsonl"
    before = journal.read_bytes()
    assert daily.execute("status")["status"] == "ready"
    idx.record_usage(dict(model=daily.MODEL, n=938, stage="query", input=83530), studio.USAGE_DIR)
    assert daily.execute("status")["status"] == "local_limit"
    assert journal.read_bytes() == before
    post.assert_not_called()


def test_missing_journal_cannot_reset_daily_limit(job, monkeypatch):
    _, post, _ = job
    seed(monkeypatch)
    journal = studio.USAGE_DIR / "daily.jsonl"
    journal.unlink()
    assert daily.execute("run")["status"] == "invalid_ledger"
    assert not journal.exists()
    post.assert_not_called()


@pytest.mark.parametrize("failure", [
    httpx.ConnectTimeout("private"), httpx.ConnectError("private"), httpx.PoolTimeout("private")
])
def test_no_connection_does_not_consume_local_budget(job, monkeypatch, failure):
    _, post, _ = job
    seed(monkeypatch, 200)
    post.side_effect = [failure, ok(100)]
    result = daily.execute("run")
    assert result["status"] == "offline" and result["retryable"]
    assert result["local_count"] == 0 and result["successful_inputs"] == 0
    assert "private" not in (studio.USAGE_DIR / "daily.jsonl").read_text()
    resumed = daily.execute("run")
    assert resumed["status"] == "complete" and resumed["local_count"] == 100


@pytest.mark.parametrize("failure,retry", [
    (httpx.ReadTimeout("private"), True), (httpx.Response(503), True),
    (httpx.Response(403), False), (httpx.Response(401), False),
    (quota("Day"), False),
])
def test_service_retry_policy_keeps_ambiguous_attempts(job, monkeypatch, failure, retry):
    _, post, _ = job
    seed(monkeypatch, 200)
    post.side_effect = [failure]
    report = daily.execute("run")
    assert report.get("retryable", False) is retry
    assert report["local_count"] == 100
