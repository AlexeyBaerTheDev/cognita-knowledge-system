import asyncpg
from pgvector.asyncpg import register_vector


async def create_pool(dsn: str) -> asyncpg.Pool:
    async def init(conn):
        await register_vector(conn)
    return await asyncpg.create_pool(dsn, init=init, min_size=1, max_size=10)


async def set_document_status(pool: asyncpg.Pool, doc_id: str, status: str) -> None:
    await pool.execute(
        """
        UPDATE documents 
        SET status=$2, 
            updated_at=now() 
        WHERE id=$1::uuid
        """,
       doc_id, status,
    )


async def claim_job(pool: asyncpg.Pool, job_id: str) -> bool:
    """Atomically move a due PENDING job to RUNNING.

    The status and next_attempt_at checks make duplicate queue messages
    harmless: only the first worker can claim the job.
    """
    row = await pool.fetchrow(
        """
        UPDATE processing_jobs 
        SET status='RUNNING', 
            current_step='started', 
            progress=0,
            error_message=NULL, 
            started_at=now(), 
            finished_at=NULL,
            next_attempt_at=NULL
        WHERE id=$1::uuid
          AND status='PENDING'
          AND (next_attempt_at IS NULL OR next_attempt_at <= now())
        RETURNING id
        """,
        job_id,
    )
    return row is not None


async def set_job_progress(pool: asyncpg.Pool, job_id: str, step: str, progress: int) -> None:
    await pool.execute(
        """
        UPDATE processing_jobs 
        SET current_step=$2, 
            progress=$3 
        WHERE id=$1::uuid
        """,
        job_id, step, progress,
    )


async def set_job_done(pool: asyncpg.Pool, job_id: str) -> None:
    await pool.execute(
        """
        UPDATE processing_jobs 
        SET status='SUCCEEDED', 
            current_step='done', 
            progress=100, 
            error_message=NULL, 
            next_attempt_at=NULL,
            finished_at=now() 
        WHERE id=$1::uuid
        """,
        job_id,
    )


async def set_job_failed(pool: asyncpg.Pool, job_id: str, err: Exception) -> None:
    await pool.execute(
        """
        UPDATE processing_jobs 
        SET status='FAILED', 
            attempts=attempts + 1,
            error_message=$2, 
            current_step='FAILED', 
            next_attempt_at=NULL,
            finished_at=now() 
        WHERE id=$1::uuid
        """,
        job_id, str(err)[:1000],
    )


async def fetch_document(pool: asyncpg.Pool, doc_id: str) -> asyncpg.Record | None:
    return await pool.fetchrow(
        """
        SELECT source_type, 
               content, 
               storage_path,
               mime_type
        FROM documents 
        WHERE id=$1::uuid
        """,
        doc_id,
    )


async def fetch_job(pool: asyncpg.Pool, job_id: str) -> asyncpg.Record | None:
    return await pool.fetchrow(
        """
        SELECT id, 
               document_id, 
               status,
               job_type,
               attempts,
               max_attempts,
               next_attempt_at
        FROM processing_jobs 
        WHERE id=$1::uuid
        """,
        job_id,
    )


async def replace_chunks(
    pool: asyncpg.Pool,
    doc_id: str,
    chunks,
    vectors,
    embedding_model: str | None = None,
) -> None:
    if len(chunks) != len(vectors):
        raise ValueError("chunks and vectors length mismatch")
    
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute(
                "DELETE FROM document_chunks WHERE document_id=$1::uuid", doc_id
            )
            await conn.executemany(
                """INSERT INTO document_chunks
                     (document_id, chunk_index, content, start_offset, end_offset,
                      embedding, embedding_model)
                   VALUES ($1::uuid, $2, $3, $4, $5, $6, $7)""",
                [
                    (doc_id, c.index, c.text, c.start, c.end, v, embedding_model)
                    for c, v in zip(chunks, vectors)
                ],
            )


async def search_chunks(pool: asyncpg.Pool, vector, limit):
    return await pool.fetch(
        """
        SELECT c.document_id::text AS document_id,
               c.chunk_index,
               c.content,
               1 - (c.embedding <=> $1) AS score
        FROM document_chunks c
        JOIN documents d ON d.id = c.document_id
        WHERE c.embedding IS NOT NULL
          AND d.status = 'READY'
        ORDER BY c.embedding <=> $1
        LIMIT $2
        """,
        vector, limit,
    )


async def set_document_content(pool: asyncpg.Pool, doc_id: str, content: str) -> None:
    await pool.execute(
        """
        UPDATE documents
        SET content=$2,
            updated_at=now()
        WHERE id=$1::uuid
        """,
        doc_id, content,
    )


async def schedule_retry(
    pool: asyncpg.Pool,
    job_id: str,
    doc_id: str,
    delay: int,
    err_msg: str,
) -> None:
    """Record a retry in PostgreSQL.

    Queue scheduling is deliberately separate: the caller adds the job to
    Redis after this transaction commits. If Redis is unavailable, the
    recovery loop will enqueue the job when next_attempt_at is due.
    """
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute(
                """
                UPDATE processing_jobs
                SET attempts = attempts + 1,
                    next_attempt_at = now() + $1 * interval '1 second',
                    error_message = $2,
                    status = 'PENDING',
                    current_step = 'retry',
                    progress = 0,
                    started_at = NULL,
                    finished_at = NULL
                WHERE id = $3::uuid
                """,
                delay, err_msg[:1000], job_id,
            )

            await conn.execute(
                """
                UPDATE documents
                SET status = 'PENDING',
                    updated_at = now()
                WHERE id = $1::uuid 
                """,
                doc_id,
            )


async def find_due_pending_jobs(
    pool: asyncpg.Pool,
    limit: int = 10,
    initial_grace_seconds: int = 60,
):
    """Find PENDING jobs that should be (re)enqueued.

    Retries are due when next_attempt_at is in the past. New jobs normally
    have a NULL next_attempt_at and are pushed by the API; the grace period
    recovers a new job if that initial push was lost.
    """
    return await pool.fetch(
        """
        SELECT id, document_id
        FROM processing_jobs
        WHERE status = 'PENDING'
          AND document_id IS NOT NULL
          AND (
              (next_attempt_at IS NOT NULL AND next_attempt_at <= now())
              OR (
                  next_attempt_at IS NULL
                  AND created_at <= now() - $1 * interval '1 second'
              )
          )
        ORDER BY COALESCE(next_attempt_at, created_at)
        LIMIT $2
        """,
        initial_grace_seconds,
        limit,
    )


async def reap_stuck_jobs(
    pool: asyncpg.Pool,
    timeout_seconds: int,
    limit: int = 10,
    base_delay: int = 5,
    max_delay: int = 300,
):
    """Recover jobs stuck in RUNNING for longer than timeout_seconds.

    A stuck run counts as a failed attempt. If attempts remain, the job is
    moved back to PENDING with a retry delay; otherwise it becomes FAILED.
    Returns a list of reaped rows with id, document_id, outcome and delay.
    """
    reaped = []

    async with pool.acquire() as conn:
        async with conn.transaction():
            rows = await conn.fetch(
                """
                SELECT id, document_id, attempts, max_attempts
                FROM processing_jobs
                WHERE status = 'RUNNING'
                  AND document_id IS NOT NULL
                  AND started_at IS NOT NULL
                  AND started_at < now() - $1 * interval '1 second'
                ORDER BY started_at
                LIMIT $2
                FOR UPDATE SKIP LOCKED
                """,
                timeout_seconds,
                limit,
            )

            for row in rows:
                attempts = int(row["attempts"] or 0)
                max_attempts = int(row["max_attempts"] or 3)
                next_attempt = attempts + 1
                job_id = row["id"]
                document_id = row["document_id"]

                if next_attempt < max_attempts:
                    delay = min(
                        base_delay * (3 ** min(attempts, 10)),
                        max_delay,
                    )
                    await conn.execute(
                        """
                        UPDATE processing_jobs
                        SET status='PENDING',
                            attempts=$2,
                            next_attempt_at=now() + $3 * interval '1 second',
                            error_message='job timed out while RUNNING',
                            current_step='retry',
                            progress=0,
                            started_at=NULL,
                            finished_at=NULL
                        WHERE id=$1::uuid
                        """,
                        job_id, next_attempt, delay,
                    )
                    await conn.execute(
                        """
                        UPDATE documents
                        SET status='PENDING',
                            updated_at=now()
                        WHERE id=$1::uuid
                        """,
                        document_id,
                    )
                    reaped.append({
                        "id": str(job_id),
                        "document_id": str(document_id),
                        "outcome": "retry",
                        "delay": delay,
                    })
                else:
                    await conn.execute(
                        """
                        UPDATE processing_jobs
                        SET status='FAILED',
                            attempts=$2,
                            next_attempt_at=NULL,
                            error_message='job timed out while RUNNING',
                            current_step='FAILED',
                            finished_at=now()
                        WHERE id=$1::uuid
                        """,
                        job_id, next_attempt,
                    )
                    await conn.execute(
                        """
                        UPDATE documents
                        SET status='FAILED',
                            updated_at=now()
                        WHERE id=$1::uuid
                        """,
                        document_id,
                    )
                    reaped.append({
                        "id": str(job_id),
                        "document_id": str(document_id),
                        "outcome": "failed",
                        "delay": 0,
                    })

    return reaped
