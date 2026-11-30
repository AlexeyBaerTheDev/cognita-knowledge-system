import json
import os
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from app.queue import redis as queue_module
from app.queue.redis import (
    DELAYED,
    PROCESSING,
    PROCESSING_LEASES,
    QUEUE,
    ack_job,
    close,
    enqueue_recovery,
    ping,
    pop_job,
    promote_due_jobs,
    push_job,
    queue_length,
    requeue_processing,
    requeue_stale_processing,
    schedule_delayed,
)


@pytest.mark.asyncio
async def test_push_job_serializes_payload_to_json():
    rdb = AsyncMock()

    await push_job(rdb, {"jobId": "1", "documentId": "2"})

    rdb.lpush.assert_awaited_once_with(
        QUEUE, '{"jobId": "1", "documentId": "2"}'
    )


@pytest.mark.asyncio
async def test_pop_job_moves_message_to_processing_and_leases_it():
    rdb = AsyncMock()
    raw = '{"jobId":"1","documentId":"2"}'
    rdb.blmove.return_value = raw

    result = await pop_job(rdb, timeout=3)

    assert result == raw
    rdb.blmove.assert_awaited_once_with(
        QUEUE,
        PROCESSING,
        3,
        src="RIGHT",
        dest="LEFT",
    )
    rdb.zadd.assert_awaited_once()
    assert rdb.zadd.await_args.args[0] == PROCESSING_LEASES
    assert rdb.zadd.await_args.args[1][raw] > 0


@pytest.mark.asyncio
async def test_pop_job_returns_none_on_timeout_without_lease():
    rdb = AsyncMock()
    rdb.blmove.return_value = None

    assert await pop_job(rdb) is None
    rdb.zadd.assert_not_awaited()


@pytest.mark.asyncio
async def test_ack_job_removes_all_duplicate_copies_and_lease():
    rdb = AsyncMock()
    raw = '{"jobId":"1"}'

    await ack_job(rdb, raw)

    rdb.lrem.assert_awaited_once_with(PROCESSING, 0, raw)
    rdb.zrem.assert_awaited_once_with(PROCESSING_LEASES, raw)


@pytest.mark.asyncio
async def test_requeue_processing_moves_jobs_back_to_queue():
    rdb = AsyncMock()
    rdb.lmove.side_effect = ['{"jobId":"1"}', None]

    moved = await requeue_processing(rdb)

    assert moved == 1
    rdb.lmove.assert_awaited_with(
        PROCESSING,
        QUEUE,
        src="LEFT",
        dest="RIGHT",
    )
    rdb.zrem.assert_awaited_once_with(PROCESSING_LEASES, '{"jobId":"1"}')


@pytest.mark.asyncio
async def test_requeue_stale_processing_moves_expired_leases(monkeypatch):
    rdb = AsyncMock()
    raw = '{"jobId":"1"}'
    rdb.zrangebyscore.return_value = [raw]
    rdb.lrem.return_value = 1
    monkeypatch.setattr(queue_module.time, "time", lambda: 1000)

    moved = await requeue_stale_processing(rdb, timeout=60)

    assert moved == 1
    rdb.zrangebyscore.assert_awaited_once_with(
        PROCESSING_LEASES,
        "-inf",
        940,
        start=0,
        num=10,
    )
    rdb.lrem.assert_awaited_once_with(PROCESSING, 1, raw)
    rdb.rpush.assert_awaited_once_with(QUEUE, raw)
    rdb.zrem.assert_awaited_once_with(PROCESSING_LEASES, raw)


@pytest.mark.asyncio
async def test_queue_length_returns_number():
    rdb = AsyncMock()
    rdb.llen.return_value = 3

    assert await queue_length(rdb) == 3
    rdb.llen.assert_awaited_once_with(QUEUE)


@pytest.mark.asyncio
async def test_ping_is_awaited():
    rdb = AsyncMock()
    rdb.ping.return_value = True

    assert await ping(rdb) is True
    rdb.ping.assert_awaited_once()


@pytest.mark.asyncio
async def test_close_is_awaited():
    rdb = AsyncMock()

    await close(rdb)

    rdb.aclose.assert_awaited_once()


@pytest.mark.asyncio
async def test_schedule_delayed_uses_timestamp_score(monkeypatch):
    rdb = AsyncMock()
    monkeypatch.setattr(queue_module.time, "time", lambda: 1000)

    await schedule_delayed(rdb, {"jobId": "1"}, 15)

    rdb.zadd.assert_awaited_once_with(
        DELAYED,
        {'{"jobId": "1"}': 1015},
    )


@pytest.mark.asyncio
async def test_promote_due_jobs_moves_due_payload():
    rdb = AsyncMock()
    raw = '{"jobId":"1"}'
    rdb.zrangebyscore.return_value = [raw]
    rdb.zrem.return_value = 1

    moved = await promote_due_jobs(rdb)

    assert moved == 1
    rdb.rpush.assert_awaited_once_with(QUEUE, raw)
    rdb.zrem.assert_awaited_once()


@pytest.mark.asyncio
async def test_enqueue_recovery_uses_lock_and_pushes():
    rdb = AsyncMock()
    rdb.set.return_value = True

    moved = await enqueue_recovery(rdb, "job-1", "doc-1")

    assert moved is True
    rdb.set.assert_awaited_once_with(
        "jobs:recovery:job-1",
        "1",
        nx=True,
        ex=60,
    )
    rdb.rpush.assert_awaited_once_with(
        QUEUE,
        '{"jobId": "job-1", "documentId": "doc-1"}',
    )


@pytest.mark.asyncio
async def test_enqueue_recovery_skips_when_lock_is_held():
    rdb = AsyncMock()
    rdb.set.return_value = None

    moved = await enqueue_recovery(rdb, "job-1", "doc-1")

    assert moved is False
    rdb.rpush.assert_not_awaited()


@pytest.mark.asyncio
async def test_enqueue_recovery_releases_lock_on_push_failure():
    rdb = AsyncMock()
    rdb.set.return_value = True
    rdb.rpush.side_effect = RuntimeError("redis is down")

    with pytest.raises(RuntimeError, match="redis is down"):
        await enqueue_recovery(rdb, "job-1", "doc-1")

    rdb.delete.assert_awaited_once_with("jobs:recovery:job-1")


def test_get_redis_client_lets_server_control_blocking_timeout(monkeypatch):
    captured = {}

    def fake_from_url(url, **kwargs):
        captured["url"] = url
        captured["kwargs"] = kwargs
        return object()

    monkeypatch.setattr(queue_module.aioredis, "from_url", fake_from_url)
    monkeypatch.setattr(queue_module, "get_redis_url", lambda: "redis://test:6379")

    queue_module.get_redis_client()

    assert captured["url"] == "redis://test:6379"
    assert captured["kwargs"]["decode_responses"] is True
    assert captured["kwargs"]["socket_timeout"] is None


@pytest_asyncio.fixture
async def real_redis(monkeypatch):
    url = os.getenv("TEST_REDIS_URL", "redis://localhost:6379")
    monkeypatch.setattr(queue_module, "get_redis_url", lambda: url)
    # Never share the live queue with a running worker.
    monkeypatch.setattr(queue_module, "QUEUE", "jobs:test")
    monkeypatch.setattr(queue_module, "PROCESSING", "jobs:test:processing")
    monkeypatch.setattr(queue_module, "PROCESSING_LEASES", "jobs:test:leases")
    monkeypatch.setattr(queue_module, "DELAYED", "jobs:test:delayed")

    rdb = queue_module.get_redis_client()
    try:
        await rdb.ping()
    except Exception as exc:  # pragma: no cover - depends on environment
        await rdb.aclose()
        pytest.skip(f"Redis is not available: {exc}")

    await _clear_test_keys(rdb)
    try:
        yield rdb
    finally:
        await _clear_test_keys(rdb)
        await rdb.aclose()


async def _clear_test_keys(rdb):
    await rdb.delete(
        queue_module.QUEUE,
        queue_module.PROCESSING,
        queue_module.PROCESSING_LEASES,
        queue_module.DELAYED,
    )


@pytest.mark.integration
@pytest.mark.asyncio
async def test_push_pop_roundtrip(real_redis):
    await push_job(real_redis, {"jobId": "1", "documentId": "2"})

    raw = await pop_job(real_redis, timeout=1)

    assert json.loads(raw) == {"jobId": "1", "documentId": "2"}
    assert await real_redis.llen(queue_module.PROCESSING) == 1

    await ack_job(real_redis, raw)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_jobs_are_processed_in_fifo_order(real_redis):
    await push_job(real_redis, {"n": 1})
    await push_job(real_redis, {"n": 2})

    first = json.loads(await pop_job(real_redis, timeout=1))
    second = json.loads(await pop_job(real_redis, timeout=1))

    assert first["n"] == 1
    assert second["n"] == 2


@pytest.mark.integration
@pytest.mark.asyncio
async def test_queue_length_reflects_pushed_jobs(real_redis):
    assert await queue_length(real_redis) == 0

    await push_job(real_redis, {"n": 1})
    await push_job(real_redis, {"n": 2})

    assert await queue_length(real_redis) == 2


@pytest.mark.integration
@pytest.mark.asyncio
async def test_delayed_job_is_promoted_after_delay(real_redis):
    await schedule_delayed(real_redis, {"n": 1}, 0)

    moved = await promote_due_jobs(real_redis)

    assert moved == 1
    raw = await pop_job(real_redis, timeout=1)
    assert json.loads(raw) == {"n": 1}
