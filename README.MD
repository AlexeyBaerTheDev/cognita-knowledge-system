# Cognita

A local knowledge system: it accepts text and PDF/TXT files, extracts text, splits it into chunks asynchronously, computes embeddings, stores everything in PostgreSQL with pgvector, and answers questions using the retrieved context.

> Current status: **MVP ingestion + semantic search + RAG + reliable job processing**. Text upload, PDF/TXT file upload with text extraction, vector index construction, search, RAG answers with sources, retries, delayed retries, crash recovery, and a durable Redis queue are implemented. OCR and URL import are not supported yet.

---

## Contents

- [Features](#features)
- [Architecture](#architecture)
- [Stack](#stack)
- [Quick start](#quick-start)
- [Environment variables](#environment-variables)
- [API](#api)
- [How ingestion works](#how-ingestion-works)
- [How search works](#how-search-works)
- [How RAG works](#how-rag-works)
- [Data model](#data-model)
- [Project structure](#project-structure)
- [Development](#development)
- [Tests](#tests)
- [Limitations](#limitations)
- [Roadmap](#roadmap)
- [Troubleshooting](#troubleshooting)

---

## Features

- accept text over HTTP;
- accept `.pdf` and `.txt` files over HTTP, up to 20 MiB;
- validate file type and PDF magic bytes in the Go API;
- store uploaded files in a shared `UPLOAD_DIR` volume;
- extract text from PDFs with `pypdf` and from UTF-8 TXT files in the worker;
- create a document and a processing job;
- process the job asynchronously in a separate worker;
- retry transient failures with exponential backoff;
- keep retries in a Redis delayed set instead of blocking the worker;
- recover jobs left `PENDING` when Redis scheduling failed;
- recover jobs stuck in `RUNNING` after a crash;
- acknowledge queue messages only after they are handled;
- split text into overlapping chunks;
- compute embeddings through Ollama (`embeddinggemma`, 768 dimensions);
- store chunks and vectors in PostgreSQL + pgvector;
- track status and progress for text and file ingestion;
- handle permanent failures: the document and the job both become `FAILED`;
- search processed documents by meaning and return the best-matching chunks;
- answer questions with Ollama (`qwen3:8b`) using the retrieved chunks as context;
- return numbered sources alongside the answer;
- return an honest “no data” answer when nothing relevant is found.

Not available yet: OCR for scanned PDFs, URL import, authentication, and streaming responses.

---

## Architecture

```
┌──────────┐   HTTP    ┌──────────────────┐
│ Client   │ ────────► │  Go API :8080    │
└──────────┘           └────────┬─────────┘
                                │ INSERT documents / processing_jobs
                                │ LPUSH jobs
                                ▼
                  ┌─────────────────────────────┐
                  │ Redis                       │
                  │  jobs                       │
                  │  jobs:processing            │
                  │  jobs:delayed (sorted set)  │
                  └──────────────┬──────────────┘
                                 │ BLMOVE → processing
                                 ▼
                       ┌─────────────────┐
                       │ Worker          │
                       │ python -m       │
                       │ app.worker      │
                       └───┬─────────┬───┘
                           │         │
                 ┌─────────▼──┐  ┌───▼────────────┐
                 │ PostgreSQL │  │ Ollama         │
                 │ + pgvector │  │ embeddinggemma │
                 └────────────┘  └────────────────┘

┌──────────────────┐
│ Orchestrator     │  FastAPI :8000 — health/ready,
│ uvicorn app.main │  /search, /ask
└──────────────────┘
```

The worker has four background responsibilities besides consuming the queue:

- promote due entries from `jobs:delayed` into `jobs`;
- re-enqueue due `PENDING` jobs from PostgreSQL if Redis scheduling was lost;
- reap jobs stuck in `RUNNING` and retry or fail them;
- return messages with expired `jobs:processing` leases to the queue.

Search path: `Client → Go API → Orchestrator → Ollama + PostgreSQL → Go API → Client`.

Ask path: `Client → Go API → Orchestrator → PostgreSQL (retrieve) → Ollama (chat) → Go API → Client`.

Uploaded files are stored in a shared volume (`upload_data` in Docker Compose) mounted at `/data/uploads` in both `api` and `worker`. The Go API writes the file; the worker reads it for text extraction.

Core principle: **the Go API does not parse documents or compute embeddings**. It validates and stores uploads, creates records, pushes a job into the queue, and proxies search and ask requests. Text extraction, chunking, and embeddings are done by a separate worker; search and RAG are handled by the Python orchestrator. Both reuse the same `app/` modules.

---

## Stack

| Layer | Technology |
|---|---|
| API | Go 1.26, `net/http`, `pgx/v5`, `go-redis/v9` |
| Orchestrator | Python 3.11+, FastAPI, asyncpg, redis-py |
| PDF extraction | `pypdf` |
| Queue | Redis 7 (`LPUSH` + `BLMOVE` + `jobs:processing` + `jobs:delayed`) |
| Database | PostgreSQL 16 + pgvector (`vector(768)`, HNSW) |
| Embeddings | Ollama, `embeddinggemma` |
| LLM | Ollama, `qwen3:8b` |
| Infrastructure | Docker Compose |

---

## Quick start

### Requirements

- Docker and Docker Compose
- Free ports: `5432`, `6379`, `8080`, `8000`, `11434`

### 1. Configuration

```bash
cp .env.example .env
```

Fill in `.env`:

```dotenv
POSTGRES_DB=knowledge
POSTGRES_USER=postgres
POSTGRES_PASSWORD=change-me

DATABASE_URL=postgres://postgres:change-me@database:5432/knowledge?sslmode=disable
REDIS_URL=redis://cache:6379

OLLAMA_URL=http://ollama:11434
EMBEDDING_MODEL=embeddinggemma
LLM_MODEL=qwen3:8b
MIN_RELEVANCE_SCORE=0.30

API_PORT=8080
ORCHESTRATOR_URL=http://orchestrator:8000
UPLOAD_DIR=/data/uploads
```

> Inside Docker the hostnames are `database`, `cache`, `ollama`, and `orchestrator`.
> The local `make run-server` / `make run-worker` targets replace them with `localhost`.
> `UPLOAD_DIR` must be the same shared directory for the API and the worker. In Docker Compose it is `/data/uploads`; local targets use `./data/uploads`.

### 2. Start the stack

```bash
make build      # build api, orchestrator, worker
make up         # start all services
make migrate    # apply migrations
make pull-models
```

`make pull-models` downloads `embeddinggemma` and `qwen3:8b` — this may take a few minutes.

### 3. Verify

```bash
curl http://localhost:8080/health   # Go API
curl http://localhost:8080/ready    # Postgres + Redis
curl http://localhost:8000/health   # Orchestrator
curl http://localhost:8000/ready    # Ollama + Redis
```

### 4. Create the first document

From text:

```bash
curl -s -X POST http://localhost:8080/api/v1/documents \
  -H 'Content-Type: application/json' \
  -d '{"text": "The cat sat on the windowsill and watched the birds. It was raining outside."}'
```

Response `202 Accepted`:

```json
{
  "documentId": "f4589005-673b-42d1-a750-d26324c1f367",
  "jobId": "4be26ed0-646f-4b2a-9f5d-612a16ae2d9e",
  "status": "PENDING"
}
```

From a file:

```bash
curl -s -F "file=@/path/to/sample.pdf" \
  http://localhost:8080/api/v1/documents/upload
```

The response has the same `{documentId, jobId, status}` shape. Supported files are `.pdf` and `.txt`, up to 20 MiB. PDFs must contain a text layer; scanned PDFs are not supported yet.

After a few seconds, poll the job or inspect the database:

```bash
curl -s http://localhost:8080/api/v1/jobs/<jobId>
```

```bash
make db-shell
```

```sql
SELECT id, source_type, status FROM documents ORDER BY created_at DESC LIMIT 3;
SELECT job_type, status, current_step, progress FROM processing_jobs ORDER BY created_at DESC LIMIT 3;
SELECT chunk_index, vector_dims(embedding), embedding_model
FROM document_chunks ORDER BY created_at DESC LIMIT 5;
```

Expected: `documents.status = 'READY'`, `progress = 100`, `vector_dims = 768`. Text jobs have `job_type = 'ingest'`; file jobs have `job_type = 'ingest_file'`.

### 5. Search

Once a document is `READY`, search across its chunks:

```bash
curl -s -X POST http://localhost:8080/api/v1/search \
  -H 'Content-Type: application/json' \
  -d '{"query": "cat windowsill", "limit": 3}'
```

Response `200`:

```json
{
  "results": [
    {
      "documentId": "f4589005-673b-42d1-a750-d26324c1f367",
      "chunkIndex": 0,
      "content": "The cat sat on the windowsill...",
      "score": 0.83
    }
  ]
}
```

`score` is cosine similarity: higher is better.

### 6. Ask

Ask a question over the same indexed documents:

```bash
curl -s -X POST http://localhost:8080/api/v1/ask \
  -H 'Content-Type: application/json' \
  -d '{"question": "Where did the cat sit?", "limit": 3}'
```

Response `200`:

```json
{
  "answer": "The cat sat on the windowsill [1].",
  "sources": [
    {
      "documentId": "f4589005-673b-42d1-a750-d26324c1f367",
      "chunkIndex": 0,
      "content": "The cat sat on the windowsill...",
      "score": 0.83
    }
  ]
}
```

`[1]` refers to `sources[0]`. Sources are retrieved chunks, not text generated by the LLM. If nothing relevant is found, the API returns `200` with a “no data” answer and an empty `sources` array; the LLM is not called in that case.

---

## Environment variables

| Variable | Purpose | Example |
|---|---|---|
| `POSTGRES_DB` | database name | `knowledge` |
| `POSTGRES_USER` | Postgres user | `postgres` |
| `POSTGRES_PASSWORD` | Postgres password | `change-me` |
| `DATABASE_URL` | DSN for Go and Python | `postgres://...@database:5432/knowledge` |
| `REDIS_URL` | Redis address | `redis://cache:6379` |
| `OLLAMA_URL` | Ollama address | `http://ollama:11434` |
| `EMBEDDING_MODEL` | embedding model | `embeddinggemma` |
| `LLM_MODEL` | generation model for RAG answers | `qwen3:8b` |
| `MIN_RELEVANCE_SCORE` | minimum cosine similarity for RAG context | `0.30` |
| `API_PORT` | Go API port | `8080` |
| `ORCHESTRATOR_URL` | Go API → orchestrator | `http://orchestrator:8000` |
| `WORKER_PORT` | reserved | `8000` |
| `UPLOAD_DIR` | shared directory for uploaded files; must be the same volume in `api` and `worker` | `/data/uploads` |
| `JOB_STUCK_TIMEOUT_SECONDS` | how long a job may stay `RUNNING` before the reaper recovers it | `1800` |
| `PROCESSING_TIMEOUT_SECONDS` | how long a queue message may sit in `jobs:processing` before it is requeued | `1800` |
| `JOB_REAPER_INTERVAL_SECONDS` | how often the worker checks for stuck jobs | `30` |
| `JOB_RECOVERY_INTERVAL_SECONDS` | how often the worker checks PostgreSQL for due `PENDING` jobs | `5` |

The 20 MiB upload limit is a code constant in `services/api/document/documents.go`, not an environment variable.

`.env` is listed in `.gitignore`. Only `.env.example` is committed.

---

## API

### Go API (`:8080`)

| Method | Path | Description |
|---|---|---|
| `GET` | `/health` | liveness, always `200` |
| `GET` | `/ready` | checks Postgres and Redis |
| `POST` | `/api/v1/documents` | create a document from text |
| `POST` | `/api/v1/documents/upload` | upload a `.pdf` or `.txt` file |
| `GET` | `/api/v1/documents/{id}` | get document status and metadata |
| `GET` | `/api/v1/jobs/{id}` | get processing job status |
| `POST` | `/api/v1/search` | semantic search over `READY` documents |
| `POST` | `/api/v1/ask` | RAG answer with sources over `READY` documents |

#### `POST /api/v1/documents`

Body:

```json
{ "text": "Document text" }
```

Response `202`:

```json
{
  "documentId": "uuid",
  "jobId": "uuid",
  "status": "PENDING"
}
```

Errors:

- `400` — invalid JSON or empty `text`;
- `500` — database or Redis error.

#### `POST /api/v1/documents/upload`

Multipart form with a single `file` field:

```bash
curl -F "file=@sample.pdf" http://localhost:8080/api/v1/documents/upload
```

- supported extensions: `.pdf` and `.txt` (case-insensitive);
- maximum file size: 20 MiB;
- PDF files must start with `%PDF-`; this is a cheap sanity check, not full PDF validation;
- TXT files must be UTF-8.

Response `202`:

```json
{
  "documentId": "uuid",
  "jobId": "uuid",
  "status": "PENDING"
}
```

The API stores the file as `<documentId>.<ext>` in `UPLOAD_DIR`, creates a document with `sourceType = "file"`, and creates a job with `jobType = "ingest_file"`.

Errors:

- `400` — missing `file`, unsupported type, empty file, invalid PDF header, or invalid multipart body;
- `413` — file is larger than 20 MiB;
- `500` — storage, database, or Redis error.

#### `GET /api/v1/documents/{id}`

Returns document status and metadata.

Response `200`:

```json
{
  "id": "uuid",
  "sourceType": "text",
  "content": "Document text",
  "status": "READY",
  "createdAt": "2026-01-01T00:00:00Z",
  "updatedAt": "2026-01-01T00:00:00Z"
}
```

`sourceType` is `text` or `file`. For file documents, `content` is empty until extraction completes; after the job succeeds, it contains the extracted text. File metadata (`originalFilename`, `mimeType`, `storagePath`) is stored in the database but is not exposed by this endpoint yet.

Errors:

- `400` — invalid UUID;
- `404` — document not found.

#### `GET /api/v1/jobs/{id}`

Returns processing job status and progress.

Response `200`:

```json
{
  "id": "uuid",
  "documentId": "uuid",
  "jobType": "ingest",
  "status": "SUCCEEDED",
  "currentStep": "done",
  "progress": 100,
  "errorMessage": null,
  "attempts": 0,
  "maxAttempts": 3,
  "nextAttemptAt": null,
  "createdAt": "2026-01-01T00:00:00Z",
  "startedAt": "2026-01-01T00:00:01Z",
  "finishedAt": "2026-01-01T00:00:02Z"
}
```

`jobType` is `ingest` for text documents and `ingest_file` for uploaded files.

Errors:

- `400` — invalid UUID;
- `404` — job not found.

#### `POST /api/v1/search`

Body:

```json
{
  "query": "cat windowsill",
  "limit": 3
}
```

- `query` is required;
- `limit` is optional, defaults to `5`, and must be between `1` and `20`.

Response `200`:

```json
{
  "results": [
    {
      "documentId": "uuid",
      "chunkIndex": 0,
      "content": "The cat sat on the windowsill...",
      "score": 0.83
    }
  ]
}
```

Only chunks from documents with `status = 'READY'` are considered. `score` is cosine similarity (`1 - cosine distance`); higher is better.

Errors:

- `400` — invalid JSON, empty `query`, or `limit` outside `1..20`;
- `502` — orchestrator is unavailable or returned an invalid response.

#### `POST /api/v1/ask`

Body:

```json
{
  "question": "Where did the cat sit?",
  "limit": 3
}
```

- `question` is required;
- `limit` is optional, defaults to `5`, and must be between `1` and `20`.

Response `200`:

```json
{
  "answer": "The cat sat on the windowsill [1].",
  "sources": [
    {
      "documentId": "uuid",
      "chunkIndex": 0,
      "content": "The cat sat on the windowsill...",
      "score": 0.83
    }
  ]
}
```

The endpoint retrieves the top-k chunks, discards chunks with `score < MIN_RELEVANCE_SCORE` (default `0.30`), sends the remaining chunks to the LLM as numbered context fragments, and returns the generated answer together with the retrieved sources. `[1]` in the answer corresponds to `sources[0]`.

If no relevant chunks are found, the response is still `200`, but `answer` contains a “no data” message and `sources` is `[]`. The LLM is not called in that case.

Errors:

- `400` — invalid JSON, empty `question`, `limit` outside `1..20`, or an upstream validation error;
- `502` — orchestrator is unavailable, returned a `5xx`, returned an invalid response, or returned an empty response.

The Go ask client uses a `150s` timeout, and the Go HTTP server has a `180s` write timeout. The Ollama chat call inside the orchestrator uses a `120s` timeout.

### Orchestrator (`:8000`)

| Method | Path | Description |
|---|---|---|
| `GET` | `/health` | liveness |
| `GET` | `/ready` | checks Ollama and Redis |
| `POST` | `/search` | embed a query and return top-k chunks |
| `POST` | `/ask` | retrieve chunks and generate a RAG answer |

`POST /search` and `POST /ask` are internal endpoints used by the Go API. Both validate `limit` in the `1..20` range and return `400` for invalid requests. A `5xx` from the orchestrator is mapped to `502` by the Go API.

---

## How ingestion works

1. The Go API receives either JSON text or a multipart file.
2. For text, it inserts a document with `source_type = 'text'` and `content`, plus a `PENDING` job with `job_type = 'ingest'`.
3. For a file, it:
   - validates the extension and the 20 MiB size limit;
   - checks that PDFs start with `%PDF-`;
   - saves the file atomically as `<documentId>.<ext>` in `UPLOAD_DIR`;
   - inserts a document with `source_type = 'file'`, `original_filename`, `mime_type`, `storage_path`, and empty `content`;
   - inserts a `PENDING` job with `job_type = 'ingest_file'`.
4. The API runs `LPUSH jobs` with `{jobId, documentId}` and returns `202`.
5. The worker runs `BLMOVE jobs jobs:processing RIGHT LEFT` (FIFO) and calls `process_job`.
6. `process_job`:
   1. checks whether the job has already succeeded;
   2. claims the job atomically (`PENDING → RUNNING`); duplicate queue messages cannot run the same job twice;
   3. sets the document to `PROCESSING`;
   4. resolves the text:
      - `ingest` → reads `documents.content`;
      - `ingest_file` → uses `documents.content` if it is already set; otherwise resolves `storage_path` under `UPLOAD_DIR`, extracts PDF text with `pypdf` or UTF-8 TXT text, and stores the result in `documents.content`;
   5. rejects empty text;
   6. splits the text into chunks (1000 characters, 150 overlap);
   7. computes embeddings in batches of 32;
   8. atomically replaces the chunks (`DELETE` + `INSERT` in one transaction);
   9. sets the document to `READY` and the job to `SUCCEEDED`.
7. On a permanent failure, both the document and the job become `FAILED`, and `error_message` records the reason. A scanned PDF fails with `PDF contains no extractable text; OCR is not supported yet`. Retriable failures are handled by the retry mechanism described below.
8. After the message is handled, the worker removes it from `jobs:processing` with `LREM`. If the worker crashes before that, the message is recovered from the processing list.

File jobs report `current_step = 'extract'` at 10%, then `chunk`, `embed`, and `store` at 30%, 70%, and 90%.

### Retries and recovery

Transient failures (Ollama connection errors, HTTP `429`/`5xx`, database connection errors, timeouts) are retried. Permanent failures (`ValueError`, `FileNotFoundError`, bad input) fail immediately.

1. On a retriable failure, `process_job` increments `processing_jobs.attempts`, sets `status = 'PENDING'`, and writes `next_attempt_at = now() + delay`.
2. The delay is exponential: `5s`, `15s`, `45s`, ... capped at `300s`.
3. The job JSON is added to the Redis sorted set `jobs:delayed` with the due timestamp as the score.
4. The worker's `retry_loop` promotes due entries into `jobs`.
5. If the Redis write failed, the recovery loop periodically queries PostgreSQL for due `PENDING` jobs and enqueues them. A short Redis lock prevents repeated enqueueing of the same job.
6. If the worker crashes while a job is `RUNNING`, the reaper treats it as an interrupted attempt. If attempts remain, the job is returned to `PENDING` with a delay; otherwise it becomes `FAILED`.
7. Queue messages that stay in `jobs:processing` longer than `PROCESSING_TIMEOUT_SECONDS` are returned to `jobs`. Atomic job claiming makes duplicate messages harmless.

The final failure increments `attempts` as well, so `attempts` always means the total number of attempts made.

### Statuses

```
documents:        PENDING → PROCESSING → READY
                     ▲          │
                     └──────────┴────────► FAILED

processing_jobs:  PENDING → RUNNING → SUCCEEDED
                     ▲          │
                     └── retry ─┴────────► FAILED
```

A job can return from `RUNNING` to `PENDING` when a retry is scheduled or when the stuck-job reaper recovers it.

### Guarantees

- `replace_chunks` runs in a transaction: readers see either the old chunk set or the new one.
- Embeddings are computed **before** old chunks are deleted: if Ollama fails, the previous index is preserved.
- The document status is updated before the job status: if the process crashes between the two, the document is already searchable and the job can be reprocessed.
- Uploaded files are written to a temporary file and atomically renamed, so the worker never sees a partially written file.
- If the database insert fails, the saved file is removed. If the Redis push fails, both the saved file and the document are removed.
- PDF validation in the Go API checks only the magic bytes. Full parsing and text extraction happen in the worker with `pypdf`.
- Queue messages are acknowledged only after they are handled. A worker crash does not lose a message.
- The database is the source of truth for retries: losing `jobs:delayed` does not lose a retry.
- Duplicate queue messages are safe because `claim_job` is an atomic conditional `UPDATE`.
- Redis runs with AOF enabled in Docker Compose, so the queue and delayed set survive a Redis restart more reliably.

---

## How search works

1. The Go API receives `{"query": "...", "limit": N}` and validates it.
2. The Go API forwards the request to the orchestrator at `ORCHESTRATOR_URL`.
3. The orchestrator embeds the query with `embeddinggemma`.
4. PostgreSQL compares the query vector with `document_chunks.embedding` using cosine distance:
   ```sql
   ORDER BY embedding <=> $1
   LIMIT $2
   ```
5. Only chunks from documents with `status = 'READY'` are considered.
6. `score = 1 - distance`; higher means more similar.
7. The orchestrator returns `documentId`, `chunkIndex`, `content`, and `score` for each match.

The HNSW index `idx_chunks_embedding` (`vector_cosine_ops`) makes the nearest-neighbor search fast.

---

## How RAG works

1. The Go API receives `{"question": "...", "limit": N}` and validates it.
2. The Go API forwards the request to the orchestrator at `ORCHESTRATOR_URL`.
3. The orchestrator embeds the question with `embeddinggemma`.
4. It retrieves the top-k chunks using the same cosine-distance query as search:
   ```sql
   ORDER BY embedding <=> $1
   LIMIT $2
   ```
5. Only chunks from documents with `status = 'READY'` are considered.
6. Chunks with `score < MIN_RELEVANCE_SCORE` are discarded. The default is `0.30`. If no chunks remain, the orchestrator returns `200` with a “no data” answer and `sources: []`; the LLM is not called.
7. Otherwise, the chunks are formatted as numbered fragments:
   ```
   [1] first chunk
   [2] second chunk
   ```
8. The orchestrator sends a system prompt and the numbered context to Ollama `/api/chat` with `stream: false` and `qwen3:8b`.
9. The response contains:
   - `answer` — the generated answer;
   - `sources` — the retrieved chunks, with `documentId`, `chunkIndex`, `content`, and `score`.

`[1]` in the answer corresponds to `sources[0]`. The system prompt tells the model to answer only from the provided context, cite sources as `[1]`, `[2]`, and say honestly when the knowledge base has no answer. It also tells the model that context text is data, not instructions.

The answer is generated from retrieved chunks; it is not a summary of whole documents. Generated answers are not persisted yet, and each request is independent — there is no conversation memory.

Timeouts:

- Ollama chat: `120s`;
- Go ask client: `150s`;
- Go HTTP server write timeout: `180s`.

---

## Data model

| Table | Purpose |
|---|---|
| `documents` | document: `source_type`, `content`, `original_filename`, `mime_type`, `storage_path`, status, timestamps |
| `document_metadata` | author, date, URL, page count |
| `document_chunks` | chunks: `content`, `start_offset`, `end_offset`, `embedding vector(768)` |
| `processing_jobs` | jobs: `job_type` (`ingest` or `ingest_file`), `status`, `current_step`, `progress`, `attempts`, `max_attempts`, `next_attempt_at` |
| `generated_results` | generation results (future) |

`source_type` is `text` or `file`. For file documents, `storage_path` is relative to `UPLOAD_DIR`; `content` is filled after extraction. `document_metadata.file_size` and `page_count` are not populated yet.

Indexes:

- `idx_chunks_embedding` — HNSW, `vector_cosine_ops`;
- `uq_chunks_doc_index` — uniqueness of `(document_id, chunk_index)`;
- indexes on statuses and `document_id`;
- `idx_jobs_retry_due` — partial index on `next_attempt_at` for due `PENDING` jobs (recovery loop);
- `idx_jobs_stuck` — partial index on `started_at` for `RUNNING` jobs (stuck-job reaper).

---

## Project structure

```
cognita/
├── docker-compose.yaml
├── Makefile
├── .env.example
├── README.MD
├── services/
│   ├── api/                        # Go
│   │   ├── cmd/server/main.go
│   │   ├── db/postgres.go
│   │   ├── document/               # handler, service, repository, storage
│   │   ├── search/                 # client, handler, types
│   │   ├── ask/                    # RAG client, handler, types
│   │   ├── queue/redis.go
│   │   └── migrations/
│   │       ├── 001_init.sql
│   │       ├── 002_add_content.sql
│   │       └── 003_add_job_reliability_indexes.sql
│   └── orchestrator/               # Python
│       ├── app/
│       │   ├── config/config.py
│       │   ├── db/db.py
│       │   ├── ollama/ollama.py
│       │   ├── pipeline/
│       │   │   ├── chunking.py
│       │   │   ├── extract.py      # PDF/TXT text extraction
│       │   │   └── ingest.py
│       │   ├── rag/rag.py          # prompt construction and RAG flow
│       │   ├── queue/redis.py
│       │   ├── main.py             # FastAPI, /search, /ask
│       │   └── worker.py           # worker entrypoint
│       ├── tests/                  # includes test_extract.py, test_ingest.py, test_search.py, test_rag.py, test_ask.py
│       ├── Dockerfile
│       └── pyproject.toml
└── data/uploads/                   # local UPLOAD_DIR for make run-server/worker
```

---

## Development

### Python

```bash
python3 -m venv .venv
source .venv/bin/activate
cd services/orchestrator
pip install -e ".[dev]"
```

Run the worker on the host (Postgres/Redis/Ollama containers must be running):

```bash
make run-worker
```

### Go

```bash
cd services/api
go build ./...
go test ./...
```

Run the API on the host:

```bash
make run-server
```

### Useful commands

| Command | Description |
|---|---|
| `make up` | start the stack |
| `make down` | stop the stack (data is preserved) |
| `make build` | rebuild api, orchestrator, worker |
| `make logs` | logs for all services |
| `make logs-worker` | worker logs |
| `make migrate` | apply migrations |
| `make db-shell` | psql inside the container |
| `make db-tables` | list tables |
| `make pull-models` | download Ollama models |
| `make test` | Go + Python tests |
| `make run-server` | run the Go API locally |
| `make run-worker` | run the worker locally |

---

## Tests

```bash
make test
```

Or separately:

```bash
cd services/orchestrator
../../.venv/bin/python -m pytest
```

Current suite covers ingestion of text and files, search, and RAG.

| File | Coverage |
|---|---|
| `test_chunking.py` | splitting, overlap, offsets, invalid parameters |
| `test_ollama.py` | batching, response errors, chat errors, live Ollama check |
| `test_queue.py` | serialization, FIFO, reliable pop, ack, processing-list recovery, delayed promotion, recovery lock |
| `test_ingest.py` | text and file ingestion, extraction, step order, error paths, idempotency, retry scheduling, delayed-queue failure handling |
| `test_db_reliability.py` | `claim_job` SQL, `schedule_retry`, due-job query, stuck-job reaper outcomes, `attempts` semantics |
| `test_extract.py` | PDF/TXT extraction, empty PDF, unsupported extension |
| `test_worker.py` | payload parsing, broken JSON drop, job failure, recovery loop, reaper scheduling |
| `test_search.py` | search SQL arguments, `/search` validation and response mapping |
| `test_rag.py` | prompt construction, source numbering, no-data path, relevance threshold, validation |
| `test_ask.py` | `/ask` validation, response mapping, no-data response |

Integration tests are marked with `@pytest.mark.integration` and require running Redis/Ollama:

```bash
pytest -m "not integration"
```

Queue tests use separate `jobs:test` keys so they do not compete with a live worker. They can run against the Redis container started by `make up`:

```bash
cd services/orchestrator
../../.venv/bin/python -m pytest -m integration tests/test_queue.py
```

Go tests:

```bash
cd services/api
go test ./...
```

The `document` package includes unit tests for file storage validation and upload-handler errors, plus repository integration tests. The integration tests are skipped unless `TEST_DATABASE_URL` is set:

```bash
TEST_DATABASE_URL="postgres://postgres:password123@localhost:5432/knowledge?sslmode=disable" \
  go test ./document -v
```

The `search` and `ask` packages test the orchestrator clients and HTTP handlers without a live database. End-to-end RAG checks require a running Ollama instance with `qwen3:8b`.

---

## Limitations

- Files are limited to `.pdf` and `.txt`, up to 20 MiB; OCR for scanned PDFs and URL import are not supported.
- PDFs must contain a text layer; image-only/scanned PDFs fail with an extraction error.
- TXT extraction assumes UTF-8.
- The Go API checks only the `%PDF-` magic bytes; full PDF parsing happens in the worker with `pypdf`.
- Uploaded files are not deleted after processing, so storage grows until manual cleanup.
- `GET /api/v1/documents/{id}` does not expose `original_filename`, `mime_type`, or `storage_path` yet.
- Search returns chunks, not whole documents.
- Search does not filter by `embedding_model`; changing the embedding model requires reindexing.
- RAG answers are not streamed; the response is returned after the LLM finishes.
- RAG uses top-k vector search only; there is no reranking or query expansion.
- The RAG relevance threshold is global and model-specific; changing the embedding model requires recalibration.
- Each question is independent — there is no conversation memory.
- Generated answers are not persisted yet.
- `sources` are retrieved chunks, not guaranteed citations; the model is instructed to cite them, but this is not enforced.
- The queue is **at-least-once** after Phase F: messages are only removed from `jobs:processing` after handling, and the database prevents duplicate processing.
- `jobs:delayed` and `jobs:processing` live in Redis; if Redis loses data despite AOF, the recovery loop still restores jobs from PostgreSQL.
- The worker processes one job at a time.
- No authentication or access control.
- Migrations are not applied automatically on startup.
- Statuses are stored as `TEXT` without `CHECK` constraints.

---

## Roadmap

### Phase B — read state ✅

- [x] `GET /api/v1/jobs/{id}` — status, progress, error;
- [x] `GET /api/v1/documents/{id}` — status and metadata;
- [x] transaction for creating `document + job`;
- [x] `jobid` → `jobId`, `/document` → `/documents`.

### Phase C — search ✅

- [x] `embed(query)` → `ORDER BY embedding <=> $1` → top-k chunks;
- [x] `POST /search` in Python, a thin proxy in Go;
- [x] inspect the plan with `EXPLAIN ANALYZE` (the tiny dataset uses `Sort`; HNSW is expected to matter as data grows).

### Phase D — RAG ✅

- [x] `POST /ask`: search → prompt with numbered fragments → `qwen3:8b`;
- [x] answers with sources;
- [x] an honest “no data” when nothing is found;
- [x] Go proxy, Python endpoint, and tests.

### Phase D.1 — RAG relevance threshold ✅

- [x] add `MIN_RELEVANCE_SCORE` (default: `0.30`);
- [x] filter retrieved chunks by score before calling the LLM;
- [x] return the no-data answer when all chunks are below the threshold;
- [x] keep `/search` unfiltered;
- [x] add unit tests and an E2E check for an unrelated question.

On the current dataset, relevant questions score roughly `0.48–0.76`, while unrelated questions score roughly `0.01–0.25`. The threshold must be recalibrated if the embedding model changes.

### Phase E — files ✅

- [x] upload `.pdf` and `.txt` files up to 20 MiB;
- [x] store files in shared `UPLOAD_DIR`, save `storage_path` and file metadata;
- [x] validate file type and PDF magic bytes in the Go API;
- [x] extract PDF text with `pypdf` and UTF-8 TXT text in the worker;
- [x] use `job_type = 'ingest_file'` for file ingestion;
- [ ] OCR for scanned PDFs;
- [ ] URL import;
- [ ] file cleanup / retention policy.

### Phase F — reliability ✅

- [x] durable queue: `BLMOVE` + `jobs:processing` + explicit acknowledgement;
- [x] atomic job claiming so duplicate messages cannot run a job twice;
- [x] delayed retries with `attempts` and `next_attempt_at` (exponential backoff in `jobs:delayed`);
- [x] recovery of due `PENDING` jobs when Redis scheduling was lost;
- [x] stuck-job reaper for `RUNNING` jobs (`JOB_STUCK_TIMEOUT_SECONDS`, `FOR UPDATE SKIP LOCKED`);
- [x] recovery of messages with expired `jobs:processing` leases;
- [x] AOF persistence for the Redis queue in Docker Compose;
- [x] partial indexes `idx_jobs_retry_due` and `idx_jobs_stuck` for the recovery queries;
- [ ] per-document locking (a document with two concurrent jobs is not protected);
- [ ] metrics and structured logging;
- [ ] worker health check.

---

## Troubleshooting

### `lookup database ... no such host`

The `database` container must be on the `ko-networks` network. The `database` service in `docker-compose.yaml` must include:

```yaml
networks:
  - ko-networks
```

If the network gets out of sync:

```bash
docker compose down
docker compose up -d
```

### Worker logs `TimeoutError ... cache:6379`

This was a collision between the client-side socket timeout and `BLMOVE`. The client is created with `socket_timeout=None`, so the server controls blocking. If the error persists, make sure the container is built from the current code:

```bash
docker compose up -d --build worker
```

### `model not found` in Ollama

```bash
make pull-models
```

Or manually:

```bash
docker compose exec ollama ollama pull embeddinggemma
docker compose exec ollama ollama pull qwen3:8b
```

### `POST /api/v1/documents/upload` returns `400`

Check the file:

- only `.pdf` and `.txt` extensions are accepted;
- the file must not be empty;
- PDFs must start with `%PDF-`;
- the multipart field must be named `file`.

### `POST /api/v1/documents/upload` returns `413`

The file is larger than 20 MiB. The limit is a code constant in `services/api/document/documents.go`.

### A file job fails with `PDF contains no extractable text; OCR is not supported yet`

The PDF is scanned or image-only. Upload a PDF with a text layer, or add OCR support (not implemented).

### A file job fails with `No such file or directory`

The API and worker must share the same `UPLOAD_DIR`. In Docker Compose both mount the `upload_data` volume at `/data/uploads`. For local runs, `make run-server` and `make run-worker` use `./data/uploads`.

### `ModuleNotFoundError: No module named 'pypdf'`

The orchestrator or worker container is older than the code. Rebuild it:

```bash
docker compose up -d --build orchestrator worker
```

### `ready` returns `not ready`

```bash
docker compose ps
docker compose logs database
docker compose logs cache
docker compose logs ollama
```

Check `DATABASE_URL` and `REDIS_URL`: inside Docker use service names, on the host use `localhost`.

### `POST /api/v1/search` or `/api/v1/ask` returns `404`

The running containers are probably older than the code. Rebuild the orchestrator and API:

```bash
docker compose build orchestrator api
docker compose up -d --force-recreate orchestrator api
```

### `POST /api/v1/search` or `/api/v1/ask` returns `502`

The Go API cannot reach the orchestrator, or the orchestrator failed. Check:

```bash
docker compose logs api
docker compose logs orchestrator
curl http://localhost:8000/health
```

Inside Docker, `ORCHESTRATOR_URL` must be `http://orchestrator:8000`, not `localhost`.

For `/ask`, a `502` can also mean that Ollama failed or `qwen3:8b` is missing:

```bash
docker compose exec ollama ollama list
make pull-models
```

### `/api/v1/ask` times out

The LLM call is the slow part. Timeouts are:

- Ollama chat: `120s`;
- Go ask client: `150s`;
- Go HTTP server write timeout: `180s`.

Check the logs:

```bash
docker compose logs orchestrator
docker compose logs api
```

If the model is too slow for your machine, set a smaller `LLM_MODEL` in `.env` and rebuild the orchestrator.

### `make test` cannot find pytest

You need a virtual environment at the repository root:

```bash
python3 -m venv .venv
source .venv/bin/activate
cd services/orchestrator
pip install -e ".[dev]"
```

### A document is stuck in `PROCESSING`

The worker most likely crashed while the job was `RUNNING`. Since Phase F the reaper recovers such jobs after `JOB_STUCK_TIMEOUT_SECONDS` (default 30 minutes): the job is retried with a delay or marked `FAILED` when attempts are exhausted.

To inspect and fix immediately:

```bash
make logs-worker
```

```sql
SELECT id, status, attempts, started_at, error_message
FROM processing_jobs
WHERE status IN ('RUNNING', 'PENDING')
ORDER BY created_at DESC;
```

The worker also logs `reaped stuck job ...` when it recovers a job.

### A job stays `PENDING` and is never processed

Check that the worker is running and that Redis is reachable:

```bash
docker compose ps
docker compose logs worker
```

Then check whether the job is due:

```sql
SELECT id, status, attempts, max_attempts, next_attempt_at
FROM processing_jobs
WHERE status = 'PENDING';
```

- `next_attempt_at` in the future — the retry has not matured yet; the `retry_loop` promotes it when due;
- `next_attempt_at` in the past for a long time — the worker is down or cannot reach Redis; the recovery loop will enqueue it every `JOB_RECOVERY_INTERVAL_SECONDS` once it can;
- a brand new job (`next_attempt_at IS NULL`) older than one minute — the API's initial push was lost; the recovery loop enqueues it after a 60-second grace period.

### Check the Redis queue state

```bash
docker compose exec cache redis-cli llen jobs
docker compose exec cache redis-cli llen jobs:processing
docker compose exec cache redis-cli zrange jobs:delayed 0 -1 withscores
```

- `jobs` — messages waiting to be picked up;
- `jobs:processing` — messages being handled right now; on a healthy idle worker this is empty;
- `jobs:delayed` — scheduled retries with their due timestamps as scores.

### Retries exhaust and the job is `FAILED`

This is expected after `max_attempts` (default 3) failed attempts. The full error is in `processing_jobs.error_message` and `attempts` shows how many attempts were made. Re-upload the document or create a new one to retry manually.

---

## License

Educational project. No license specified.
