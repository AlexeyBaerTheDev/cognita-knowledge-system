import asyncio
import logging
import os

import asyncpg

from app.config.config import get_embedding_model, get_upload_dir
from app.db.db import (
    fetch_document,
    fetch_job,
    replace_chunks,
    set_document_content,
    set_document_status,
    set_job_done,
    set_job_failed,
    set_job_progress,
    set_job_running,
)
from app.ollama.ollama import embed
from app.pipeline.chunking import chunk_text
from app.pipeline.extract import extract_text

logger = logging.getLogger(__name__)

JOB_TYPE_INGEST = "ingest"
JOB_TYPE_INGEST_FILE = "ingest_file"


async def process_job(
    pool: asyncpg.Pool,
    job_id: str,
    document_id: str,
) -> None:
    job = await fetch_job(pool, job_id)
    if job is None:
        raise ValueError(f"job {job_id} not found")

    if job["status"] == "SUCCEEDED":
        logger.info("job %s is already SUCCEEDED, skipping", job_id)
        return

    job_document_id = job["document_id"]
    if job_document_id is not None and str(job_document_id) != document_id:
        raise ValueError(
            f"job {job_id} belongs to document {job_document_id}, "
            f"not {document_id}"
        )

    try:
        await set_job_running(pool, job_id)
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
        await mark_failed(pool, job_id, document_id, err)
        raise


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
    try:
        await set_document_status(pool, document_id, "FAILED")
    except Exception:
        logger.exception("could not mark document %s as FAILED", document_id)

    try:
        await set_job_failed(pool, job_id, err)
    except Exception:
        logger.exception("could not mark job %s as FAILED", job_id)
