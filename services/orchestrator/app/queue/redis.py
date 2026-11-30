import json
import time

import redis.asyncio as aioredis
from redis.asyncio import Redis

from app.config.config import get_redis_url


QUEUE = "jobs"
PROCESSING = "jobs:processing"
PROCESSING_LEASES = "jobs:processing:leases"
DELAYED = "jobs:delayed"
RECOVERY_LOCK_PREFIX = "jobs:recovery:"


def get_redis_client() -> Redis:
    return aioredis.from_url(
        get_redis_url(),
        decode_responses=True,
        health_check_interval=30,
        socket_timeout=None,
    )


async def ping(rdb: Redis) -> bool:
    return await rdb.ping()


async def queue_length(rdb: Redis) -> int:
    return await rdb.llen(QUEUE)


async def processing_length(rdb: Redis) -> int:
    return await rdb.llen(PROCESSING)


async def push_job(rdb: Redis, payload: dict) -> None:
    await rdb.lpush(QUEUE, json.dumps(payload))


async def push_ready_job(rdb: Redis, payload: dict) -> None:
    """Put a due retry/recovered job at the front (oldest end) of the queue."""
    await rdb.rpush(QUEUE, json.dumps(payload))


async def pop_job(rdb: Redis, timeout: int = 5) -> str | None:
    """Atomically move the oldest job to the processing list."""
    raw = await rdb.blmove(
        QUEUE,
        PROCESSING,
        timeout,
        src="RIGHT",
        dest="LEFT",
    )
    if raw is not None:
        await rdb.zadd(PROCESSING_LEASES, {raw: time.time()})
    return raw


async def ack_job(rdb: Redis, raw: str) -> None:
    """Remove a successfully handled job from the processing list."""
    # Remove every copy of an identical payload: duplicate deliveries are
    # expected, and the database claim guarantees a single real execution.
    await rdb.lrem(PROCESSING, 0, raw)
    await rdb.zrem(PROCESSING_LEASES, raw)


async def requeue_processing(rdb: Redis, limit: int = 1000) -> int:
    """Move jobs left in the processing list back to the queue.

    Used on worker startup. This is safe with multiple workers because the
    database claim is atomic; a duplicate message is simply acknowledged.
    """
    moved = 0
    while moved < limit:
        raw = await rdb.lmove(
            PROCESSING,
            QUEUE,
            src="LEFT",
            dest="RIGHT",
        )
        if raw is None:
            break
        await rdb.zrem(PROCESSING_LEASES, raw)
        moved += 1
    return moved


async def requeue_stale_processing(
    rdb: Redis,
    timeout: int,
    limit: int = 10,
) -> int:
    """Requeue processing-list entries whose worker lease has expired."""
    cutoff = time.time() - timeout
    items = await rdb.zrangebyscore(
        PROCESSING_LEASES,
        "-inf",
        cutoff,
        start=0,
        num=limit,
    )

    moved = 0
    for raw in items:
        if await rdb.lrem(PROCESSING, 1, raw):
            await rdb.rpush(QUEUE, raw)
            moved += 1
        await rdb.zrem(PROCESSING_LEASES, raw)

    return moved


async def close(rdb: Redis) -> None:
    await rdb.aclose()


async def schedule_delayed(rdb: Redis, payload: dict, delay: int) -> None:
    score = time.time() + max(delay, 0)
    await rdb.zadd(DELAYED, {json.dumps(payload): score})


async def promote_due_jobs(rdb: Redis, limit: int = 10) -> int:
    now = time.time()
    items = await rdb.zrangebyscore(DELAYED, 0, now, start=0, num=limit)

    moved = 0
    for payload in reversed(items):
        if await rdb.zrem(DELAYED, payload):
            await rdb.rpush(QUEUE, payload)
            moved += 1

    return moved


async def enqueue_recovery(
    rdb: Redis,
    job_id: str,
    document_id: str,
    lock_ttl: int = 60,
) -> bool:
    """Enqueue a due PENDING job at most once per lock TTL."""
    key = f"{RECOVERY_LOCK_PREFIX}{job_id}"
    acquired = await rdb.set(key, "1", nx=True, ex=lock_ttl)
    if not acquired:
        return False

    try:
        await push_ready_job(rdb, {"jobId": job_id, "documentId": document_id})
    except Exception:
        await rdb.delete(key)
        raise

    return True


async def clear_recovery_lock(rdb: Redis, job_id: str) -> None:
    await rdb.delete(f"{RECOVERY_LOCK_PREFIX}{job_id}")
