import httpx
import pytest

from app.pipeline import ingest
from app.pipeline.chunking import Chunk


class Fakes:
    def __init__(self):
        self.calls: list[tuple] = []
        self.job = {
            "id": "job-1",
            "document_id": "doc-1",
            "status": "PENDING",
            "job_type": "ingest",
            "attempts": 0,
            "max_attempts": 3,
            "next_attempt_at": None,
        }
        self.document = {
            "source_type": "text",
            "content": "hello world",
            "storage_path": None,
            "mime_type": "text/plain",
        }
        self.chunks = [Chunk(index=0, text="hello world", start=0, end=11)]
        self.vectors = [[0.1] * 768]
        self.chunk_error = None
        self.embed_error = None
        self.replace_error = None
        self.failed_err = None
        self.embedding_model = "embeddinggemma"
        self.extract_error = None
        self.extracted_text = "extracted text"
        self.saved_content = None
        self.claim_result = True
        self.delayed_error = None

    def record(self, *call):
        self.calls.append(call)

    def names(self) -> list[str]:
        return [call[0] for call in self.calls]

    def statuses(self) -> list[str]:
        return [call[2] for call in self.calls if call[0] == "set_document_status"]

    def call(self, name: str):
        return next(call for call in self.calls if call[0] == name)


@pytest.fixture
def fakes(monkeypatch):
    f = Fakes()

    async def fetch_job(pool, job_id):
        f.record("fetch_job", job_id)
        return f.job

    async def claim_job(pool, job_id):
        f.record("claim_job", job_id)
        return f.claim_result

    async def clear_recovery_lock(rdb, job_id):
        f.record("clear_recovery_lock", job_id)

    async def fetch_document(pool, document_id):
        f.record("fetch_document", document_id)
        return f.document

    async def set_document_status(pool, document_id, status):
        f.record("set_document_status", document_id, status)

    async def set_job_progress(pool, job_id, step, progress):
        f.record("set_job_progress", step, progress)

    async def set_job_done(pool, job_id):
        f.record("set_job_done", job_id)

    async def set_job_failed(pool, job_id, err):
        f.record("set_job_failed", job_id)
        f.failed_err = err

    async def schedule_retry(pool, job_id, document_id, delay, err_msg):
        f.record("schedule_retry", job_id, document_id, delay, err_msg)

    async def schedule_delayed(rdb, payload, delay):
        f.record("schedule_delayed", payload, delay)
        if f.delayed_error is not None:
            raise f.delayed_error

    async def set_document_content(pool, document_id, content):
        f.record("set_document_content", document_id, content)
        f.saved_content = content

    def extract_text(path, mime_type):
        f.record("extract_text", path, mime_type)
        if f.extract_error is not None:
            raise f.extract_error
        return f.extracted_text

    def get_upload_dir():
        return "/uploads"

    def chunk_text(text):
        f.record("chunk_text", text)
        if f.chunk_error is not None:
            raise f.chunk_error
        return f.chunks

    async def embed(texts):
        f.record("embed", list(texts))
        if f.embed_error is not None:
            raise f.embed_error
        return f.vectors

    async def replace_chunks(pool, document_id, chunks, vectors, embedding_model=None):
        f.record("replace_chunks", document_id, chunks, vectors, embedding_model)
        if f.replace_error is not None:
            raise f.replace_error

    def get_embedding_model():
        return f.embedding_model

    monkeypatch.setattr(ingest, "fetch_job", fetch_job)
    monkeypatch.setattr(ingest, "claim_job", claim_job)
    monkeypatch.setattr(ingest, "clear_recovery_lock", clear_recovery_lock)
    monkeypatch.setattr(ingest, "fetch_document", fetch_document)
    monkeypatch.setattr(ingest, "set_document_status", set_document_status)
    monkeypatch.setattr(ingest, "set_job_progress", set_job_progress)
    monkeypatch.setattr(ingest, "set_job_done", set_job_done)
    monkeypatch.setattr(ingest, "set_job_failed", set_job_failed)
    monkeypatch.setattr(ingest, "schedule_retry", schedule_retry)
    monkeypatch.setattr(ingest, "schedule_delayed", schedule_delayed)
    monkeypatch.setattr(ingest, "set_document_content", set_document_content)
    monkeypatch.setattr(ingest, "extract_text", extract_text)
    monkeypatch.setattr(ingest, "get_upload_dir", get_upload_dir)
    monkeypatch.setattr(ingest, "chunk_text", chunk_text)
    monkeypatch.setattr(ingest, "embed", embed)
    monkeypatch.setattr(ingest, "replace_chunks", replace_chunks)
    monkeypatch.setattr(ingest, "get_embedding_model", get_embedding_model)

    return f


@pytest.mark.asyncio
async def test_process_job_happy_path(fakes):
    await ingest.process_job(object(), "job-1", "doc-1", object())

    assert fakes.names() == [
        "fetch_job",
        "claim_job",
        "clear_recovery_lock",
        "set_document_status",
        "fetch_document",
        "chunk_text",
        "set_job_progress",
        "embed",
        "set_job_progress",
        "replace_chunks",
        "set_job_progress",
        "set_document_status",
        "set_job_done",
    ]
    assert fakes.statuses() == ["PROCESSING", "READY"]

    steps = [call[1] for call in fakes.calls if call[0] == "set_job_progress"]
    assert steps == ["chunk", "embed", "store"]

    embed_call = next(call for call in fakes.calls if call[0] == "embed")
    assert embed_call[1] == ["hello world"]

    replace_call = next(call for call in fakes.calls if call[0] == "replace_chunks")
    assert replace_call[1] == "doc-1"
    assert replace_call[2] == fakes.chunks
    assert replace_call[3] == fakes.vectors
    assert replace_call[4] == "embeddinggemma"


@pytest.mark.asyncio
async def test_ingest_file_extracts_text_and_saves_content(fakes):
    fakes.job["job_type"] = "ingest_file"
    fakes.document["content"] = None
    fakes.document["storage_path"] = "doc-1.txt"
    fakes.extracted_text = "text from file"
    fakes.chunks = [Chunk(index=0, text="text from file", start=0, end=14)]
    fakes.vectors = [[0.1] * 768]

    await ingest.process_job(object(), "job-1", "doc-1", object())

    assert fakes.names() == [
        "fetch_job",
        "claim_job",
        "clear_recovery_lock",
        "set_document_status",
        "fetch_document",
        "set_job_progress",
        "extract_text",
        "set_document_content",
        "chunk_text",
        "set_job_progress",
        "embed",
        "set_job_progress",
        "replace_chunks",
        "set_job_progress",
        "set_document_status",
        "set_job_done",
    ]
    assert fakes.statuses() == ["PROCESSING", "READY"]

    steps = [call[1] for call in fakes.calls if call[0] == "set_job_progress"]
    assert steps == ["extract", "chunk", "embed", "store"]

    extract_call = next(call for call in fakes.calls if call[0] == "extract_text")
    assert extract_call[1] == "/uploads/doc-1.txt"
    assert extract_call[2] == "text/plain"

    assert fakes.saved_content == "text from file"

    chunk_call = next(call for call in fakes.calls if call[0] == "chunk_text")
    assert chunk_call[1] == "text from file"


@pytest.mark.asyncio
async def test_ingest_file_reuses_existing_content(fakes):
    fakes.job["job_type"] = "ingest_file"
    fakes.document["content"] = "already extracted"
    fakes.document["storage_path"] = "doc-1.pdf"

    await ingest.process_job(object(), "job-1", "doc-1", object())

    assert "extract_text" not in fakes.names()
    assert "set_document_content" not in fakes.names()

    chunk_call = next(call for call in fakes.calls if call[0] == "chunk_text")
    assert chunk_call[1] == "already extracted"


@pytest.mark.asyncio
async def test_ingest_file_extract_error_marks_failed(fakes):
    fakes.job["job_type"] = "ingest_file"
    fakes.document["content"] = None
    fakes.document["storage_path"] = "doc-1.pdf"
    fakes.extract_error = RuntimeError("bad pdf")

    await ingest.process_job(object(), "job-1", "doc-1", object())

    assert fakes.statuses() == ["PROCESSING", "FAILED"]
    assert "set_document_content" not in fakes.names()
    assert "chunk_text" not in fakes.names()
    assert "embed" not in fakes.names()


@pytest.mark.asyncio
async def test_ingest_file_without_storage_path_marks_failed(fakes):
    fakes.job["job_type"] = "ingest_file"
    fakes.document["content"] = None
    fakes.document["storage_path"] = None

    await ingest.process_job(object(), "job-1", "doc-1", object())

    assert fakes.statuses() == ["PROCESSING", "FAILED"]
    assert "extract_text" not in fakes.names()


@pytest.mark.asyncio
async def test_unknown_job_type_marks_failed(fakes):
    fakes.job["job_type"] = "unknown"

    await ingest.process_job(object(), "job-1", "doc-1", object())

    assert fakes.statuses() == ["PROCESSING", "FAILED"]
    assert "chunk_text" not in fakes.names()


@pytest.mark.asyncio
async def test_missing_job_is_skipped(fakes):
    fakes.job = None

    await ingest.process_job(object(), "job-1", "doc-1", object())

    assert fakes.names() == ["fetch_job"]


@pytest.mark.asyncio
async def test_succeeded_job_is_skipped(fakes):
    fakes.job["status"] = "SUCCEEDED"

    await ingest.process_job(object(), "job-1", "doc-1", object())

    assert fakes.names() == ["fetch_job"]


@pytest.mark.asyncio
async def test_job_document_mismatch_is_skipped(fakes):
    fakes.job["document_id"] = "another-doc"

    await ingest.process_job(object(), "job-1", "doc-1", object())

    assert fakes.names() == ["fetch_job"]


@pytest.mark.asyncio
async def test_unclaimable_job_is_skipped(fakes):
    fakes.claim_result = False

    await ingest.process_job(object(), "job-1", "doc-1", object())

    assert fakes.names() == ["fetch_job", "claim_job"]


@pytest.mark.asyncio
async def test_missing_document_marks_failed(fakes):
    fakes.document = None

    await ingest.process_job(object(), "job-1", "doc-1", object())

    assert fakes.statuses() == ["PROCESSING", "FAILED"]
    assert fakes.failed_err is not None
    assert "embed" not in fakes.names()


@pytest.mark.parametrize("content", [None, "", "   \n\t "])
@pytest.mark.asyncio
async def test_empty_content_marks_failed(fakes, content):
    fakes.document["content"] = content

    await ingest.process_job(object(), "job-1", "doc-1", object())

    assert fakes.statuses() == ["PROCESSING", "FAILED"]
    assert "embed" not in fakes.names()
    assert "replace_chunks" not in fakes.names()


@pytest.mark.asyncio
async def test_no_chunks_marks_failed(fakes):
    fakes.chunks = []

    await ingest.process_job(object(), "job-1", "doc-1", object())

    assert fakes.statuses() == ["PROCESSING", "FAILED"]
    assert "embed" not in fakes.names()


@pytest.mark.asyncio
async def test_embedding_failure_keeps_old_chunks(fakes):
    fakes.embed_error = RuntimeError("ollama is down")

    await ingest.process_job(object(), "job-1", "doc-1", object())

    assert fakes.statuses() == ["PROCESSING", "FAILED"]
    assert "replace_chunks" not in fakes.names()
    assert "set_job_done" not in fakes.names()


@pytest.mark.asyncio
async def test_embedding_count_mismatch_marks_failed(fakes):
    fakes.vectors = []

    await ingest.process_job(object(), "job-1", "doc-1", object())

    assert fakes.statuses() == ["PROCESSING", "FAILED"]
    assert "replace_chunks" not in fakes.names()


@pytest.mark.asyncio
async def test_replace_chunks_failure_marks_failed(fakes):
    fakes.replace_error = RuntimeError("db is down")

    await ingest.process_job(object(), "job-1", "doc-1", object())

    assert fakes.statuses() == ["PROCESSING", "FAILED"]
    assert "set_job_done" not in fakes.names()


@pytest.mark.asyncio
async def test_failed_status_update_raises_for_queue_recovery(fakes, monkeypatch):
    async def broken_set_job_failed(pool, job_id, err):
        raise RuntimeError("cannot update job")

    monkeypatch.setattr(ingest, "set_job_failed", broken_set_job_failed)
    fakes.document = None

    with pytest.raises(RuntimeError, match="could not persist FAILED"):
        await ingest.process_job(object(), "job-1", "doc-1", object())

    assert fakes.statuses() == ["PROCESSING", "FAILED"]


@pytest.mark.asyncio
async def test_retriable_error_schedules_delayed_retry(fakes):
    fakes.embed_error = httpx.ConnectError("ollama is down")

    await ingest.process_job(object(), "job-1", "doc-1", object())

    retry = fakes.call("schedule_retry")
    assert retry[1:4] == ("job-1", "doc-1", 5)
    assert "ollama is down" in retry[4]

    delayed = fakes.call("schedule_delayed")
    assert delayed[1] == {"jobId": "job-1", "documentId": "doc-1"}
    assert delayed[2] == 5

    assert "set_job_failed" not in fakes.names()
    assert fakes.statuses() == ["PROCESSING"]


@pytest.mark.asyncio
async def test_delayed_queue_failure_leaves_retry_for_recovery(fakes):
    fakes.embed_error = httpx.ConnectError("ollama is down")
    fakes.delayed_error = RuntimeError("redis is down")

    await ingest.process_job(object(), "job-1", "doc-1", object())

    assert "schedule_retry" in fakes.names()
    assert "schedule_delayed" in fakes.names()
    assert "set_job_failed" not in fakes.names()
    assert fakes.statuses() == ["PROCESSING"]


@pytest.mark.asyncio
async def test_retriable_error_after_max_attempts_marks_failed(fakes):
    fakes.job["attempts"] = 2
    fakes.embed_error = httpx.ConnectError("ollama is down")

    await ingest.process_job(object(), "job-1", "doc-1", object())

    assert "schedule_retry" not in fakes.names()
    assert "schedule_delayed" not in fakes.names()
    assert fakes.statuses() == ["PROCESSING", "FAILED"]
    assert fakes.failed_err is not None


@pytest.mark.asyncio
async def test_fatal_error_marks_failed_without_retry(fakes):
    fakes.embed_error = ValueError("bad input")

    await ingest.process_job(object(), "job-1", "doc-1", object())

    assert "schedule_retry" not in fakes.names()
    assert "schedule_delayed" not in fakes.names()
    assert fakes.statuses() == ["PROCESSING", "FAILED"]


@pytest.mark.parametrize(
    "status_code,expected",
    [
        (429, True),
        (500, True),
        (503, True),
        (400, False),
        (404, False),
    ],
)
def test_http_status_error_retry_classification(status_code, expected):
    request = httpx.Request("POST", "http://ollama/api/embed")
    response = httpx.Response(status_code, request=request)
    err = httpx.HTTPStatusError(
        "ollama error",
        request=request,
        response=response,
    )

    assert ingest.is_retriable_error(err) is expected


def test_network_and_timeout_errors_are_retriable():
    assert ingest.is_retriable_error(httpx.ConnectError("no route"))
    assert ingest.is_retriable_error(httpx.ReadTimeout("slow"))
    assert ingest.is_retriable_error(TimeoutError())
