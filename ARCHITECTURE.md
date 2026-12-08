 # DevMind Architecture

This document explains how DevMind is structured, why services are split the way they are, and how the system handles failure and scale.

## System overview

```mermaid
flowchart TB
  subgraph client [Client]
    React[React_UI]
  end
  subgraph api [API_Layer]
    Express[Express_api_server]
    FastAPI[FastAPI_ai_backend]
  end
  subgraph data [Data]
    Postgres[(Postgres)]
    Qdrant[(Qdrant)]
    Redis[(Redis_PubSub)]
  end
  subgraph automation [Automation]
    Gateway[Go_webhook_gateway]
    Worker[Python_worker]
    GitHub[GitHub]
  end

  React --> Express
  Express --> FastAPI
  Express --> Postgres
  FastAPI --> Qdrant
  GitHub --> Gateway --> Redis --> Worker
  Worker --> GitHub
  Worker --> FastAPI
  Worker --> Express
```

## Service boundaries

| Service | Language | Responsibility | Why this language |
|---------|----------|----------------|-------------------|
| **Frontend** | React/TS | Chat UI, PR review UI, auth flows | Rich component ecosystem, SSE streaming client |
| **api-server** | Express/TS | OAuth, sessions, billing, chat proxy, conversation CRUD | Shared TypeScript types with frontend; Drizzle ORM for user data |
| **ai-backend** | Python/FastAPI | LLM orchestration, RAG, SSE token streaming | Best SDK support for Anthropic/OpenAI/Gemini/Vertex |
| **gateway** | Go | GitHub webhook ingestion, signature verification, job enqueue | Small static binary, fast cold starts on Cloud Run |
| **worker** | Python | PR diff fetch, LLM review, GitHub comment posting | Reuses ai-backend LLM and prompt modules |

The split follows a simple rule: **user-facing CRUD and auth in TypeScript**, **AI and automation in Python**, **high-throughput webhook ingress in Go**.

## Chat flow

```mermaid
sequenceDiagram
  participant UI as React
  participant API as Express
  participant AI as FastAPI
  participant DB as Postgres
  participant VS as Qdrant

  UI->>API: POST /api/chat (SSE)
  API->>DB: Load conversation history
  API->>AI: POST /chat (message + history)
  AI->>VS: Hybrid RAG search dense+BM25 RRF
  VS-->>AI: Top-k chunks + metadata
  AI-->>API: SSE [SOURCES] + tokens
  API-->>UI: Proxy SSE stream
  API->>DB: Persist assistant message
```

Key details:

1. The Express api-server acts as an **auth and persistence layer** — it checks usage quotas, loads/saves conversation history, and proxies the SSE stream from FastAPI.
2. RAG search runs before LLM streaming. If Qdrant is unavailable, the chat route logs a warning and continues without context (non-blocking failure).
3. Retrieved sources are emitted as an SSE meta token (`[SOURCES:...]`) so the frontend can show citations without polluting the message body.
4. **Prompt caching** (API cousin of model KV cache) — Claude sends `cache_control` breakpoints on the stable system prompt and prior conversation turns; OpenAI relies on automatic prefix caching (plus `prompt_cache_key` when the SDK supports it). Dynamic RAG context goes in an uncached `system_extra` block so it does not bust the cache. Toggle with `PROMPT_CACHE_ENABLED` (default `true`). Real attention KV tensors stay on the provider GPU; Gemini/Vertex Cached Content is not wired yet.

## Hybrid RAG retrieval

Qdrant collections use **named vectors**:

| Name | Type | Role |
|------|------|------|
| `dense` | cosine dense | Semantic similarity (sentence-transformers / Vertex) |
| `bm25` | sparse + `Modifier.IDF` | Lexical BM25-style match on chunk text |

Query path (`RAG_SEARCH_MODE=hybrid`, default):

1. Embed the query → dense prefetch (`top_k * 2`)
2. Sparse-encode the query tokens → BM25 prefetch (`top_k * 2`)
3. Fuse with Qdrant `Fusion.RRF`
4. Return top-k payloads (`text`, `source`, `doc_id`, `score`) for citations

`RAG_SEARCH_MODE=vector` skips sparse prefetch and searches `dense` only (baseline for the eval harness). Vertex Matching Engine has no sparse path and always falls back to dense.

Related files: `ai-backend/services/vectorstore/qdrant_store.py`, `sparse.py`, `rank_fusion.py`, `services/rag.py`, `scripts/eval_rag.py`.

## PR review flow

```mermaid
sequenceDiagram
  participant GH as GitHub
  participant GW as Go_Gateway
  participant Q as Redis_PubSub
  participant W as Python_Worker
  participant AI as LLM_Provider

  GH->>GW: POST /webhook/github
  GW->>GW: Verify HMAC + dedup delivery/SHA
  GW->>Q: Enqueue job (id, delivery_id, idempotency_key)
  W->>Q: Claim job (BRPOPLPUSH or Pub/Sub push)
  alt already succeeded
    W-->>Q: Ack duplicate
  else process
    W->>GH: Fetch PR diff
    W->>AI: Review (in-process retries + exp backoff)
    W->>GH: Post review comment
    W->>W: Mark succeeded or retry/DLQ
  end
```

Key details:

1. **Signature verification** happens in Go middleware before any job is enqueued — invalid webhooks are rejected with 401.
2. The queue decouples webhook receipt from LLM processing, so slow reviews never cause GitHub webhook timeouts.
3. Reviews use a structured markdown prompt with severity labels (Critical / Suggestion / Nit) for consistent output.
4. **Job reliability** — each job has an ID, GitHub `X-GitHub-Delivery` dedup, and `repo#pr@sha` idempotency. Redis uses a processing list + delayed retry ZSET + `webhook_jobs_dlq`. Pub/Sub returns 503 on retryable failure and forwards to `devmind-pr-jobs-dlq` after 5 deliveries. Worker status lives in `jobs.db` (`GET /jobs/{id}`).
5. **  shutdown** — gateway `http.Server.Shutdown`; worker finishes the in-flight review before exiting. Redis in-flight jobs are requeued on restart.

## Failure modes

| Failure | Behavior |
|---------|----------|
| Qdrant unreachable | Chat continues without RAG context; warning logged |
| LLM provider timeout | SSE stream ends with error; partial response may be saved |
| Invalid webhook signature | 401 response; no job enqueued |
| Monthly chat quota exceeded | 402 from api-server before reaching ai-backend |
| Worker crash mid-review | Redis: job stays in `webhook_jobs_processing` and is requeued on restart. Pub/Sub: 503 redelivers until max attempts, then DLQ. Succeeded SHA/delivery is skipped (idempotent). |
| Transient GitHub/LLM error | In-process retries (3) with exponential backoff + jitter, then queue-level retry up to `max_attempts` (5) |
| Job exceeds max attempts | Written to dead-letter queue (`webhook_jobs_dlq` / `devmind-pr-jobs-dlq`); status `dead_letter` |
| Duplicate GitHub webhook | Same `X-GitHub-Delivery` or `repo#pr@sha` returns 200 `duplicate` and does not post another comment |

## Data stores

| Store | Used for | Tradeoff |
|-------|----------|----------|
| **Postgres** (via Drizzle) | Users, sessions, conversations, billing, GitHub activity, engineering DNA profiles/insights | Shared across Cloud Run instances; `connect-pg-simple` sessions |
| **Qdrant** | Hybrid dense + BM25 sparse RAG; DNA chunks tagged with `user_id` + `source=engineering_dna` | Self-hosted or cloud; Vertex Vector Search available as dense-only alternative |
| **Redis / PubSub** | PR review job queue | Redis for local dev; Google Pub/Sub in production on GCP |
| **Worker SQLite (`jobs.db`)** | Webhook job status / dedup ops | Operator-facing; product activity lives in Postgres |

## Scale path (10k users)

What would change at higher scale, without rewriting the architecture:

1. **Postgres tuning** — Connection pooling (PgBouncer), read replicas once chat/activity volume grows.
2. **Rate limiting** — Per-user token bucket on `/api/chat` and `/review` endpoints.
3. **Worker pool** — Horizontal scaling of Python workers with Pub/Sub consumer groups.
4. **Embedding cache** — Cache query embeddings in Redis to avoid re-computing identical searches.
5. **CDN for frontend** — Static assets served from Cloud CDN / Cloud Storage.

## Deployment (GCP)

Production runs on **Cloud Run** with four services:

- `devmind-frontend` — React static build
- `devmind-api-server` — Express (auth, billing, chat proxy)
- `devmind-ai-backend` — FastAPI (LLM + RAG)
- `devmind-gateway` + `devmind-ai-worker` — Webhook + background review

Secrets are loaded from **Secret Manager** (`USE_GCP_SECRETS=true`). Structured JSON logs go to **Cloud Logging**. Cloud Build configs live in `ai-backend/cloudbuild*.yaml`.

## Key design tradeoffs

| Decision | Chosen | Alternative | Rationale |
|----------|--------|-------------|-----------|
| Monorepo | pnpm + Go module + Python venv | Separate repos | Easier to demo as one project; shared OpenAPI spec |
| Chat persistence | Express api-server (Postgres) | Direct FastAPI SQLite | Keeps auth/quota/billing in one layer |
| Push history | GitHub Events API after OAuth | Webhook `push` events | Public activity without repo install; webhooks stay `pull_request`-only |
| Engineering DNA | Public Events + public PR diffs + stored DevMind reviews | Broader OAuth scopes | Keeps `read:user user:email`; insights require evidence IDs; no invented scores |
| RAG store | Qdrant hybrid (dense+BM25 RRF) | Dense-only / Pinecone / pgvector | Lexical + semantic recall; `RAG_SEARCH_MODE=vector` keeps an A/B baseline |
| LLM abstraction | Provider interface in Python | LiteLLM | Lightweight; only 4 providers needed |
| PR output format | Structured markdown | JSON schema output | Simpler to render; severity parsed on frontend |

## Related files

- Chat route: `ai-backend/routes/chat.py`
- RAG service: `ai-backend/services/rag.py`
- Webhook middleware: `middleware/verify.go`
- Job model / dedup: `models/job.go`, `handlers/github.go`, `queue/`
- Worker jobs: `ai-backend/worker.py`, `ai-backend/services/jobs.py`, `ai-backend/services/job_store.py`
- Review prompts: `ai-backend/services/review_prompt.py`
- Chat proxy: `artifacts/api-server/src/routes/chat.ts`
- Activity API: `artifacts/api-server/src/routes/activity.ts`
- Engineering DNA: `artifacts/api-server/src/routes/dna.ts`, `services/dna.ts`, `ai-backend/routes/dna.py`
- Frontend hooks: `artifacts/frontend/src/hooks/use-chat.ts`, `use-activity.ts`, `use-dna.ts`
