# Prior Authorization API

A service for health-plan prior authorization. Provider offices submit requests, clinical reviewers decide them procedure by procedure, members follow their outcomes, and operations staff oversee the queue and audit every step.

| | |
|---|---|
| **Stack** | Python 3.13 · FastAPI · SQLAlchemy 2 · Alembic · PostgreSQL 17 |
| **Runs on** | Docker Compose (local) · AWS ECS Fargate, RDS and ALB (CloudFormation) |
| **API docs** | OpenAPI at `/docs` and `/openapi.json` |
| **Brief** | [rgavrilov5/prior-auth-api-challenge](https://github.com/rgavrilov5/prior-auth-api-challenge) |

This document covers how to run and use the service, then explains its design: how each requirement maps to a mechanism, every assumption the implementation depends on, and how the system behaves under concurrency and failure.

---

## Contents

**Using the service**
1. [Overview](#1-overview)
2. [Getting started](#2-getting-started)
3. [API reference](#3-api-reference)
4. [Configuration](#4-configuration)

**Design**

5. [Architecture](#5-architecture)
6. [Requirements traceability](#6-requirements-traceability)
7. [Submission](#7-submission)
8. [Review workflow](#8-review-workflow)
9. [Access control](#9-access-control)
10. [Audit and compliance](#10-audit-and-compliance)
11. [Support tooling](#11-support-tooling)
12. [Decision notifications](#12-decision-notifications)

**Operations**

13. [Reliability](#13-reliability)
14. [Deployment on AWS](#14-deployment-on-aws)
15. [Testing](#15-testing)

**Reference**

16. [Assumptions and decisions](#16-assumptions-and-decisions)
17. [Known limitations and roadmap](#17-known-limitations-and-roadmap)
18. [Development process and AI usage](#18-development-process-and-ai-usage)

---

## 1. Overview

Before a patient can have certain procedures, their provider must obtain approval from the health plan. Four audiences use this service:

| Audience | Uses the service to |
|---|---|
| **Provider offices** (staff, or partner systems acting for them) | Submit requests for their patients and follow decisions |
| **Reviewers** (nurses and physicians) | Take requests from a shared queue and approve or deny each procedure |
| **Members** (patients) | See the status and outcome of their requests |
| **Operations admins** | Reassign work, audit request history and support offices |

**Key capabilities**

- **Actionable validation.** Every problem in a submission is reported in one response, each with the field to fix and a stable error code.
- **Retry-safe submission.** Idempotency keys, plus duplicate detection for clients that don't send them.
- **Safe concurrent review.** A request has exactly one owner, conflicts of interest are enforced on every path to a reviewer, and decisions are final.
- **Enforced attribution.** Every decision records who made it and when. PostgreSQL enforces this, not only the application.
- **Complete audit trail.** Every change and every view of a request is recorded in an append-only log.
- **Data minimization by design.** Each audience has its own response schemas. Member responses have no fields for clinical notes or reviewer reasoning, so those can't be serialized by mistake.
- **Reliable notifications.** A transactional outbox delivers decisions to offices in commit order, at least once.
- **Predictable failure.** Every wait on the database has a timeout. Transient failures return a retryable `503` with `Retry-After`.

---

## 2. Getting started

### Run with Docker Compose

```bash
docker compose up --build
```

Compose starts PostgreSQL and runs a one-shot `migrate` job, which applies the schema migrations and loads synthetic seed data. The API starts once that job succeeds.

| Endpoint | Purpose |
|---|---|
| http://localhost:8000/docs | Interactive API documentation |
| http://localhost:8000/openapi.json | OpenAPI specification |
| `/healthz`, `/readyz` | Liveness and readiness probes |
| `/dev/tokens` | Bearer tokens for every seeded user (local only; see below) |

### Authentication in development

The identity service is simulated with HS256 JWTs. When `ENABLE_DEV_TOKENS=true` (the default in `docker-compose.yml`, and never in production), `GET /dev/tokens` returns a bearer token for each seeded user.

| Seeded user | Role | Notes |
|---|---|---|
| Portland Family Medicine front desk | `provider_office` | Maine (`America/New_York`). Patients: Alex `M100001`, Sam `M100003` |
| Honolulu Orthopedic Group office | `provider_office` | Hawaii (`Pacific/Honolulu`). Patients: Jordan `M100002`, Sam |
| Lakeshore Imaging integration | `provider_office` | Chicago. Patient: Casey `M100004`. Represents a partner system |
| Alex Rivera, Jordan Lee | `member` | Patients |
| Riley Chen, RN | `reviewer` | Doesn't treat patients, so is never conflicted |
| Dr. Morgan Kealoha | `reviewer` | Practices in Honolulu, so is never shown Jordan's or Sam's requests |
| Pat Quinn | `admin` | Operations |

Sam's coverage has lapsed, so submissions for Sam show the coverage rejection.

### Walkthrough

```bash
TOKENS=$(curl -s localhost:8000/dev/tokens)
tok() { echo "$TOKENS" | python -c "import sys,json; print(next(u['token'] for u in json.load(sys.stdin) if u['display_name'].startswith('$1')))"; }
OFFICE=$(tok Portland); NURSE=$(tok Riley); ADMIN=$(tok Pat); ALEX=$(tok Alex)

# 1. An invalid submission: every problem is returned at once, each with the field to fix.
curl -s -X POST localhost:8000/v1/provider/prior-auth-requests \
  -H "Authorization: Bearer $OFFICE" -H "Content-Type: application/json" \
  -d '{"member_number":"M100001","diagnosis_code":"M17.11","date_of_service":"2020-01-01",
       "service_lines":[{"code":"27447","units":45}]}'

# 2. A valid submission. The Idempotency-Key makes it safe to retry.
curl -s -X POST localhost:8000/v1/provider/prior-auth-requests \
  -H "Authorization: Bearer $OFFICE" -H "Content-Type: application/json" -H "Idempotency-Key: demo-1" \
  -d '{"member_number":"M100001","diagnosis_code":"M17.11","date_of_service":"2027-01-15",
       "service_lines":[{"code":"27447","units":1},{"code":"E0601","units":1}],
       "clinical_note":"Synthetic note: failed conservative therapy."}'

# 3. A reviewer claims the oldest request, then decides each procedure (IDs come from the response).
curl -s -X POST localhost:8000/v1/reviewer/queue/claim-next -H "Authorization: Bearer $NURSE"
curl -s -X POST localhost:8000/v1/reviewer/prior-auth-requests/<id>/decision \
  -H "Authorization: Bearer $NURSE" -H "Content-Type: application/json" \
  -d '{"decisions":[{"service_line_id":"<line 1>","outcome":"approved"},
                    {"service_line_id":"<line 2>","outcome":"denied","denial_reason":"Criteria not met"}]}'

# 4. The office receives a notification, the member sees outcomes only, and the admin sees every step.
curl -s localhost:8000/v1/provider/notifications -H "Authorization: Bearer $OFFICE"
curl -s localhost:8000/v1/member/prior-auth-requests -H "Authorization: Bearer $ALEX"
curl -s localhost:8000/v1/admin/prior-auth-requests/<id>/audit-trail -H "Authorization: Bearer $ADMIN"
```

### Local development

The tests run against a real PostgreSQL, because many of the guarantees under test live in its constraints and triggers.

**With Docker only:**

```bash
docker compose --profile test run --rm tests
```

**With a local Python environment:**

```bash
python -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt

# PostgreSQL on the port the default settings expect
docker run -d --name prior-auth-db -p 55432:5432 \
  -e POSTGRES_USER=prior_auth -e POSTGRES_PASSWORD=prior_auth -e POSTGRES_DB=prior_auth \
  postgres:17-alpine

alembic upgrade head && python -m app.seed               # schema and synthetic data
ENABLE_DEV_TOKENS=true uvicorn app.main:app --reload     # API on http://localhost:8000

pytest -q                                                # creates and migrates prior_auth_test
ruff check . && ruff format --check .                    # lint and formatting
```

---

## 3. API reference

The full contract, including request and response schemas, field descriptions and examples, is published as OpenAPI at `/docs`. This section summarizes it.

### Authentication

Send `Authorization: Bearer <token>`, using a token issued by the identity service. Each user has exactly one role, and each role has its own path prefix. Calling another role's endpoints returns `403 forbidden`.

### Endpoints

| Method and path | Description |
|---|---|
| **Provider offices** (`provider_office`) | |
| `POST /v1/provider/prior-auth-requests` | Submit a request. `201` when created; `200` for an idempotent replay |
| `GET /v1/provider/prior-auth-requests` | List the practice's requests (filter: `status`; paging: `limit`, `offset`) |
| `GET /v1/provider/prior-auth-requests/{id}` | Get one of the practice's requests |
| `GET /v1/provider/notifications` | Poll for decision notifications (`cursor`, `limit`) |
| **Reviewers** (`reviewer`) | |
| `GET /v1/reviewer/queue` | Requests waiting to be claimed, oldest first |
| `POST /v1/reviewer/queue/claim-next` | Claim the oldest eligible request; `204` if the queue is empty |
| `POST /v1/reviewer/prior-auth-requests/{id}/claim` | Claim a specific request |
| `GET /v1/reviewer/prior-auth-requests` | Requests assigned to me (default `status=in_review`) |
| `GET /v1/reviewer/prior-auth-requests/{id}` | Get a request I may see |
| `POST /v1/reviewer/prior-auth-requests/{id}/decision` | Decide every procedure on the request |
| **Members** (`member`) | |
| `GET /v1/member/prior-auth-requests` | List my requests |
| `GET /v1/member/prior-auth-requests/{id}` | Get one of my requests |
| **Operations admins** (`admin`) | |
| `GET /v1/admin/prior-auth-requests` | Search all requests (`status`, `practice_id`, `reviewer_user_id`) |
| `GET /v1/admin/prior-auth-requests/{id}` | Get any request. Returns an `ETag` |
| `GET /v1/admin/prior-auth-requests/{id}/audit-trail` | Full history of a request |
| `PUT /v1/admin/prior-auth-requests/{id}/assignment` | Reassign, or return to the queue (`reviewer_user_id: null`). Requires `If-Match` |
| `GET /v1/admin/submission-attempts` | Support log of submission attempts (`correlation_id`, `practice_id`, `outcome`, `since`) |
| `GET /v1/admin/reviewer-workload` | Open requests per reviewer |

### Errors

Every error, from validation failures to unexpected crashes, uses one envelope:

```json
{
  "error": {
    "code": "validation_failed",
    "message": "The request has 2 problems. Fix each one listed in `details` and resubmit.",
    "correlation_id": "3431b944-…",
    "details": [
      { "field": "date_of_service", "code": "date_of_service_in_past",
        "message": "The date of service 2020-01-01 is before today (2026-11-24, your practice's local date). Procedures that have already happened must go through retro review, not prior authorization." },
      { "field": "service_lines[0].units", "code": "units_require_confirmation",
        "message": "45 units is unusually high (more than 30) and is usually a typo. Correct the units, or if the amount is intended, resubmit with `confirm_high_units: true` on this procedure." }
    ]
  }
}
```

Clients should branch on `code`, which is stable, and display `message`, whose wording may change. Each entry in `details` has a JSON path to the field, its own `code` and an instruction. Every error code is a class in `app/errors.py`.

| Status | `error.code` | Meaning |
|---|---|---|
| 401 | `unauthenticated` | Missing, expired or invalid token |
| 403 | `forbidden` | The caller's role can't use this endpoint |
| 404 | `not_found` | Doesn't exist, or isn't visible to the caller |
| 409 | `not_claimable` | The request is no longer in the queue |
| 409 | `not_assigned_to_you` | Only the assigned reviewer can decide |
| 409 | `already_decided` | Decisions are final |
| 409 | `reviewer_conflict_of_interest` | The reviewer treats the patient |
| 409 | `idempotency_key_reused` | The key was already used with a different body |
| 409 | `duplicate_request` | The member already has a request for this procedure and date of service |
| 409 | `coverage_ended` | Coverage no longer includes the date of service, so approval isn't allowed |
| 412 | `stale_version` | The request changed since the caller loaded it |
| 413 | `payload_too_large` | The body exceeds the size limit |
| 422 | `validation_failed` | One or more fields are invalid; see `details` |
| 428 | `precondition_required` | `If-Match` is required |
| 500 | `internal_error` | Unexpected failure; quote the correlation ID to support |
| 503 | `temporarily_unavailable` | Transient; retry after `Retry-After` seconds |

### Retries, idempotency and duplicates

- **`503 temporarily_unavailable`** is always safe to retry, after the `Retry-After` delay and with backoff.
- **`Idempotency-Key`** (recommended for system integrations): retrying a submission with the same key and body returns the original request with `200`. Reusing a key with a different body returns `409 idempotency_key_reused`. Keys are scoped to the practice.
- **Without a key**, a retried submission that had already been committed is rejected as `409 duplicate_request`, and the error names the original request. A retry therefore never creates a second request.

### Concurrency control

Admin views of a request include a `version`, which is also returned as an `ETag`. A reassignment must send that value in `If-Match`. If the request has changed since it was loaded (another admin reassigned it, or a reviewer claimed it), the call returns `412 stale_version` instead of overwriting that change.

### Correlation IDs

Every response carries `X-Correlation-ID`, and every error body repeats it. Clients may send their own value (1–64 characters from `A-Z a-z 0-9 . _ -`) so that both sides can search their records for the same ID.

### Versioning

Paths are versioned (`/v1`). Breaking changes go to a new version, and existing versions keep working.

---

## 4. Configuration

All settings are environment variables (`app/config.py`). A `.env` file is also read.

| Variable | Default | Description |
|---|---|---|
| `DATABASE_URL` | `postgresql+psycopg://prior_auth:prior_auth@localhost:55432/prior_auth` | Connection URL |
| `DB_HOST`, `DB_PORT`, `DB_NAME`, `DB_USERNAME`, `DB_PASSWORD` | unset, `5432`, `prior_auth` | Alternative to `DATABASE_URL` for managed databases. When `DB_HOST` is set, these take precedence, and the password needs no URL escaping |
| `DB_SSLMODE` | unset | libpq `sslmode`, e.g. `require` or `verify-full` |
| `DB_CONNECT_TIMEOUT_S` | `3` | Connection timeout |
| `DB_STATEMENT_TIMEOUT_MS` | `5000` | Server-side statement timeout |
| `DB_LOCK_TIMEOUT_MS` | `2000` | Maximum wait for a row lock |
| `DB_IDLE_IN_TRANSACTION_TIMEOUT_MS` | `15000` | Ends sessions that hold a transaction open while idle |
| `DB_POOL_SIZE`, `DB_MAX_OVERFLOW`, `DB_POOL_TIMEOUT_S` | `10`, `10`, `5` | Connection pool sizing and maximum wait |
| `MAX_REQUEST_BODY_BYTES` | `1000000` | Larger bodies are rejected with `413` before being read |
| `JWT_SECRET`, `JWT_ALGORITHM` | development value, `HS256` | Token verification. **Set `JWT_SECRET` in every real environment** |
| `ENABLE_DEV_TOKENS` | `false` | Mounts `GET /dev/tokens`. Never enable it outside development |
| `SEED_DEMO_DATA` | `true` | Read by `scripts/migrate.sh`: whether to load synthetic data |
| `TEST_DATABASE_URL` | `…/prior_auth_test` on the default server | Database used by the test suite (created if missing) |

---

## 5. Architecture

### Components

```mermaid
flowchart LR
    subgraph Clients
        O[Provider office / partner system]
        M[Member]
        R[Reviewer]
        A[Ops admin]
    end

    subgraph API["API service (stateless, horizontally scalable)"]
        MW["Request middleware<br/>correlation ID · JSON log · size limit · last-resort errors"]
        AU["Auth: token → Principal"]
        subgraph Routers["One router per audience"]
            P["/v1/provider"]
            ME["/v1/member"]
            RV["/v1/reviewer"]
            AD["/v1/admin"]
        end
        S["Services<br/>submissions · review · visibility · audit · outbox · oversight"]
        D["Domain rules<br/>(pure functions)"]
    end

    DB[("PostgreSQL<br/>constraints · triggers · outbox")]

    O & M & R & A --> MW --> AU --> Routers --> S --> D
    S --> DB
```

| Layer | Responsibility |
|---|---|
| **Middleware** | Concerns that apply to every request, including ones that fail: correlation IDs, request logging, body size limits, and a last-resort error handler |
| **Routers** (`app/api/`) | Thin and audience-specific. Each router owns its request and response schemas and its transactions |
| **Services** (`app/services/`) | Use cases (submit, claim, decide, reassign, read). They stage changes on the request's session and never commit |
| **Domain** (`app/domain/`) | Business rules as pure functions over plain data, with no I/O |
| **PostgreSQL** | System of record, and the last line of defence for invariants |

### Transaction management

Each request gets one database session, shared by the endpoint and every service it uses. That session is created with `autobegin=False`, so it can't touch the database until a transaction has been opened explicitly. Every endpoint therefore has the same shape:

```python
with session.begin():           # BEGIN
    pa_request = reviews.decide(reviewer, request_id, decisions)
    out = ReviewerRequestOut.of(pa_request)
                                # COMMIT (or ROLLBACK if anything raised)
return out                      # the response is only produced after a successful commit
```

- A state change, its audit event and its notification commit **together or not at all**.
- Nothing commits implicitly. There are no commits in dependency teardown or inside services, and code outside a `begin()` block can't reach the database.
- Where an endpoint needs a second transaction, such as recording a rejected submission after the first transaction rolls back ([§11](#11-support-tooling)), it opens a second `with session.begin():` block in the endpoint itself.
- Authentication runs before the endpoint, in its own short read-only transaction.

### Data model

```mermaid
erDiagram
    PRACTICES ||--o{ PATIENT_PRACTICE_LINKS : has
    MEMBERS ||--o{ PATIENT_PRACTICE_LINKS : has
    MEMBERS ||--o{ COVERAGES : has
    CLINICIANS ||--o{ CLINICIAN_PRACTICES : "works at"
    PRACTICES ||--o{ CLINICIAN_PRACTICES : employs
    USERS }o--o| MEMBERS : "is (member)"
    USERS }o--o| PRACTICES : "works for (office)"
    USERS }o--o| CLINICIANS : "is (reviewer who treats)"
    PRIOR_AUTH_REQUESTS ||--|{ SERVICE_LINES : contains
    PRIOR_AUTH_REQUESTS ||--o{ AUDIT_EVENTS : "history"
    PRIOR_AUTH_REQUESTS ||--o{ NOTIFICATIONS : "outbox"
    PRIOR_AUTH_REQUESTS ||--o{ SUBMISSION_ATTEMPTS : "support log"
```

| Table | Contents |
|---|---|
| `prior_auth_requests` | One row per request: member, practice, diagnosis, date of service, clinical note, status, assignment, decision attribution, and a `version` for optimistic concurrency |
| `service_lines` | One row per procedure (CPT/HCPCS code and units), each with its own outcome, denial reason, decider and timestamp |
| `audit_events` | Append-only history of changes and views |
| `submission_attempts` | Support log of every call to the submission endpoint |
| `notifications` | Transactional outbox of decision events |
| Reference data | Practices, members, coverage, patient–practice links, clinicians and their affiliations, users. Seeded; the brief requires no management endpoints |

**Schema conventions**

- **Statuses are `text` columns with `CHECK` constraints, not PostgreSQL enums.** Adding a value means swapping a constraint rather than running `ALTER TYPE`.
- **Each user row carries exactly the link its role requires,** enforced by constraints: a member user references a member, an office user references a practice, and only reviewers may reference a clinician.
- **Partial indexes serve the hot queries:** the queue (`WHERE status = 'pending_review'`, ordered by `submitted_at`) and open work per reviewer (`WHERE status = 'in_review'`).
- **The schema is defined twice, deliberately.** The migrations are plain SQL, where constraints and triggers are easiest to review, and the ORM mappings are what the code uses. `test_schema_sync.py` fails if the two drift apart.

### Request lifecycle

```mermaid
stateDiagram-v2
    [*] --> pending_review: office submits
    pending_review --> in_review: reviewer claims
    in_review --> pending_review: admin returns to queue
    in_review --> in_review: admin reassigns
    in_review --> approved: all procedures approved
    in_review --> denied: all procedures denied
    in_review --> partially_approved: mixed outcomes
    approved --> [*]
    denied --> [*]
    partially_approved --> [*]
```

The database enforces the shape of each state, not only its name:

| State | Constraint |
|---|---|
| `pending_review` | No reviewer assigned (`queue_has_no_owner`) |
| `in_review` | Exactly one reviewer assigned (`review_has_owner`) |
| Decided | `decided_by_user_id` and `decided_at` present (`decision_is_attributed`) |
| Decided | No further UPDATE or DELETE (trigger `prior_auth_requests_decisions_final`) |

### Deployment topology

```mermaid
flowchart LR
    DB[(Postgres)] --> MIG["migrate job (one-shot)<br/>alembic upgrade + seed"]
    MIG -- "completed successfully" --> API1[API replica]
    MIG -- "completed successfully" --> API2[API replica …]
    LB[Load balancer] -- "routes only to /readyz = 200" --> API1 & API2
```

The API holds no state between requests, so it scales horizontally by adding replicas. Schema migrations run once per deploy, in a dedicated job, before any replica starts.

---

## 6. Requirements traceability

Each business requirement maps to a specific mechanism. Wherever a requirement could be silently broken by future code, the design enforces it rather than relying on convention.

| Requirement | Implication | Mechanism |
|---|---|---|
| "Each group has its own roadmap… auditors are next" | Change one audience without affecting others | One router and one set of response schemas per audience ([§5](#5-architecture), [§9](#9-access-control)) |
| "The UM team changes its mind often" | Rules editable in one place and testable in milliseconds | Business rules as pure functions in `app/domain/` ([§7](#7-submission)) |
| "Tell them exactly what to fix" | Report every problem, with a field path and a stable code | Collect-all validation and one error envelope ([§3](#3-api-reference), [§7](#7-submission)) |
| "From Maine to Hawaii" | "Today" depends on the office's location | Practice-local dates via IANA time zones ([§7](#7-submission)) |
| "Once picked up, it's theirs" | No double claims, even under concurrency | Row locks and `FOR UPDATE SKIP LOCKED` ([§8](#8-review-workflow)) |
| "Never review a patient they treat" | Enforced on every path to a reviewer | One conflict rule reused by queue, claim, reassignment and decision ([§8](#8-review-workflow)) |
| "Decisions are final" | Immutable after decision, whatever the code path | Database triggers ([§8](#8-review-workflow), [§10](#10-audit-and-compliance)) |
| "Members must never see notes or reasoning" | Leaks must be structurally impossible | Member schemas have no such fields ([§9](#9-access-control)) |
| "Show every step: who did what, and when" | The audit trail can't drift from reality | Audit events written in the same transaction as the change; append-only ([§10](#10-audit-and-compliance)) |
| "Approved with no record of who approved it… cannot happen again" | The guarantee must survive application bugs | `CHECK` constraints in PostgreSQL ([§10](#10-audit-and-compliance)) |
| "HIPAA-covered entity" | Minimum necessary access, access logging, no PHI in logs | Scoped reads, view auditing, data-free logs ([§9](#9-access-control), [§10](#10-audit-and-compliance), [§13](#13-reliability)) |
| "My submission didn't go through" | Any attempt can be traced, even a malformed one | Correlation IDs and a log of every submission attempt ([§11](#11-support-tooling)) |
| "Partners build from our documentation alone" | A predictable, retry-safe contract | OpenAPI, stable error codes, idempotency, `/v1` ([§3](#3-api-reference)) |
| Wishlist: notifications, reviewer workload | Reliable events; inexpensive aggregates | Transactional outbox; workload query ([§12](#12-decision-notifications)) |

---

## 7. Submission

> **Requirement:** "Offices complain constantly that when we reject a submission, they can't tell why."

### Validation

Validation runs every rule and returns every failure in one response ([error format](#errors)). It has two layers, and both produce the same envelope:

1. **Shape** (Pydantic): types, required fields, lengths and allowed characters. Unknown fields are rejected (`extra="forbid"`), so a misspelt field such as `unit` is reported rather than silently ignored. Pydantic's developer-oriented messages are rewritten as plain instructions.
2. **Business rules** (`app/domain/submission_rules.py`): pure functions that take the draft, the practice's local date and the facts about the member. They return a normalized submission or raise with every error found.

Business rules can't run on a malformed body, so shape errors are reported first. That is the only case in which an office may need two attempts to see every problem.

| Rule | Behaviour | Rationale |
|---|---|---|
| **Date of service not in the past** | "Today" is the submitting practice's local date (an IANA zone stored per practice). Same-day procedures are accepted. | At 9 pm in Honolulu it is already the next day in Maine. A same-day procedure hasn't happened yet. |
| **No more than one year ahead** | Up to the same calendar date next year, inclusive. Feb 29 maps to Feb 28 (`MAX_YEARS_AHEAD`). | The plainest reading of "a year"; leap days need a defined answer. |
| **Active coverage** | A coverage period contains the date of service (end date inclusive; NULL means open-ended). Checked only when the date itself is valid. | Avoids a second, misleading error on a date that's already wrong. |
| **Patient linked to the practice** | An unknown member and a member not linked to the practice get the **same** error. | Prevents offices from probing who is enrolled. |
| **Units above 30** | Rejected unless the line sets `confirm_high_units: true`. Above 999 is always rejected. | "Almost always a typo" means sometimes legitimate (drugs, supplies). A confirmation flag catches typos without blocking valid care. |
| **Code formats** | CPT (5 characters, including Category II/III/PLA), HCPCS Level II (a letter A–V and 4 digits), and the ICD-10-CM shape. Codes are normalized (`m1711` → `M17.11`). | Checking that a code exists requires licensed code sets; `domain/codes.py` is the single integration point. |
| **Request shape** | One diagnosis; 1–20 procedures; each code listed once. | One diagnosis matches the brief. Repeated codes make per-line decisions ambiguous. |
| **Clinical note** | Optional text, up to 20,000 characters. | Attachments would need object storage, malware scanning and a content-type policy, which are out of scope. |
| **Text content** | Free-text fields, the idempotency key and search filters reject control characters and lone surrogates (`control_character`). Notes and denial reasons may contain tabs and line breaks. | PostgreSQL can't store some of these characters. Rejecting them up front returns a `422` that names the field, instead of a database error. |

### Idempotent submission

Partner systems retry on timeouts, on `503`s and after crashes. If the commit succeeded but the response was lost, an unprotected retry would create a second request.

```mermaid
sequenceDiagram
    participant C as Partner system
    participant API
    participant DB
    C->>API: POST (Idempotency-Key: K, body B)
    API->>DB: find request by (practice, K)
    alt not found
        API->>DB: SAVEPOINT; INSERT request (K, sha256(B))
        alt unique violation (concurrent retry won the race)
            API->>DB: ROLLBACK TO SAVEPOINT; re-read by (practice, K)
            API-->>C: 200 original request
        else inserted
            API-->>C: 201 created
        end
    else found, same fingerprint
        API-->>C: 200 original request (replay)
    else found, different fingerprint
        API-->>C: 409 idempotency_key_reused
    end
```

- Keys are scoped per practice, so different partners can't collide.
- A fingerprint of the normalized body prevents a key from being reused for a different request.
- The unique index on `(practice_id, idempotency_key)` provides the guarantee; the application only decides how to respond.

### Duplicate detection

The idempotency key is optional, so it can't be the only safeguard. A member may have **one request per procedure and date of service**, whatever that request's status:

| Existing request | Rationale |
|---|---|
| **Open** (queued or in review) | The office should follow the existing request. A second one would split review effort and could produce conflicting decisions. |
| **Decided** | Decisions are final. A denial is challenged through an appeal, not by resubmitting. |

A separate episode of care has a different date of service and is accepted.

- Duplicates are detected across practices. The error identifies the existing request only if it belongs to the submitting practice; otherwise it says "submitted by another practice" and discloses nothing more.
- The response is `409 duplicate_request`, with one `details` entry per duplicated procedure.
- **Concurrency:** before checking, the service takes a `FOR NO KEY UPDATE` lock on the member row. This serializes submissions for that one member only, and doesn't block the foreign-key checks of unrelated inserts. Once it holds the lock, the service looks up the idempotency key again, because a concurrent retry with the same key may have committed while it waited. That retry is treated as a replay, not a duplicate.

---

## 8. Review workflow

### Claiming

> **Requirement:** "Once a reviewer picks one up, it's theirs until they decide it or an admin hands it to someone else."

- **Claim a specific request:** lock the row (`SELECT … FOR UPDATE`), confirm that it is still `pending_review`, then assign it. Claiming a request you already own changes nothing, so retries are safe.
- **Claim the next request:** select the oldest eligible row with `FOR UPDATE SKIP LOCKED`. Reviewers can pull work concurrently without blocking each other or claiming the same request twice. A test runs 8 concurrent workers against 5 requests and verifies that each request is handed out exactly once.

### Conflict of interest

> **Requirement:** "A reviewer must never review a request for a patient they treat."

The data has no record of which clinician treats which patient. It has only patient–practice links and the practices each clinician works at. The implementation takes the conservative reading: a reviewer is conflicted if they work at **any** practice the patient is linked to, not only the practice that submitted the request.

```python
def treats_member(clinician_id, member_id) -> ColumnElement[bool]:
    if clinician_id is None:
        return false()  # reviewers who don't see patients are never conflicted
    return exists().where(
        PatientPracticeLink.member_id == member_id,
        PatientPracticeLink.practice_id == ClinicianPractice.practice_id,
        ClinicianPractice.clinician_id == clinician_id,
    )
```

This single SQL condition is used both as a **filter** (conflicted requests never appear in a reviewer's queue) and as a **check** (on claim, on admin reassignment, and again at decision time in case affiliations changed after the claim). Every path by which a request can reach a reviewer goes through it.

### Decisions

- The reviewer submits an outcome for **every** procedure in one call. Missing, unknown or repeated lines are reported together.
- Every denial requires a non-blank reason. Approvals may not carry one.
- The request status is derived from its lines: all approved gives `approved`, all denied gives `denied`, and anything else gives `partially_approved`.
- Each line records its own decider and timestamp, and so does the request.
- **Coverage is re-checked at decision time.** Coverage can end while a request waits in the queue. If the date of service is no longer covered, approvals are refused with `409 coverage_ended` (one `details` entry per approved line). Denials are still accepted, so the reviewer can close the request with a reason. Whether such requests should instead be held or routed to eligibility is an open question for the business ([§16](#16-assumptions-and-decisions)).
- **Decisions are final.** Triggers reject any later UPDATE or DELETE of a decided request or service line. Appeals are a separate process.

### Reassignment

`PUT /v1/admin/prior-auth-requests/{id}/assignment` accepts a reviewer ID, which reassigns the request (subject to the conflict check), or `null`, which returns it to the queue, for example when a reviewer is unavailable.

**Optimistic concurrency.** If two admins load the same request and each reassigns it, the second change must not silently overwrite the first. Every UPDATE to a request (claim, decision or reassignment) increments its `version`. The admin view returns the version in the body and as an `ETag`, and the assignment call requires it back in `If-Match`:

| Condition | Response |
|---|---|
| `If-Match` matches the current version | `200`, with the new `ETag` |
| The request changed after it was loaded | `412 stale_version`. Reload, review the change, and retry if it is still needed |
| `If-Match` is missing | `428 precondition_required` |

The row lock serializes the two writes; the version check tells the second admin that their view was out of date.

---

## 9. Access control

### Row-level scope

Every read goes through one function, `visible_requests(principal)`:

| Role | Can see |
|---|---|
| Member | Their own requests |
| Provider office | All requests from their practice, not only those they entered |
| Reviewer | Queue items they may claim, plus requests assigned to them or decided by them |
| Admin | All requests |

A request outside the caller's scope returns **`404`, not `403`**, so the API never confirms that a request, and therefore someone's care, exists.

### Field-level scope

Each audience has its own response schemas. The member schemas have **no fields** for clinical notes, diagnosis, denial reasons or reviewer identity, so a serialization error can't expose them. Members see a single `pending` status in place of the internal `pending_review` and `in_review` states.

### Denial reasons

Two requirements pull in opposite directions: every denial must have a reason, and members must never see reviewer reasoning. The implementation resolves them as follows:

- The reason is shown to the **provider office**, which needs it to correct the request, resubmit or appeal.
- It is **not** shown to members through this API.
- **Flagged for compliance:** members are normally entitled to written denial notices that include reasons. The implementation assumes those notices are produced by a separate correspondence process.

### Extending to new audiences

Adding auditors, for example, requires a new role, a new `api/auditor.py` module with its own schemas, and one new `case` in `visible_requests`. Nothing else changes.

---

## 10. Audit and compliance

> **Requirement:** "Last year an audit found a request marked 'approved' with no record of who approved it. That cannot happen again."

The guarantee has to hold on every code path, including code written in the future by people who haven't read this document. It is therefore enforced by the database:

```sql
CONSTRAINT decision_is_attributed CHECK (
    (status IN ('approved', 'denied', 'partially_approved'))
    = (decided_by_user_id IS NOT NULL AND decided_at IS NOT NULL)),

CONSTRAINT line_decision_is_attributed CHECK (
    (outcome IS NULL) = (decided_by_user_id IS NULL AND decided_at IS NULL)),

CONSTRAINT denial_has_reason CHECK (
    outcome IS DISTINCT FROM 'denied' OR coalesce(length(btrim(denial_reason)), 0) > 0)
```

The `coalesce` is essential. Without it, a NULL reason makes the expression NULL, and PostgreSQL treats a NULL `CHECK` result as passing. A test that writes through raw SQL, bypassing the application, verifies this.

### Audit trail

- Every state change (submitted, claimed, reassigned, returned to queue, decided) writes an `audit_events` row in the **same transaction** as the change.
- Each event records the actor, role, action, timestamp, correlation ID and details.
- The table is **append-only**: a trigger rejects UPDATE and DELETE.
- `GET /v1/admin/prior-auth-requests/{id}/audit-trail` returns the full history, with actor names.

### HIPAA safeguards

| Safeguard | Implementation |
|---|---|
| **Access logging** | Opening a request writes a `request.viewed` event. Reading an audit trail is itself logged as a view. |
| **Minimum necessary** | Row-level and field-level scoping ([§9](#9-access-control)). |
| **No PHI in request logs** | Request logs contain IDs, route templates, status codes and durations only: no bodies, no query values. |
| **No PHI in support records** | Submission attempts store the errors returned, never the submitted body. |
| **No PHI in error logs** | Invalid characters are rejected before reaching the database ([§7](#7-submission)). The engine runs with `hide_parameters=True`, so bound values never appear in exception text. PostgreSQL's own error messages can quote an offending value, so unhandled database errors are logged as their class, SQLSTATE, SQL statement (with placeholders) and stack frames, without the message. |

---

## 11. Support tooling

> **Requirement:** "My submission didn't go through."

Support staff must be able to explain what happened to a submission without asking the office to resend patient data.

1. **Every response carries `X-Correlation-ID`**, and every error body repeats it. Partners may supply their own ID so that both sides search for the same value.
2. **Every call to the submission endpoint is recorded** in `submission_attempts`, whether accepted, rejected or replayed: the user, time, practice, idempotency key, HTTP status and the exact errors returned.
3. **Requests rejected before the endpoint runs**, such as malformed JSON or missing fields, are recorded too. A custom route class, `LogsSchemaRejections`, catches the validation failure, records it and re-raises it. Because it runs outside dependency injection, it opens its own session and records the attempt through the same function as the endpoint.
4. Support searches with `GET /v1/admin/submission-attempts?correlation_id=…`, or by practice and time window.

A rejected attempt is recorded in a second transaction, which the endpoint opens after the submission's own transaction has rolled back (`_record_rejected_attempt` in `app/api/provider.py`). This write is **best effort**: if it fails, the office still receives the real `422` or `409`, and the failure is logged with the correlation ID.

---

## 12. Decision notifications

> **Wishlist:** "Offices would love to be notified when a decision is made."

### Transactional outbox

Calling an office's webhook directly from the decision code has two failure modes. If the call fails after the commit, the notification is lost. If the commit fails after the call, the office is notified of a decision that never happened. Instead, a decision writes a `notifications` row **in the same transaction**, so the event exists if and only if the decision committed. Offices poll the outbox today. A webhook relay could later drain the same table without any change to the decision code.

### Commit-ordered delivery

Polling with `WHERE id > :last_seen` can lose events. Sequence values are assigned in insert order, but rows become visible in commit order:

```text
  Txn A: INSERT notification → gets id 5 ──────────────────────── COMMIT
  Txn B:          INSERT notification → gets id 6 ── COMMIT
  Poller:                                   reads id 6, saves cursor = 6
  Poller (later):                                                          id > 6 … id 5 is never seen
```

Migration `0002` records the ID of the writing transaction (`xid8`) on each notification. Pollers only read rows written by transactions older than the oldest transaction still running, ordered by `(txid, id)`:

```python
commit_horizon = func.pg_snapshot_xmin(func.pg_current_snapshot())
select(Notification).where(
    Notification.practice_id == practice_id,
    Notification.txid < commit_horizon,                         # only finished transactions
    tuple_(Notification.txid, Notification.id) > after_cursor,  # resume after the cursor
).order_by(Notification.txid, Notification.id)
```

Any transaction that could still commit has a transaction ID at or above the horizon, so its events can only appear after a client's cursor, never behind it.

- **Cursor:** `next_cursor` is opaque. Delivery is at least once: process the page, then store the cursor, so a crash replays notifications rather than losing them.
- **Trade-off:** a long-running transaction delays delivery until it finishes, but never causes loss. The idle-in-transaction timeout bounds the delay.
- **Verification:** `test_events_committed_out_of_order_are_never_skipped` reproduces this interleaving with two real transactions. The test fails against the `id > last_seen` query and passes with the commit-ordered one.

### Reviewer workload

`GET /v1/admin/reviewer-workload` lists every reviewer, including those with no open work, with their count of open requests and their oldest open assignment. It is a single aggregate query, served by the partial index on `in_review`.

---

## 13. Reliability

**Steady state:** offices can submit and track requests, reviewers can work through the queue, decisions reach offices exactly as recorded, and every response carries a correlation ID. Each failure mode below is exercised by fault injection (mainly `tests/test_resilience.py`) to confirm that its impact stays within that design.

### Timeouts

An unbounded wait turns a slow dependency into an outage: each stuck request holds a worker thread until none are left.

| Budget | Value | Protects against |
|---|---|---|
| Connect timeout | 3 s | Unreachable database host |
| `statement_timeout` | 5 s | Runaway queries |
| `lock_timeout` | 2 s | Contended rows (claim, reassignment and decision on the same request) |
| `idle_in_transaction_session_timeout` | 15 s | A failed request holding locks |
| Pool size / overflow / wait | 10 / 10 / 5 s | Pool exhaustion. Sized below the 40 worker threads, so excess load is shed rather than queued |

All values are configurable ([§4](#4-configuration)).

### Failure contract

PostgreSQL reports transient conditions (connection loss, lock timeout, statement cancellation, serialization failure, deadlock, shutdown) as `OperationalError`. One handler maps all of them, and pool timeouts, to a retryable response:

```http
HTTP/1.1 503 Service Unavailable
Retry-After: 2
X-Correlation-ID: …

{"error": {"code": "temporarily_unavailable", "message": "…Retry shortly.", "correlation_id": "…", "details": []}}
```

Other database errors indicate defects and return `500`. A last-resort handler converts any unexpected exception into the standard envelope, with the correlation ID, so every failure is traceable. Invalid input is not treated as a defect: it is rejected with a `422` before it reaches the database.

### Health checks

- **`/healthz` (liveness)** checks only that the process is running. Restarting the API can't fix a database outage, and a failing liveness probe would only add a restart loop.
- **`/readyz` (readiness)** checks the database. While it returns `503`, the load balancer stops routing traffic to that replica.

### Fault injection results

| Fault | Expected behaviour | Verification |
|---|---|---|
| Database unreachable | `/healthz` 200, `/readyz` 503, API returns `503` with `Retry-After` in the standard envelope | 3 tests, plus a manual drill (Postgres stopped under Compose; the service recovered without a restart) |
| Row lock held by another transaction | Claim fails fast with `503`, then succeeds once the lock is released | 2 tests |
| Support log write fails | The office still receives its `422` | 1 test |
| Unexpected exception | `500` in the standard envelope, with the correlation ID | 1 test |
| Unexpected database error quoting request data | `500`; the log contains the SQLSTATE and statement but not the data | 1 test |
| Body over 1 MB | `413` before the body is read | 1 test |
| Out-of-order commits in the outbox | No notification skipped | 1 test |
| Growing result size | Constant number of SQL statements per page (no N+1 queries) | 1 test |
| Concurrent seeders | Data seeded exactly once | 1 test |
| Concurrent claimers, concurrent retries, concurrent identical submissions | One owner per request; one request per key; one request per procedure and date | 3 tests |

### Deployment safety

- Migrations and seeding run in a one-shot `migrate` job before any API replica starts, not during replica startup, where they would race.
- As a further safeguard, migrations hold a PostgreSQL advisory lock and seeding takes a transaction-scoped one, so concurrent runs take turns.
- `pool_pre_ping` discards connections the database has closed, for example after a restart or failover.
- On `SIGTERM`, Uvicorn has 20 seconds to finish in-flight requests, within Compose's 25-second grace period.

### Observability

Each request produces one JSON log line: correlation ID, method, **route template** (such as `/v1/reviewer/prior-auth-requests/{request_id}`), status and duration. Bodies and query values are never logged. Uvicorn's access log is disabled for the same reason.

```json
{"time": "2026-11-25T01:12:15+0000", "level": "INFO", "logger": "app.requests", "message": "request",
 "correlation_id": "demo-123", "method": "GET", "route": "/v1/provider/prior-auth-requests",
 "status": 401, "duration_ms": 2.1}
```

---

## 14. Deployment on AWS

`deploy/aws/` runs the same container image on **ECS Fargate** behind an **Application Load Balancer**, with **RDS for PostgreSQL 17**. The environment is defined in one CloudFormation template (`stack.yaml`), and a script (`deploy.sh`) runs the deployment steps in order.

```bash
# Requires the AWS CLI v2 (with credentials configured), Docker and git.
STACK_NAME=prior-auth AWS_REGION=us-east-1 deploy/aws/deploy.sh

# A demo stack with synthetic data, GET /dev/tokens enabled, and access limited to one IP address:
deploy/aws/deploy.sh EnableDevTokens=true AllowedIngressCidr=203.0.113.7/32
```

The script prints the API URL when it finishes. The first deployment takes about 15 minutes, mostly spent provisioning RDS.

```mermaid
flowchart LR
    U[Clients] -->|"HTTP, or HTTPS with CertificateArn"| ALB["ALB (public subnets)<br/>health check: /readyz"]
    ALB --> T1["API task (Fargate)"] & T2["API task (Fargate)"]
    MIG["migrate task (one-shot, per deploy)"] --> RDS
    T1 & T2 -->|"TLS (sslmode=require)"| RDS[("RDS PostgreSQL 17<br/>private subnets, encrypted")]
    SM[Secrets Manager<br/>DB credentials · JWT key] -.injected at task start.-> T1 & T2 & MIG
    T1 & T2 & MIG -.JSON logs.-> CW[CloudWatch Logs]
```

### Deployment sequence

1. Build the `runtime` image for `linux/amd64` (so it also builds correctly on ARM machines), tag it with the git commit, and push it to ECR. The repository is created on first use.
2. Update **only the migrate task** to the new image. On the first deployment, the stack is created with zero API tasks, because the schema doesn't exist yet.
3. Run migrations and seeding as a one-shot ECS task (`aws ecs run-task`). **The deployment stops if this task fails.**
4. Update the API service to the new image. CloudFormation waits for the service to stabilize, and the ECS deployment circuit breaker rolls back if new tasks never pass `/readyz`.

New code therefore never runs against an old schema.

### Environment mapping

| Concern | Docker Compose | AWS |
|---|---|---|
| Database connection | `DATABASE_URL` | `DB_HOST`, `DB_PORT` and `DB_NAME` from the stack; `DB_USERNAME` and `DB_PASSWORD` injected from the RDS-managed secret |
| TLS to the database | Off | `DB_SSLMODE=require` (RDS for PostgreSQL 17 rejects unencrypted connections) |
| JWT signing key | Development default | Generated in Secrets Manager and injected as `JWT_SECRET` |
| Liveness (`/healthz`) | — | ECS container health check; a database outage doesn't cause a restart loop |
| Readiness (`/readyz`) | Compose health check | ALB target group health check; traffic only reaches tasks that can connect to the database |
| Graceful shutdown | 20 s drain, 25 s grace period | 20 s drain, `stopTimeout` of 25 s, ALB deregistration delay of 30 s |
| TLS termination | — | At the ALB. Uvicorn trusts `X-Forwarded-Proto`, so redirects stay on HTTPS |
| Logs | stdout | stdout to CloudWatch Logs (`/ecs/<stack>`), one JSON object per line |
| Network exposure | Port 8000 | Only the ALB is public. Tasks accept traffic only from the ALB, and the database only from the tasks |

### Stack parameters

| Parameter | Default | Purpose |
|---|---|---|
| `CertificateArn` | unset | An ACM certificate enables HTTPS and redirects HTTP to it |
| `ApiDesiredCount` | `2` | Number of API tasks |
| `DbInstanceClass` | `db.t4g.micro` | RDS instance size |
| `DbMultiAz`, `DbDeletionProtection` | `false`, `false` | Multi-AZ standby and deletion protection for RDS. Enable both for production |
| `SeedDemoData` | `true` | Set to `false` to skip the synthetic users |
| `EnableDevTokens` | `false` | Only for stacks with synthetic data |

### Cost and teardown

The NAT gateway, ALB and RDS instance are billed hourly whether or not the API receives traffic. `aws cloudformation delete-stack --stack-name prior-auth` removes the stack. A final database snapshot is taken (`DeletionPolicy: Snapshot`) and the ECR repository is retained; delete both manually if they aren't needed.

### Validation

The template passes `cfn-lint`. The production image was tested the way ECS runs it, with these results:

- **Configuration:** it connected to a PostgreSQL 17 server that accepts only TLS connections (as RDS does), configured through the `DB_*` variables, with a password full of URL-special characters.
- **Migrations:** the migrate task succeeded, and running it a second time changed nothing.
- **Service:** the API handled submissions and claims, and redirects behind a TLS-terminating proxy stayed on HTTPS.
- **Database outage:** `/readyz` returned `503` while the database was down and recovered without a restart; `/healthz` stayed `200` throughout.

The test suite also passes in the `test` image.

**Not included in this stack** (see [§17](#17-known-limitations-and-roadmap)): autoscaling, WAF and rate limiting, a NAT gateway per Availability Zone or VPC endpoints, and alarms.

---

## 15. Testing

The suite has **152 tests** in 9 files. It runs against a real PostgreSQL because the database enforces many of the guarantees; mocking it would test the wrong thing.

| Layer | Coverage |
|---|---|
| **Domain unit tests** (`test_submission_rules.py`) | Every rule and threshold, code formats and leap days. No database; runs in milliseconds |
| **API integration** (`test_submission.py`, `test_review.py`, `test_visibility_and_audit.py`, `test_duplicate_requests.py`, `test_concurrent_admin_changes.py`, `test_input_safety.py`) | Each requirement end to end over HTTP: validation messages, time zones, idempotency, duplicate detection, claiming, conflicts of interest, decisions (including coverage that ends during review), stale admin views, invalid characters, access scope and the audit trail |
| **Database guarantees** | Raw SQL that bypasses the application, to show that constraints and triggers hold on their own |
| **Concurrency** | 8 workers racing on `claim-next`; 6 concurrent idempotent retries; 6 concurrent identical submissions without a key; two admins reassigning from the same view |
| **Fault injection** (`test_resilience.py`) | Outages, lock contention, partial failures, crashes, oversized input, out-of-order commits, N+1 queries, concurrent seeding, explicit transactions |
| **Schema drift** (`test_schema_sync.py`) | The ORM mappings and the migrated database agree on every column and its nullability |

**Conventions:**
- Each test checks one behaviour.
- Test names read as specifications (`test_unknown_and_unlinked_members_get_the_same_answer`).
- The clock is fixed at a moment when Maine and Hawaii are on different dates.
- Each test starts from a clean, re-seeded database.

---

## 16. Assumptions and decisions

The brief asked for ambiguities and contradictions to be resolved explicitly and recorded. This is every interpretation the implementation depends on.

**Submission**

1. **"Today" is the practice's local date.** Offices span time zones, so any single server date would be wrong for some of them.
2. **A same-day date of service is accepted.** A procedure later today hasn't already happened.
3. **"More than a year out"** means after the same calendar date next year; Feb 29 maps to Feb 28.
4. **More than 30 units requires explicit confirmation** rather than a hard limit ("almost always" is not "always"); 999 is the absolute maximum.
5. **Active coverage** means a coverage period containing the date of service, with the end date inclusive.
6. **Unknown and unlinked members receive the same error,** so enrollment isn't revealed.
7. **Code validation checks format only;** licensed code sets are out of scope.
8. **One diagnosis per request,** as specified; at most 20 procedures; no repeated codes.
9. **"Attach a clinical note" means a text field;** file attachments are out of scope.
10. **All validation problems are returned at once.** Shape errors are reported before business-rule errors.

**Review**

11. **Conflict of interest is interpreted conservatively:** working at *any* practice the patient is linked to counts as treating them. To be confirmed with the UM team; a feed of actual treatment relationships would be more precise.
12. **The conflict check also runs at decision time,** not only when the request is claimed.
13. **Re-claiming a request you already own changes nothing,** so retries are safe.
14. **Admins can return a request to the queue** as well as reassign it.
15. **A decision covers every procedure in one call;** mixed outcomes produce `partially_approved`.
16. **Denials require a reason; approvals may not carry one.**

**Visibility**

17. **Offices see all of their practice's requests,** not only those they entered.
18. **Reviewers** (not specified in the brief) see the queue items they may claim, plus their own cases.
19. **Denial reasons are visible to offices but not to members** through this API. Member denial notices are assumed to be issued by a separate correspondence process (flagged for compliance).
20. **Members don't see the diagnosis or any reviewer information,** and see `pending` instead of internal workflow states.
21. **Out-of-scope requests return `404`, not `403`.**

**Compliance and operations**

22. **Opening a request is audited as a view;** list endpoints are not logged per row (to be reviewed with compliance).
23. **Audit events are retained indefinitely** for now. A retention policy (at least 6 years for HIPAA documentation) is future work.
24. **Support records store returned errors, not submitted bodies** (PHI minimization).
25. **Identity:** tokens carry a user ID and role (simulated with HS256 JWTs), and the role claim must match the stored user record.
26. **Notifications are polled,** delivered at least once and in commit order. Webhooks are future work.
27. **The API is unreleased,** so changing the notification feed from `after_id` to `cursor` didn't need a new version. After release, it would.

**Data integrity**

28. **One request per member, procedure and date of service,** open or decided, across all practices. Resubmission is not a substitute for an appeal, and a new episode of care has a new date of service. Requests from other practices are counted but not disclosed.
29. **Coverage is re-checked at decision time.** If it has ended, approvals are refused and denials allowed. *Open question for the business:* should such requests instead be held, or routed to eligibility before review?
30. **Admin reassignment requires `If-Match`.** Reviewer claims and decisions don't: reviewers act on their own work, and ownership checks and row locks already make those operations safe.
31. **Free text rejects control characters,** except tabs and line breaks in notes and denial reasons. Such characters almost always indicate corrupted input.

---

## 17. Known limitations and roadmap

| Area | Current state | Planned approach |
|---|---|---|
| **Rate limiting** | None in the application; a single partner could exhaust the connection pool. | Per-partner limits at the API gateway or with a shared token bucket. An in-process limiter is ineffective across multiple replicas. |
| **Reads that write** | Opening a request writes an audit row, so reads can't be served from replicas. | Stream access events asynchronously (outbox to a log pipeline) so reads can use replicas. |
| **Pagination** | Offset-based for request lists: unstable under concurrent inserts and slower at depth. | Keyset cursors on `(submitted_at, id)`, as the notification feed already uses. |
| **Data growth** | `audit_events`, `submission_attempts` and `notifications` grow without bound. | Monthly partitioning, retention policies and archiving of cold partitions. |
| **Clock skew** | Audit timestamps come from each replica's clock. Ordering within a request remains correct (by ID, under the row lock). | NTP-disciplined hosts, or database-generated timestamps. |
| **Webhooks** | Offices poll for notifications. | A relay that drains the outbox using the same commit-ordered cursor, with signed payloads, retries with backoff, and dead-lettering. |
| **Metrics and alerting** | Structured logs only. | Per-route request rate, error rate and latency; queue depth and age of the oldest pending request (the key UM service level); outbox lag; `503` rate. |
| **Database high availability** | Single primary. | Managed PostgreSQL with a synchronous standby. Write paths are idempotent or retry-safe, so a failover appears as a brief burst of retryable `503`s. |
| **Identity** | Shared-secret JWTs. | Verify the identity service's tokens against its published keys (JWKS), with key rotation. Only `app/auth.py` changes. |
| **Code sets and attachments** | Format checks; text-only notes. | Licensed CPT, HCPCS and ICD-10 lookups; object storage with malware scanning for attachments. |
| **Resilience testing in production** | Fault injection in tests, plus one manual drill. | Scheduled game days: fail over the primary, inject latency (for example with toxiproxy) and saturate the pool, verifying that alerts fire and the `503` contract holds. |

---

## 18. Development process and AI usage

The service was built with Claude Code, an AI coding agent. Every change it made was reviewed and tested before it was committed. Development ran in five passes:

1. **Implementation.** The first version, built from the brief: schema, services, per-audience API, tests and Docker setup.
2. **Code-quality review.** A review of naming, function size, side effects, duplication, error handling and test design, followed by fixes for every finding. This pass introduced the service classes, one error class per code, the removal of hidden side effects, and tests that each check one behaviour.
3. **Systems review.** An evaluation of data correctness under concurrency and failure, fault behaviour, and deployment and scaling. This pass introduced the commit-ordered outbox, timeout budgets, the `503` contract, separate liveness and readiness checks, safe deploys and the fault-injection suite.
4. **Documentation.** This document and the OpenAPI descriptions.
5. **External review follow-up.** An external code review ([issue #1](https://github.com/aksh-ay06/prior-auth-api/issues/1)) found five issues, and all five were fixed:
   - duplicate detection without an idempotency key
   - a coverage re-check at decision time
   - explicit, endpoint-owned transactions
   - rejection of invalid characters, with data-free database error logs
   - optimistic concurrency for admin reassignment

**Defects found during development, and how they were caught**

| Defect | Detected by | Resolution |
|---|---|---|
| A `CHECK` constraint allowed a denial without a reason (NULL makes the expression NULL, which passes) | Raw-SQL constraint test | Wrapped in `coalesce` |
| Enum columns loaded as plain strings, breaking status logic | Integration tests | Corrected the column mapping |
| An audit row was inserted before the request row it references | Foreign-key violation in tests | Explicit flush, later a savepoint |
| Two requests in a queue-ordering test had identical timestamps under a pinned clock | Intermittent test failure | Advance the test clock between requests |
| After a refactor, the audit trail omitted the admin's own view event in the same transaction | Existing test | Flush before reading |
| `id > last_seen` polling could skip notifications committed out of order | Design review focused on ordering guarantees | Commit-ordered cursor; a new test fails against the old query |
| `hide_parameters` alone didn't keep request data out of logs, because PostgreSQL's error messages can quote values | New input-safety test | Log database errors without the server message |

**Decisions made by the author:** the interpretations in [§16](#16-assumptions-and-decisions), review of every change before commit, and what is included in the repository.
