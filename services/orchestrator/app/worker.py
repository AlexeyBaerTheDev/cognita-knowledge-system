import asyncio
import json
import logging
import signal

from contextlib import suppress
from redis.asyncio import Redis

from app.config.config import (
    get_database_url,
    get_job_reaper_interval_seconds,
    get_job_recovery_interval_seconds,
    get_job_stuck_timeout_seconds,
    get_processing_timeout_seconds,
)
from app.db.db import (
    create_pool,
    find_due_pending_jobs,
    reap_stuck_jobs as reap_stuck_db_jobs,
)
from app.pipeline.ingest import process_job
from app.queue.redis import (
    ack_job,
    close,
    enqueue_recovery,
    get_redis_client,
    pop_job,
    promote_due_jobs,
    requeue_processing,
    requeue_stale_processing,
    schedule_delayed,
)

POLL_TIMEOUT = 5
RETRY_PROMOTE_INTERVAL = 1
PROCESSING_REAPER_INTERVAL = 30

logger = logging.getLogger(__name__)


async def retry_loop(rdb: Redis, stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            moved = await promote_due_jobs(rdb)
            if moved:
                logger.info("promoted %d delayed jobs", moved)
        except Exception:
            logger.exception("could not promote delayed jobs")

        await asyncio.sleep(RETRY_PROMOTE_INTERVAL)


async def recover_pending_jobs(pool, rdb: Redis) -> int:
    rows = await find_due_pending_jobs(pool)
    moved = 0

    for row in rows:
        if await enqueue_recovery(
            rdb,
            str(row["id"]),
            str(row["document_id"]),
        ):
            moved += 1

    return moved


async def recovery_loop(pool, rdb: Redis, stop: asyncio.Event) -> None:
    interval = get_job_recovery_interval_seconds()

    while not stop.is_set():
        try:
            moved = await recover_pending_jobs(pool, rdb)
            if moved:
                logger.warning("recovered %d due PENDING jobs", moved)
        except Exception:
            logger.exception("could not recover pending jobs")

        await asyncio.sleep(interval)


async def reap_stuck_jobs_once(pool, rdb: Redis) -> int:
    reaped = await reap_stuck_db_jobs(
        pool,
        timeout_seconds=get_job_stuck_timeout_seconds(),
    )

    for item in reaped:
        if item["outcome"] == "retry":
            try:
                await schedule_delayed(
                    rdb,
                    {
                        "jobId": item["id"],
                        "documentId": item["document_id"],
                    },
                    item["delay"],
                )
            except Exception:
                logger.exception(
                    "could not schedule delayed retry for reaped job %s; "
                    "the recovery loop will enqueue it",
                    item["id"],
                )
            logger.warning(
                "reaped stuck job %s; retry scheduled in %ds",
                item["id"],
                item["delay"],
            )
        else:
            logger.error("reaped stuck job %s; attempts exhausted", item["id"])

    return len(reaped)


async def reaper_loop(pool, rdb: Redis, stop: asyncio.Event) -> None:
    interval = get_job_reaper_interval_seconds()

    while not stop.is_set():
        try:
            await reap_stuck_jobs_once(pool, rdb)
        except Exception:
            logger.exception("could not reap stuck jobs")

        await asyncio.sleep(interval)


async def processing_recovery_loop(rdb: Redis, stop: asyncio.Event) -> None:
    timeout = get_processing_timeout_seconds()

    while not stop.is_set():
        try:
            moved = await requeue_stale_processing(rdb, timeout=timeout)
            if moved:
                logger.warning(
                    "requeued %d jobs with expired processing leases",
                    moved,
                )
        except Exception:
            logger.exception("could not recover the processing list")

        await asyncio.sleep(PROCESSING_REAPER_INTERVAL)


def parse_payload(raw: str) -> tuple[str, str]:
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("job payload must be a JSON object")

    job_id = data.get("jobId")
    document_id = data.get("documentId")
    if not job_id or not document_id:
        raise ValueError("job payload must contain jobId and documentId")

    return str(job_id), str(document_id)


async def handle_message(pool, raw: str, rdb: Redis) -> bool:
    """Handle one queue message.

    True means the message is safe to acknowledge. False means it should be
    left in the processing list so the recovery loop can try it again.
    """
    try:
        job_id, document_id = parse_payload(raw)
    except (json.JSONDecodeError, ValueError):
        logger.error("invalid job payload; dropping message: %r", raw)
        return True

    try:
        await process_job(pool, job_id, document_id, rdb)
    except Exception:
        logger.exception("job %s crashed", job_id)
        return False

    return True


async def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)

    pool = await create_pool(get_database_url())
    rdb = get_redis_client()
    stop = asyncio.Event()

    try:
        moved = await requeue_processing(rdb)
        if moved:
            logger.warning(
                "moved %d jobs from the processing list back to the queue",
                moved,
            )
    except Exception:
        logger.exception("could not recover the processing list on startup")

    tasks = [
        asyncio.create_task(retry_loop(rdb, stop)),
        asyncio.create_task(recovery_loop(pool, rdb, stop)),
        asyncio.create_task(reaper_loop(pool, rdb, stop)),
        asyncio.create_task(processing_recovery_loop(rdb, stop)),
    ]

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # pragma: no cover - not on POSIX
            pass

    logger.info("worker started, waiting for jobs")
    try:
        while not stop.is_set():
            try:
                raw = await pop_job(rdb, timeout=POLL_TIMEOUT)
            except Exception:
                logger.exception("could not read from the queue")
                await asyncio.sleep(1)
                continue

            if raw is None:
                continue

            if await handle_message(pool, raw, rdb):
                try:
                    await ack_job(rdb, raw)
                except Exception:
                    logger.exception(
                        "could not acknowledge job; it will be recovered"
                    )
    finally:
        for task in tasks:
            task.cancel()
        for task in tasks:
            with suppress(asyncio.CancelledError):
                await task

        try:
            await close(rdb)
        finally:
            await pool.close()
        logger.info("worker stopped")


if __name__ == "__main__":
    asyncio.run(main())
