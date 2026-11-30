import asyncio
import logging
import os
import httpx
from redis.asyncio import Redis

import asyncpg

from app.config.config import get_embedding_model, get_upload_dir
from app.db.db import (
    claim_job,
    fetch_document,
    fetch_job,
    replace_chunks,
    schedule_retry,
    set_document_content,
    set_document_status,
    set_job_done,
    set_job_failed,
    set_job_progress,
)
from app.ollama.ollama import embed
from app.pipeline.chunking import chunk_text
from app.pipeline.extract import extract_text
from app.queue.redis import clear_recovery_lock, schedule_delayed


logger = logging.getLogger(__name__)

JOB_TYPE_INGEST = "ingest"
JOB_TYPE_INGEST_FILE = "ingest_file"

RETRY_BASE_DELAY = 5
RETRY_MAX_DELAY = 300


def retry_delay(attempts: int) -> int:
    return min(RETRY_BASE_DELAY * (3 ** min(attempts, 10)), RETRY_MAX_DELAY)


async def process_job(
    pool: asyncpg.Pool,
    job_id: str,
    document_id: str,
    rdb: Redis
) -> None:
    job = await fetch_job(pool, job_id)
    if job is None:
        logger.warning("job %s not found; dropping queue message", job_id)
        return

    if job["status"] == "SUCCEEDED":
        logger.info("job %s is already SUCCEEDED, skipping", job_id)
        return

    job_document_id = job["document_id"]
    if job_document_id is not None and str(job_document_id) != document_id:
        logger.error(
            "job %s belongs to document %s, not %s; dropping queue message",
            job_id,
            job_document_id,
            document_id,
        )
        return

    if not await claim_job(pool, job_id):
        logger.info("job %s is not claimable; skipping duplicate message", job_id)
        return

    try:
        await clear_recovery_lock(rdb, job_id)
    except Exception:
        logger.exception("could not clear recovery lock for job %s", job_id)

    try:
        await set_document_status(pool, document_id, "PROCESSING")

        document = await fetch_document(pool, document_id)
        if document is None:
            raise ValueError(f"document {document_id} not found")

        text = await get_document_text(
            pool, job_id, document_id, job, document
        )

        if not text or not text.strip():
            raise ValueError(f"document {document_id} has no content")

        await ingest_text(pool, job_id, document_id, text)

    except Exception as err:
        attempts = int(job["attempts"] or 0)
        next_attempt = attempts + 1
        max_attempts = int(job["max_attempts"] or 3)

        if is_retriable_error(err) and next_attempt < max_attempts:
            delay = retry_delay(attempts)

            await schedule_retry(pool, job_id, document_id, delay, str(err))

            try:
                await schedule_delayed(
                    rdb,
                    {"jobId": job_id, "documentId": document_id},
                    delay,
                )
            except Exception:
                logger.exception(
                    "could not schedule delayed retry for job %s; "
                    "the recovery loop will enqueue it",
                    job_id,
                )

            logger.warning(
                "job %s failed with a retriable error; retry scheduled in %ds: %s",
                job_id,
                delay,
                err,
            )
            return

        logger.exception("job %s failed permanently", job_id)
        await mark_failed(pool, job_id, document_id, err)


async def get_document_text(
    pool: asyncpg.Pool,
    job_id: str,
    document_id: str,
    job,
    document,
) -> str:
    job_type = job["job_type"]

    if job_type == JOB_TYPE_INGEST:
        return document["content"]

    if job_type != JOB_TYPE_INGEST_FILE:
        raise ValueError(f"unsupported job type: {job_type}")

    content = document["content"]
    if content and content.strip():
        return content

    storage_path = document["storage_path"]
    if not storage_path:
        raise ValueError(f"document {document_id} has no storage_path")

    path = storage_path
    if not os.path.isabs(path):
        path = os.path.join(get_upload_dir(), path)

    await set_job_progress(pool, job_id, "extract", 10)

    text = await asyncio.to_thread(
        extract_text,
        path,
        document["mime_type"],
    )

    if not text or not text.strip():
        raise ValueError(f"document {document_id} produced no extractable text")

    await set_document_content(pool, document_id, text)

    return text


async def ingest_text(
    pool: asyncpg.Pool,
    job_id: str,
    document_id: str,
    text: str,
) -> None:
    chunks = chunk_text(text)
    if not chunks:
        raise ValueError(f"document {document_id} produced no chunks")

    await set_job_progress(pool, job_id, "chunk", 30)

    vectors = await embed([chunk.text for chunk in chunks])
    if len(vectors) != len(chunks):
        raise ValueError(
            f"embedding count mismatch: {len(vectors)} vectors "
            f"for {len(chunks)} chunks"
        )

    await set_job_progress(pool, job_id, "embed", 70)

    await replace_chunks(
        pool,
        document_id,
        chunks,
        vectors,
        embedding_model=get_embedding_model(),
    )

    await set_job_progress(pool, job_id, "store", 90)

    await set_document_status(pool, document_id, "READY")
    await set_job_done(pool, job_id)

    logger.info(
        "job %s done: document %s, %d chunks",
        job_id,
        document_id,
        len(chunks),
    )


async def mark_failed(
    pool: asyncpg.Pool,
    job_id: str,
    document_id: str,
    err: Exception,
) -> None:
    failures = []

    try:
        await set_document_status(pool, document_id, "FAILED")
    except Exception as status_err:
        logger.exception("could not mark document %s as FAILED", document_id)
        failures.append(status_err)

    try:
        await set_job_failed(pool, job_id, err)
    except Exception as job_err:
        logger.exception("could not mark job %s as FAILED", job_id)
        failures.append(job_err)

    if failures:
        raise RuntimeError(
            f"could not persist FAILED status for job {job_id}"
        ) from failures[0]


def is_retriable_error(err: Exception) -> bool:
    if isinstance(err, (ValueError, FileNotFoundError)):
        return False

    if isinstance(err, (httpx.RequestError, asyncio.TimeoutError)):
        return True

    if isinstance(err, (
        asyncpg.InterfaceError,
        asyncpg.PostgresConnectionError,
        asyncpg.TooManyConnectionsError,
        asyncpg.CannotConnectNowError,
    )):
        return True

    if isinstance(err, httpx.HTTPStatusError):
        return err.response.status_code >= 500 or err.response.status_code == 429

    return False
