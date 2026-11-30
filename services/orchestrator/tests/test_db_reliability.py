from unittest.mock import AsyncMock

import pytest

from app.db import db


class AsyncContext:
    def __init__(self, value):
        self.value = value

    async def __aenter__(self):
        return self.value

    async def __aexit__(self, exc_type, exc, tb):
        return False


class FakeConn:
    def __init__(self, rows=None):
        self.rows = rows or []
        self.executed = []
        self.fetch_args = None

    def transaction(self):
        return AsyncContext(self)

    async def fetch(self, *args):
        self.fetch_args = args
        return self.rows

    async def execute(self, *args):
        self.executed.append(args)


class FakePool:
    def __init__(self, conn):
        self.conn = conn

    def acquire(self):
        return AsyncContext(self.conn)


@pytest.mark.asyncio
async def test_claim_job_returns_true_when_row_updated():
    pool = AsyncMock()
    pool.fetchrow.return_value = {"id": "job-1"}

    claimed = await db.claim_job(pool, "job-1")

    assert claimed is True
    sql = pool.fetchrow.await_args.args[0]
    assert "status='RUNNING'" in sql
    assert "status='PENDING'" in sql
    assert "next_attempt_at IS NULL OR next_attempt_at <= now()" in sql


@pytest.mark.asyncio
async def test_claim_job_returns_false_for_duplicate():
    pool = AsyncMock()
    pool.fetchrow.return_value = None

    assert await db.claim_job(pool, "job-1") is False


@pytest.mark.asyncio
async def test_schedule_retry_updates_job_and_document():
    conn = FakeConn()
    pool = FakePool(conn)

    await db.schedule_retry(pool, "job-1", "doc-1", 15, "ollama down")

    assert len(conn.executed) == 2
    job_sql, delay, error, job_id = conn.executed[0]
    assert "attempts = attempts + 1" in job_sql
    assert "status = 'PENDING'" in job_sql
    assert (delay, error, job_id) == (15, "ollama down", "job-1")

    doc_sql, doc_id = conn.executed[1]
    assert "status = 'PENDING'" in doc_sql
    assert doc_id == "doc-1"


@pytest.mark.asyncio
async def test_find_due_pending_jobs_queries_retries_and_stale_new_jobs():
    pool = AsyncMock()
    pool.fetch.return_value = [{"id": "job-1", "document_id": "doc-1"}]

    rows = await db.find_due_pending_jobs(
        pool,
        limit=5,
        initial_grace_seconds=60,
    )

    assert rows == [{"id": "job-1", "document_id": "doc-1"}]
    sql, grace, limit = pool.fetch.await_args.args
    assert "next_attempt_at <= now()" in sql
    assert "created_at <= now()" in sql
    assert (grace, limit) == (60, 5)


@pytest.mark.asyncio
async def test_reap_stuck_jobs_retries_or_fails_and_increments_attempts():
    rows = [
        {
            "id": "job-1",
            "document_id": "doc-1",
            "attempts": 0,
            "max_attempts": 3,
        },
        {
            "id": "job-2",
            "document_id": "doc-2",
            "attempts": 2,
            "max_attempts": 3,
        },
    ]
    conn = FakeConn(rows)
    pool = FakePool(conn)

    reaped = await db.reap_stuck_jobs(
        pool,
        timeout_seconds=1800,
        limit=10,
        base_delay=5,
    )

    assert reaped == [
        {
            "id": "job-1",
            "document_id": "doc-1",
            "outcome": "retry",
            "delay": 5,
        },
        {
            "id": "job-2",
            "document_id": "doc-2",
            "outcome": "failed",
            "delay": 0,
        },
    ]

    select_sql, timeout, limit = conn.fetch_args
    assert "FOR UPDATE SKIP LOCKED" in select_sql
    assert "status = 'RUNNING'" in select_sql
    assert (timeout, limit) == (1800, 10)

    assert len(conn.executed) == 4
    retry_sql, retry_job_id, retry_attempts, retry_delay = conn.executed[0]
    assert "status='PENDING'" in retry_sql
    assert (retry_job_id, retry_attempts, retry_delay) == ("job-1", 1, 5)

    fail_sql, fail_job_id, fail_attempts = conn.executed[2]
    assert "status='FAILED'" in fail_sql
    assert (fail_job_id, fail_attempts) == ("job-2", 3)


@pytest.mark.asyncio
async def test_set_job_failed_increments_attempts_and_clears_next_attempt():
    pool = AsyncMock()

    await db.set_job_failed(pool, "job-1", RuntimeError("boom"))

    sql, job_id, message = pool.execute.await_args.args
    assert "attempts=attempts + 1" in sql
    assert "next_attempt_at=NULL" in sql
    assert job_id == "job-1"
    assert message == "boom"


@pytest.mark.asyncio
async def test_set_job_done_clears_next_attempt():
    pool = AsyncMock()

    await db.set_job_done(pool, "job-1")

    sql, job_id = pool.execute.await_args.args
    assert "next_attempt_at=NULL" in sql
    assert job_id == "job-1"
