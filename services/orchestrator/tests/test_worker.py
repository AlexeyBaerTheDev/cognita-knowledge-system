import asyncio

import pytest

from app import worker


def test_parse_payload_returns_ids():
    job_id, document_id = worker.parse_payload(
        '{"jobId": "job-1", "documentId": "doc-1"}'
    )

    assert (job_id, document_id) == ("job-1", "doc-1")


def test_parse_payload_accepts_non_string_ids():
    job_id, document_id = worker.parse_payload(
        '{"jobId": 1, "documentId": 2}'
    )

    assert (job_id, document_id) == ("1", "2")


@pytest.mark.parametrize(
    "raw",
    [
        "not json",
        "[]",
        "null",
        '{"jobId": "job-1"}',
        '{"documentId": "doc-1"}',
        '{"jobId": "", "documentId": "doc-1"}',
    ],
)
def test_parse_payload_rejects_bad_messages(raw):
    with pytest.raises(ValueError):
        worker.parse_payload(raw)


@pytest.mark.asyncio
async def test_handle_message_processes_valid_payload(monkeypatch):
    calls = []

    async def fake_process_job(pool, job_id, document_id, rdb):
        calls.append((pool, job_id, document_id, rdb))

    monkeypatch.setattr(worker, "process_job", fake_process_job)
    pool = object()
    rdb = object()

    result = await worker.handle_message(
        pool, '{"jobId": "job-1", "documentId": "doc-1"}', rdb
    )

    assert result is True
    assert calls == [(pool, "job-1", "doc-1", rdb)]


@pytest.mark.asyncio
async def test_handle_message_survives_job_failure(monkeypatch):
    async def failing_process_job(pool, job_id, document_id, rdb):
        raise RuntimeError("boom")

    monkeypatch.setattr(worker, "process_job", failing_process_job)

    result = await worker.handle_message(
        object(), '{"jobId": "job-1", "documentId": "doc-1"}', object()
    )

    assert result is False


@pytest.mark.asyncio
async def test_handle_message_drops_broken_json(monkeypatch):
    calls = []

    async def fake_process_job(pool, job_id, document_id, rdb):
        calls.append((job_id, document_id))

    monkeypatch.setattr(worker, "process_job", fake_process_job)

    result = await worker.handle_message(object(), "{broken", object())

    assert result is True
    assert calls == []


@pytest.mark.asyncio
async def test_retry_loop_exits_when_stopped():
    stop = asyncio.Event()
    stop.set()

    await worker.retry_loop(object(), stop)


@pytest.mark.asyncio
async def test_recover_pending_jobs_enqueues_due_rows(monkeypatch):
    rows = [
        {"id": "job-1", "document_id": "doc-1"},
        {"id": "job-2", "document_id": "doc-2"},
    ]
    pushed = []

    async def fake_find_due_pending_jobs(pool):
        return rows

    async def fake_enqueue_recovery(rdb, job_id, document_id):
        pushed.append((rdb, job_id, document_id))
        return job_id == "job-1"

    monkeypatch.setattr(worker, "find_due_pending_jobs", fake_find_due_pending_jobs)
    monkeypatch.setattr(worker, "enqueue_recovery", fake_enqueue_recovery)
    rdb = object()

    moved = await worker.recover_pending_jobs(object(), rdb)

    assert moved == 1
    assert pushed == [
        (rdb, "job-1", "doc-1"),
        (rdb, "job-2", "doc-2"),
    ]


@pytest.mark.asyncio
async def test_reap_stuck_jobs_once_schedules_retry(monkeypatch):
    reaped = [
        {
            "id": "job-1",
            "document_id": "doc-1",
            "outcome": "retry",
            "delay": 15,
        },
        {
            "id": "job-2",
            "document_id": "doc-2",
            "outcome": "failed",
            "delay": 0,
        },
    ]
    delayed = []

    async def fake_reap(pool, timeout_seconds):
        assert timeout_seconds == 1800
        return reaped

    async def fake_schedule_delayed(rdb, payload, delay):
        delayed.append((rdb, payload, delay))

    monkeypatch.setattr(worker, "reap_stuck_db_jobs", fake_reap)
    monkeypatch.setattr(worker, "schedule_delayed", fake_schedule_delayed)
    rdb = object()

    count = await worker.reap_stuck_jobs_once(object(), rdb)

    assert count == 2
    assert delayed == [
        (
            rdb,
            {"jobId": "job-1", "documentId": "doc-1"},
            15,
        )
    ]


@pytest.mark.asyncio
async def test_reap_stuck_jobs_once_survives_delayed_queue_failure(monkeypatch):
    async def fake_reap(pool, timeout_seconds):
        return [
            {
                "id": "job-1",
                "document_id": "doc-1",
                "outcome": "retry",
                "delay": 5,
            }
        ]

    async def broken_schedule(rdb, payload, delay):
        raise RuntimeError("redis is down")

    monkeypatch.setattr(worker, "reap_stuck_db_jobs", fake_reap)
    monkeypatch.setattr(worker, "schedule_delayed", broken_schedule)

    assert await worker.reap_stuck_jobs_once(object(), object()) == 1
