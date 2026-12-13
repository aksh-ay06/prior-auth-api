# Designing a Prior Authorization API: from business requirements to a system that fails safely

*A system design write-up of the service in this repository: what it does, why it's shaped this way, every assumption made along the way, and how it behaves when things go wrong.*

**Stack:** Python 3.13 · FastAPI · SQLAlchemy 2 · Alembic · PostgreSQL 17 · Docker Compose · AWS (ECS Fargate, RDS, ALB)
**Original brief:** [rgavrilov5/prior-auth-api-challenge](https://github.com/rgavrilov5/prior-auth-api-challenge)

---

## Contents

- [Quick start](#quick-start)
- [Running on AWS](#running-on-aws)
- [1. The problem](#1-the-problem)
- [2. From requirements to design drivers](#2-from-requirements-to-design-drivers)
- [3. Architecture at a glance](#3-architecture-at-a-glance)
- [4. The data model](#4-the-data-model)
- [5. The request lifecycle](#5-the-request-lifecycle)
- [6. Submitting: telling offices exactly what to fix](#6-submitting-telling-offices-exactly-what-to-fix)
- [7. Reviewing: ownership, conflicts of interest, final decisions](#7-reviewing-ownership-conflicts-of-interest-final-decisions)
- [8. Who sees what](#8-who-sees-what)
- [9. Compliance: making "who approved this?" always answerable](#9-compliance-making-who-approved-this-always-answerable)
- [10. Support: "my submission didn't go through"](#10-support-my-submission-didnt-go-through)
- [11. Building for partners who only have the docs](#11-building-for-partners-who-only-have-the-docs)
- [12. Notifications, and the bug that was hiding in `id > last_seen`](#12-notifications-and-the-bug-that-was-hiding-in-id--last_seen)
- [13. Designing for failure](#13-designing-for-failure)
- [14. Code organization](#14-code-organization)
- [15. Testing strategy](#15-testing-strategy)
- [16. Every assumption and decision, in one place](#16-every-assumption-and-decision-in-one-place)
- [17. Trade-offs and what comes next](#17-trade-offs-and-what-comes-next)
- [18. How AI was used](#18-how-ai-was-used)

---

## Quick start

```bash
docker compose up --build
```

This starts Postgres, runs a one-shot `migrate` job (schema migrations + synthetic seed data), then starts the API once that job succeeds.

- API: http://localhost:8000
- Interactive API docs: http://localhost:8000/docs (spec at `/openapi.json`)
- Liveness `/healthz`, readiness `/readyz`

**Tokens.** The identity service is faked. In local compose, `GET /dev/tokens` returns a bearer token for every seeded user (this route only exists when `ENABLE_DEV_TOKENS=true`).

| Seeded user | Role | Why they exist |
|---|---|---|
| Portland Family Medicine front desk | `provider_office` | Maine practice (`America/New_York`). Patients: Alex `M100001`, Sam `M100003` |
| Honolulu Orthopedic Group office | `provider_office` | Hawaii practice (`Pacific/Honolulu`). Patients: Jordan `M100002`, Sam |
| Lakeshore Imaging integration | `provider_office` | Chicago. Patient: Casey `M100004`. Stands in for a partner system |
| Alex Rivera, Jordan Lee | `member` | Patients |
| Riley Chen, RN | `reviewer` | Doesn't see patients, so never conflicted |
| Dr. Morgan Kealoha | `reviewer` | Also practices in Honolulu, so never gets Jordan's or Sam's requests |
| Pat Quinn | `admin` | Operations |

Sam's coverage has lapsed, which is useful for seeing a coverage rejection.

**Tests** run against a real Postgres, because the constraints and triggers are part of what's tested:

```bash
docker compose --profile test run --rm tests
```

### A two-minute walkthrough

```bash
TOKENS=$(curl -s localhost:8000/dev/tokens)
tok() { echo "$TOKENS" | python -c "import sys,json; print(next(u['token'] for u in json.load(sys.stdin) if u['display_name'].startswith('$1')))"; }
OFFICE=$(tok Portland); NURSE=$(tok Riley); ADMIN=$(tok Pat); ALEX=$(tok Alex)

# 1. A submission with mistakes: every problem comes back at once, each with the field to fix.
curl -s -X POST localhost:8000/v1/provider/prior-auth-requests \
  -H "Authorization: Bearer $OFFICE" -H "Content-Type: application/json" \
  -d '{"member_number":"M100001","diagnosis_code":"M17.11","date_of_service":"2020-01-01",
       "service_lines":[{"code":"27447","units":45}]}'

# 2. A corrected submission, safe to retry thanks to the Idempotency-Key.
curl -s -X POST localhost:8000/v1/provider/prior-auth-requests \
  -H "Authorization: Bearer $OFFICE" -H "Content-Type: application/json" -H "Idempotency-Key: demo-1" \
  -d '{"member_number":"M100001","diagnosis_code":"M17.11","date_of_service":"2027-01-15",
       "service_lines":[{"code":"27447","units":1},{"code":"E0601","units":1}],
       "clinical_note":"Synthetic note: failed conservative therapy."}'

# 3. A reviewer takes the oldest request, then decides each procedure (ids come from the response).
curl -s -X POST localhost:8000/v1/reviewer/queue/claim-next -H "Authorization: Bearer $NURSE"
curl -s -X POST localhost:8000/v1/reviewer/prior-auth-requests/<id>/decision \
  -H "Authorization: Bearer $NURSE" -H "Content-Type: application/json" \
  -d '{"decisions":[{"service_line_id":"<line 1>","outcome":"approved"},
                    {"service_line_id":"<line 2>","outcome":"denied","denial_reason":"Criteria not met"}]}'

# 4. The office is notified; the member sees outcomes only; the admin sees every step.
curl -s localhost:8000/v1/provider/notifications -H "Authorization: Bearer $OFFICE"
curl -s localhost:8000/v1/member/prior-auth-requests -H "Authorization: Bearer $ALEX"
curl -s localhost:8000/v1/admin/prior-auth-requests/<id>/audit-trail -H "Authorization: Bearer $ADMIN"
```

---

## Running on AWS

`deploy/aws/` runs the same container on **ECS Fargate** behind an **Application Load Balancer**, with **RDS for PostgreSQL 17**. The whole environment is one CloudFormation template (`stack.yaml`) plus a script (`deploy.sh`) that does the steps in the right order.

```bash
# Needs the AWS CLI v2 (configured credentials), Docker and git.
STACK_NAME=prior-auth AWS_REGION=us-east-1 deploy/aws/deploy.sh

# A demo stack over synthetic data, with GET /dev/tokens enabled and access limited to your IP:
deploy/aws/deploy.sh EnableDevTokens=true AllowedIngressCidr=203.0.113.7/32
```

The script prints the API URL at the end. The first deploy takes about 15 minutes, mostly waiting for RDS.

```mermaid
flowchart LR
    U[Clients] -->|"HTTP, or HTTPS with CertificateArn"| ALB["ALB (public subnets)<br/>health check: /readyz"]
    ALB --> T1["API task (Fargate)"] & T2["API task (Fargate)"]
    MIG["migrate task (one-shot, per deploy)"] --> RDS
    T1 & T2 -->|"TLS (sslmode=require)"| RDS[("RDS PostgreSQL 17<br/>private subnets, encrypted")]
    SM[Secrets Manager<br/>DB credentials · JWT key] -.injected at task start.-> T1 & T2 & MIG
    T1 & T2 & MIG -.JSON logs.-> CW[CloudWatch Logs]
```

**What `deploy.sh` does, in order:**

1. Builds the `runtime` image for `linux/amd64` (so it also works from an ARM laptop), tags it with the git commit and pushes it to ECR. The repository is created on first use.
2. Moves **only the migrate task** to the new image. On the very first deploy it creates the stack with 0 API tasks, because the schema doesn't exist yet.
3. Runs migrations and the seed as a one-shot ECS task (`aws ecs run-task`) and **stops the deploy if that task fails**.
4. Moves the API service to the new image. CloudFormation waits until the service is stable, and the ECS deployment circuit breaker rolls back if new tasks never pass `/readyz`.

New code therefore never runs against an old schema. This is the same "migrate job, then replicas" order as in compose (§13).

**How the design maps onto AWS:**

| Concern | Locally (compose) | On AWS |
|---|---|---|
| Database connection | `DATABASE_URL` | `DB_HOST`/`DB_PORT`/`DB_NAME` from the stack; `DB_USERNAME`/`DB_PASSWORD` injected from the **RDS-managed secret**. Built into a URL by the app, so generated passwords with `@ : / # %` need no escaping |
| TLS to the database | off | `DB_SSLMODE=require` (RDS for PostgreSQL 17 rejects unencrypted connections) |
| JWT signing key | dev default | Generated in Secrets Manager, injected as `JWT_SECRET` |
| Liveness (`/healthz`) | — | ECS container health check: a database outage doesn't trigger a restart loop |
| Readiness (`/readyz`) | compose healthcheck | ALB target group health check: traffic only goes to tasks that can reach the database |
| Graceful shutdown | 20 s drain, 25 s grace | 20 s drain, `stopTimeout` 25 s, ALB deregistration delay 30 s |
| TLS termination | — | At the ALB; uvicorn trusts `X-Forwarded-Proto`, so redirects stay on `https` |
| Logs | stdout | stdout → CloudWatch Logs (`/ecs/<stack>`), already one JSON object per line |
| Network exposure | port 8000 | Only the ALB is public. Tasks accept traffic only from the ALB; the database only from the tasks |

**Parameters worth knowing:** `CertificateArn` (an ACM certificate turns on HTTPS and redirects HTTP to it), `ApiDesiredCount` (default 2), `DbInstanceClass` (default `db.t4g.micro`), `DbMultiAz`, `DbDeletionProtection`, `SeedDemoData` (set to `false` to skip the synthetic users), `EnableDevTokens` (default `false`; only for a stack with synthetic data).

**Cost and teardown.** The NAT gateway, ALB and RDS instance are billed hourly whether or not anyone calls the API. `aws cloudformation delete-stack --stack-name prior-auth` removes everything. The database is snapshotted first (`DeletionPolicy: Snapshot`), and the ECR repository is kept; delete both by hand if you don't need them.

**Verified without deploying.** The template passes `cfn-lint`. The production image was run the way ECS runs it: against PostgreSQL 17 that accepts **only TLS connections** (as RDS does), with a password full of URL-special characters, configured through the `DB_*` variables. The migrate task succeeded and was idempotent on a second run. The API served submissions and claims. `/readyz` returned 503 while the database was down and recovered without a restart, while `/healthz` stayed 200. Redirects behind a TLS-terminating proxy kept `https`. The test suite passes in the `test` image.

**Not covered by this stack**, as listed in §17: autoscaling, WAF and rate limiting, a NAT gateway per AZ or VPC endpoints, and alarms.

---

## 1. The problem

Before a patient can have certain procedures, their doctor's office must ask the health plan for approval: a **prior authorization**. Four groups touch each request:

- **Provider offices** submit requests for their patients, some by hand and some from their own systems.
- **Reviewers** (nurses and physicians) pick requests up from a queue and approve or deny each procedure.
- **Members** (patients) follow their requests.
- **Operations admins** keep the work moving and answer to auditors.

The brief came "straight from the business", with the usual mix of hard rules ("a reviewer must never review a patient they treat"), soft rules ("more than 30 units is *almost always* a typo"), war stories ("an audit found a request marked approved with no record of who approved it") and constraints that only show up at the edges ("from Maine to Hawaii").

The tech lead added two lines that shaped everything else:

> *We'll be living with this code for years, and the UM team changes its mind often.*
> *If something is unclear or seems to contradict something else, make a call and write it down.*

This document is that write-down.

---

## 2. From requirements to design drivers

I read each requirement as a **design driver**: something that should leave a visible mark on the architecture. A requirement the code could quietly forget gets a mechanism instead of a convention.

| The business said | What that demands of the system | Mechanism |
|---|---|---|
| "Each group has its own roadmap… auditors are next" | Change one audience without touching others | One router + one set of response schemas **per audience** (§3, §8) |
| "The UM team changes its mind often" | Rules editable in one place, testable in milliseconds | Business rules are **pure functions** in `app/domain/` (§6) |
| "Tell them exactly what to fix" | Report every problem, with a field path and a stable code | Collect-all validation + one error envelope (§6, §11) |
| "From Maine to Hawaii" | "Today" depends on where the office is | Practice-local dates via IANA time zones (§6) |
| "Once picked up, it's theirs" | No double claims, even under concurrency | Row locks + `FOR UPDATE SKIP LOCKED` (§7) |
| "Never review a patient they treat" | Enforced on every path a request can reach a reviewer | A single conflict rule reused by queue, claim, reassign and decide (§7) |
| "Decisions are final" | Immutable after decision, whatever the code path | Database triggers (§7, §9) |
| "Members must never see notes or reasoning" | Leaks must be structurally impossible | Member schemas **lack those fields entirely** (§8) |
| "Show every step: who did what, and when" | Audit can't drift from reality | Audit written in the **same transaction** as the change; append-only (§9) |
| "Approved with no record of who approved it… cannot happen again" | Survive application bugs too | `CHECK` constraints in Postgres (§9) |
| "HIPAA-covered entity" | Minimum necessary access, access logging, no PHI in logs | Scoped reads, view auditing, ID-only logs (§8, §9, §13) |
| "My submission didn't go through" | Trace any attempt, including malformed ones | Correlation IDs + a log of every submission attempt (§10) |
| "Partners build from our documentation alone" | A predictable, retry-safe contract | OpenAPI, stable error codes, idempotency keys, `/v1` (§11) |
| Wishlist: notifications, reviewer workload | Reliable events; cheap aggregates | Transactional outbox; workload query (§12) |

---

## 3. Architecture at a glance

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

The layers, top to bottom:

- **Middleware** handles cross-cutting concerns that must apply to *every* request, including ones that crash.
- **Routers** are thin and audience-specific. Each owns its request/response schemas.
- **Services** are the use cases (submit, claim, decide, reassign, read). They stage changes on a database session but never commit.
- **Domain** holds the business rules as plain functions over plain data, with no I/O.
- **PostgreSQL** is the system of record *and* the last line of defence for invariants.

**Transactions are opened, and committed, by the endpoint.** Each request gets one session, shared by the endpoint and every service it uses, and that session is created with `autobegin=False`: it refuses to touch the database until code opens a transaction explicitly. So every endpoint reads like this:

```python
with session.begin():           # BEGIN
    pa_request = reviews.decide(reviewer, request_id, decisions)
    out = ReviewerRequestOut.of(pa_request)
                                # COMMIT here (ROLLBACK if anything raised)
return out                      # the response only exists after the commit succeeded
```

Services only stage changes, so a state change, its audit event and its notification commit **together or not at all**. Nothing commits implicitly: no dependency teardown, no commit hidden in a service, and anything not inside the block can't reach the database at all. Where an endpoint needs a second transaction (recording a rejected submission after the first one rolled back, §10), it's a second `with session.begin():`, in plain sight.

**Deployment.**

```mermaid
flowchart LR
    DB[(Postgres)] --> MIG["migrate job (one-shot)<br/>alembic upgrade + seed"]
    MIG -- "completed successfully" --> API1[API replica]
    MIG -- "completed successfully" --> API2[API replica …]
    LB[Load balancer] -- "routes only to /readyz = 200" --> API1 & API2
```

The API process holds no state between requests, so scaling out is adding replicas. Schema changes run **once per deploy** in a dedicated job, not inside every replica's startup (see §13).

---

## 4. The data model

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

**Reference data** (practices, members, coverage, patient–practice links, clinicians and their affiliations, users) is seeded. The brief said no management endpoints were needed.

**Core tables:**

- `prior_auth_requests`: one per submission. It holds the member, the practice, the diagnosis, the date of service, the optional clinical note, the workflow status, who is assigned, and who decided and when.
- `service_lines`: one per procedure (CPT/HCPCS code + units), each with **its own** outcome, denial reason, decider and timestamp. Decisions are per procedure, so attribution is per procedure too.

**Operational tables:**

- `audit_events` is append-only history.
- `submission_attempts` is the support desk's log.
- `notifications` is the transactional outbox.

**Schema decisions worth calling out:**

- **Status columns are `text` + `CHECK`, not Postgres enums.** Adding a value is a constraint swap, not an `ALTER TYPE`, which matters when "the UM team changes its mind often".
- **Each `users` row carries exactly the link its role needs,** enforced by constraints: a member user must reference a member, an office user a practice, and only reviewers may reference a clinician.
- **Partial indexes match the hot queries:** the queue (`WHERE status = 'pending_review'`, ordered by `submitted_at`) and open work per reviewer (`WHERE status = 'in_review'`).
- **The schema is written twice on purpose.** The SQL in the migrations is where constraints and triggers are easiest to read; the ORM mappings are what the code uses. A test (`test_schema_sync.py`) fails if they drift apart.

---

## 5. The request lifecycle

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

The database enforces the shape of each state, not just its name:

- `pending_review` ⇒ nobody assigned (`queue_has_no_owner`)
- `in_review` ⇒ exactly one reviewer assigned (`review_has_owner`)
- decided ⇒ `decided_by_user_id` and `decided_at` present (`decision_is_attributed`)
- decided ⇒ **no further UPDATE or DELETE** (trigger `prior_auth_requests_decisions_final`)

---

## 6. Submitting: telling offices exactly what to fix

> *"Offices complain constantly that when we reject a submission, they can't tell why."*

### Collect every problem, not just the first

Validation runs **every** rule and returns **all** failures in one response. Each failure carries a JSON path to the offending field, a stable machine-readable `code`, and a plain-English instruction:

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

Validation happens in two layers that produce the **same** envelope:

1. **Shape** (Pydantic): types, required fields, lengths. Unknown fields are rejected (`extra="forbid"`), so a misspelled `unit` is reported instead of silently ignored. Pydantic's developer-facing messages are rewritten into plain instructions.
2. **Business rules** (`app/domain/submission_rules.py`): pure functions that take a draft, the practice's local date and the facts about the member, and return a normalized submission or raise with every error.

The second layer can't run on a malformed body, so shape errors are reported first. That's the one case where an office might need two attempts.

### Rules and the calls behind them

| Rule | Decision | Why |
|---|---|---|
| **Date of service not in the past** | "Today" is the **submitting practice's local date** (IANA zone stored per practice). Same-day procedures are accepted. | At 9 pm in Honolulu it's already tomorrow in Maine. A Honolulu office shouldn't be told its same-day procedure "already happened". A procedure later today hasn't happened yet. |
| **Not more than a year out** | Up to the same calendar date next year, inclusive. Feb 29 maps to Feb 28. Driven by `MAX_YEARS_AHEAD`. | The plainest reading of "a year"; leap days need a defined answer. |
| **Active coverage** | Some coverage period contains the date of service (end date inclusive, NULL = open-ended). Only checked when the date itself is valid. | Avoids a second, misleading error on a date that's already wrong. |
| **Patient linked to the practice** | Unknown member and "not linked to *your* practice" return the **same** error. | Otherwise offices could probe who is enrolled with us. |
| **> 30 units "almost always a typo"** | Rejected **unless** the line sets `confirm_high_units: true`; above 999 always rejected. | "Almost always" means sometimes legitimate (drugs, supplies). A hard cap blocks valid care; a warning nobody reads catches nothing. A confirmation flag catches typos and costs a deliberate submission one field. |
| **Codes** | CPT (5 characters, including Category II/III/PLA), HCPCS Level II (letter A–V + 4 digits), ICD-10-CM shape. Codes are normalized (`m1711` → `M17.11`). | Existence checks need licensed, periodically updated code sets. `domain/codes.py` is the one place to plug them in. |
| **Shape of a request** | One diagnosis per request; 1–20 procedures; each code at most once ("list it once and put the total in units"). | One diagnosis matches the brief. Duplicate lines are almost certainly a mistake and make per-line decisions ambiguous. |
| **Clinical note** | Optional text, up to 20,000 characters. | "Attach a note" read as text. Files need object storage, malware scanning and content-type policy, which is out of scope. |

### Idempotent submission

Partner systems retry: on timeouts, on 503s, after crashes. Without protection, a retry after an *ambiguous* failure (the commit succeeded but the response was lost) creates a duplicate request, and a reviewer decides the same thing twice.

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

- Keys are **scoped per practice**, so two partners can't collide.
- A fingerprint of the normalized body stops a key from being reused for a different request.
- The `(practice_id, idempotency_key)` unique index is what actually guarantees one request per key. Application logic only decides what to say about it.

### Duplicate requests, with or without a key

The key is optional, so it can't be the only guard. A member can have **one request per procedure and date of service**, whatever that request's status:

- **Open** (queued or in review): the office should follow the existing request. A second one would split the reviewer's work and could produce two different answers.
- **Decided:** decisions are final. A denial is challenged through an appeal, not by resubmitting until a different reviewer approves it.
- A genuinely separate episode of care has a different date of service, and is accepted.

The check spans practices (two practices requesting the same procedure for the same patient on the same day is the classic duplicate). The error names the existing request only if it belongs to the submitting practice; otherwise it says "submitted by another practice" and discloses nothing else. The answer is `409 duplicate_request`, with one `details` entry per duplicated procedure.

Two identical submissions arriving at the same moment must not both pass the check, so the service takes a `FOR NO KEY UPDATE` lock on the member row first. That serializes submissions *for one member* only, and doesn't block the foreign-key checks of other inserts. After the lock, it looks the idempotency key up again: a concurrent retry with the same key may have committed while it waited, and that is a replay, not a duplicate.

---

## 7. Reviewing: ownership, conflicts of interest, final decisions

### Claiming without double-claiming

> *"Once a reviewer picks one up, it's theirs until they decide it or an admin hands it to someone else."*

- **Claim a specific request:** lock the row (`SELECT … FOR UPDATE`), check it's still `pending_review`, assign it. Claiming one you already own is a no-op, so retries are safe.
- **Claim the next one:** take the oldest eligible row with `FOR UPDATE SKIP LOCKED`. Many reviewers can pull concurrently without blocking on, or double-claiming, the same row. A test runs 8 concurrent workers against 5 requests and checks each request is handed out exactly once.

### Conflict of interest

> *"A reviewer must never review a request for a patient they treat."*

There's no record of *who treats whom*, only patient–practice links and the practices each clinician works at. I took the **conservative** reading: a reviewer is conflicted if they work at **any** practice the patient is linked to, not only the one that submitted.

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

It's one SQL condition, used both as a **filter** (the queue never shows conflicted requests) and as a **check** (claim, admin reassignment, and **again at decision time**, in case affiliations changed after the claim). Every path a request can take to a reviewer goes through it.

### Decisions

- The reviewer submits outcomes for **every** procedure in one call. Missing, unknown or duplicated lines are reported together.
- Every denial needs a non-blank reason; approvals may not carry one.
- The request status is derived from the lines: all approved → `approved`, all denied → `denied`, otherwise `partially_approved`.
- Each line records its own decider and timestamp, as does the request.
- **Coverage is checked again at decision time.** It was valid at submission, but it can end while the request waits in the queue. If the date of service is no longer covered, approvals are refused with `409 coverage_ended` (one `details` entry per approved line). Denying is still allowed, so the reviewer can close the request with the reason. Whether the business would rather hold such requests, or route them to eligibility first, is a question for the UM team (§16).
- **Final means final:** triggers reject any later UPDATE or DELETE of a decided request or line. Appeals are a separate process.

### Admin hand-offs

`PUT /v1/admin/prior-auth-requests/{id}/assignment` takes a reviewer ID (reassign, with the conflict check) or `null`. `null` returns the request to the queue, for example when the reviewer is out sick. That second option isn't in the brief, but "admins keep the work moving" seemed to cover it.

**Two admins, one request.** Admins act on what they saw on screen. If two of them load the same request and each reassigns it, the second must not silently overwrite the first. So requests carry a `version`, which the ORM increments on every UPDATE (claims, decisions and reassignments alike). The admin view returns it in the body and as an `ETag`, and the assignment call **requires** it back as `If-Match`:

| Situation | Answer |
|---|---|
| `If-Match` matches the current version | 200, with the new `ETag` |
| The request changed since it was loaded (another admin, or a reviewer's claim) | `412 stale_version`: reload, check, retry if still needed |
| No `If-Match` | `428 precondition_required` |

The row lock still serializes the two writes; the version tells the second admin that their view was out of date.

---

## 8. Who sees what

**Row-level scope** lives in one function, `visible_requests(principal)`, which every read goes through:

| Role | Sees |
|---|---|
| Member | Their own requests |
| Provider office | Requests from **their practice** (not just their own login) |
| Reviewer | Queue items they may claim, plus requests assigned to or decided by them |
| Admin | Everything |

A request outside your scope returns **404, not 403**. The API never confirms that a request, and therefore someone's care, exists.

**Field-level scope** is structural. Each audience has its own response schemas, and the member schema simply **doesn't have** fields for clinical notes, diagnosis, denial reasons or reviewers. A serialization mistake can't leak a field that isn't there. Members also see `pending` instead of the internal `pending_review` / `in_review` distinction.

**The judgment call: denial reasons.** "Any denial needs a reason" and "members must never see reviewer reasoning" pull against each other. The resolution:

- The reason is shown to the **office**, which needs it to fix, resubmit or appeal.
- It is **not** shown to members through this API.
- *Flag for compliance:* members are normally owed written denial notices with reasons. I assumed those go out through a separate letters process.

Adding auditors means: a new role, an `api/auditor.py` with its own schemas, and one new `case` in `visible_requests`. Nothing else changes.

---

## 9. Compliance: making "who approved this?" always answerable

> *"Last year an audit found a request marked 'approved' with no record of who approved it. That cannot happen again."*

"Cannot happen again" is a claim about **every** code path, including future ones written by people who haven't read this document. So the guarantee is in the database, not just the application:

```sql
CONSTRAINT decision_is_attributed CHECK (
    (status IN ('approved', 'denied', 'partially_approved'))
    = (decided_by_user_id IS NOT NULL AND decided_at IS NOT NULL)),

CONSTRAINT line_decision_is_attributed CHECK (
    (outcome IS NULL) = (decided_by_user_id IS NULL AND decided_at IS NULL)),

CONSTRAINT denial_has_reason CHECK (
    outcome IS DISTINCT FROM 'denied' OR coalesce(length(btrim(denial_reason)), 0) > 0)
```

(The `coalesce` matters. Without it, a NULL reason makes the expression NULL, and a CHECK treats NULL as *passing*. A test that bypasses the application with raw SQL caught exactly that.)

**The audit trail:**

- Every state change (submitted, claimed, reassigned, returned to queue, decided) writes an `audit_events` row **in the same transaction**, so a change and its record commit together or not at all.
- Each event records actor, role, action, timestamp, correlation ID and details.
- The table is **append-only**: a trigger rejects UPDATE and DELETE.
- `GET /v1/admin/prior-auth-requests/{id}/audit-trail` returns the complete history with actor names.

**HIPAA:**

- **Access logging:** opening a request writes a `request.viewed` event, since you must be able to say who looked at a patient's information. Reading an audit trail is itself logged as a view.
- **Minimum necessary:** scoped reads and per-audience schemas (§8).
- **No PHI in logs or support records:** logs carry IDs, route templates and status codes only. Submission attempts store the errors we returned, never the submitted body. Two things keep request data out of error logs too:
  - **Bad input never reaches the database.** Every free-text field (and the idempotency key and search filters) rejects control characters and lone surrogates up front with `422 control_character` naming the field. A NUL in a clinical note used to pass validation, fail in the database driver, and come back as a 500.
  - **Database errors are logged without data.** The engine runs with `hide_parameters=True`, so bound values never appear in SQLAlchemy's exception text. PostgreSQL's own message can still quote a bad value (`invalid input syntax for type integer: "…"`), so the last-resort handler logs a database error as its class, SQLSTATE, SQL (with placeholders) and stack frames, never its message.

---

## 10. Support: "my submission didn't go through"

When an office calls, support needs to know what happened **without asking them to resend patient data**.

1. **Every response carries `X-Correlation-ID`**, also included in every error body. Partners can send their own so both sides search for the same value.
2. **Every call to the submission endpoint is logged** in `submission_attempts` (accepted, rejected or idempotent replay): who, when, practice, idempotency key, HTTP status, and the exact errors returned.
3. That includes requests rejected **before the endpoint runs** (malformed JSON, missing fields). A custom route class, `LogsSchemaRejections`, catches the validation failure, logs it, and re-raises. It runs outside dependency injection, so it opens its own session, then records the rejection through the same function the endpoint uses.
4. Support searches with `GET /v1/admin/submission-attempts?correlation_id=…`, or by practice and time window.

Logging a rejection uses a second transaction, opened by the endpoint after the submission's transaction has rolled back (`_record_rejected_attempt` in `api/provider.py`); the service itself never commits. It's also **best effort**: if that write fails, the office still gets its 422 or 409. The bookkeeping must never replace the answer (§13).

---

## 11. Building for partners who only have the docs

> *"Their IT teams will build from our documentation alone."*

- **OpenAPI** at `/docs` and `/openapi.json`, with field descriptions, examples, documented error responses and a written overview (authentication, errors, correlation IDs, retries, lifecycle).
- **One error envelope for everything:** validation, auth, conflicts, outages, even unexpected crashes. Clients branch on `error.code` (stable) and show `error.message` (may be reworded).
- **Documented error codes**, each its own class in `app/errors.py`: `validation_failed`, `unauthenticated`, `forbidden`, `not_found`, `not_claimable`, `not_assigned_to_you`, `already_decided`, `reviewer_conflict_of_interest`, `idempotency_key_reused`, `duplicate_request`, `coverage_ended`, `stale_version`, `precondition_required`, `payload_too_large`, `temporarily_unavailable`, `internal_error`.
- **A retry contract:** `503 temporarily_unavailable` + `Retry-After` means "retry with backoff". `Idempotency-Key` makes retrying a submission safe. Without a key, a blind retry of a submission that did commit gets `409 duplicate_request` naming the original, so it still can't create a second request.
- **Optimistic concurrency where people race:** admin reassignment takes `If-Match` with the request's `ETag` (§7).
- **Versioned paths** (`/v1`), so breaking changes go to `/v2` while `/v1` keeps working.

---

## 12. Notifications, and the bug that was hiding in `id > last_seen`

> *Wishlist: "Offices would love to be notified when a decision is made."*

### The outbox

Writing a decision and *then* calling the office's webhook has two failure modes: the call fails after the commit (notification lost), or the commit fails after the call (notification for a decision that never happened). Instead, the decision writes a `notifications` row **in the same transaction** (the *transactional outbox* pattern). The event exists if and only if the decision committed. Offices poll the outbox today; a webhook relay could drain the same table later without touching the decision code.

### The subtle part

The first version polled with `WHERE id > :last_seen`. It looks obviously correct, and it can **lose events**:

```text
  Txn A: INSERT notification → gets id 5 ──────────────────────── COMMIT
  Txn B:          INSERT notification → gets id 6 ── COMMIT
  Poller:                                   reads id 6, saves cursor = 6
  Poller (later):                                                          id > 6 … id 5 is never seen
```

Sequence values are handed out in **insert** order, but rows become visible in **commit** order. A poller can move its cursor past a row that hasn't committed yet.

**The fix (migration `0002`):** each notification records the ID of the transaction that wrote it (`xid8`). Pollers only read rows from transactions older than the oldest transaction still running, and order by `(txid, id)`:

```python
commit_horizon = func.pg_snapshot_xmin(func.pg_current_snapshot())
select(Notification).where(
    Notification.practice_id == practice_id,
    Notification.txid < commit_horizon,                         # only finished transactions
    tuple_(Notification.txid, Notification.id) > after_cursor,  # resume after the cursor
).order_by(Notification.txid, Notification.id)
```

Any transaction that could still commit has a txid at or above the horizon, so it can only ever appear **after** a client's cursor, never behind it.

- **Cursor:** an opaque `next_cursor`. Delivery is **at least once**: process the page, then store the cursor, so a crash replays notifications rather than losing them.
- **Trade-off:** a long-running transaction delays delivery until it ends. It never causes loss, and the idle-in-transaction timeout bounds the delay.
- **Test:** `test_events_committed_out_of_order_are_never_skipped` reproduces the interleaving with two real transactions. Against the old query it fails (`[2] == [1, 2]`: event 1 lost); with the fix it passes.

### Reviewer workload

`GET /v1/admin/reviewer-workload` returns every reviewer, including those with nothing open, with their open request count and oldest open assignment. It's one aggregate query, served by the partial index on `in_review`.

---

## 13. Designing for failure

**Steady-state hypothesis:** offices can submit and track requests, reviewers can drain the queue, decisions reach offices exactly as recorded, and every response carries a correlation ID. Each failure below was injected deliberately (`tests/test_resilience.py`, plus a live drill) to check the blast radius stays as designed.

### Every wait has a budget

An unbounded wait is how a slow dependency becomes an outage: each stuck request holds a worker thread until there are none left.

| Budget | Value | Protects against |
|---|---|---|
| Connect timeout | 3 s | Unreachable database host |
| `statement_timeout` | 5 s | Runaway query |
| `lock_timeout` | 2 s | Contended row (claim vs. reassign vs. decide) |
| `idle_in_transaction_session_timeout` | 15 s | A crashed request holding locks |
| Pool size / overflow / wait | 10 / 10 / 5 s | Pool exhaustion: sized below the 40 worker threads, so excess load is shed, not queued |

All are environment-configurable (`app/config.py`).

### A single, honest failure contract

Postgres reports every transient condition (connection lost, lock timeout, statement cancelled, serialization failure, deadlock, shutdown) as an `OperationalError`. One handler maps all of them, plus pool timeouts, to:

```http
HTTP/1.1 503 Service Unavailable
Retry-After: 2
X-Correlation-ID: …

{"error": {"code": "temporarily_unavailable", "message": "…Retry shortly.", "correlation_id": "…", "details": []}}
```

Other database errors are bugs and stay 500s. A last-resort handler turns *any* unexpected exception into the same envelope, still with the correlation ID, so even a crash is traceable. Bad input is not a bug: it's rejected with a 422 before it gets near the database (§9).

### Liveness is not readiness

- **`/healthz` (liveness)** checks only that the process is up. Restarting the API can't fix a database outage, and failing liveness would only add a restart loop.
- **`/readyz` (readiness)** checks the database. While it returns 503, the load balancer (and the compose healthcheck) stops routing traffic to that replica.

### Results of the fault injection

| Fault injected | Expected behaviour | Verified by |
|---|---|---|
| Database unreachable | `/healthz` 200, `/readyz` 503, API → 503 + `Retry-After` in the standard envelope | 3 tests + a live drill (stopping Postgres under compose; it recovered without a restart) |
| Row lock held by another transaction | Claim fails fast with 503, then succeeds once the lock is released | 2 tests |
| Support log write fails | The office still gets its 422 | 1 test |
| Unexpected exception | 500 in the standard envelope, with the correlation ID | 1 test |
| 1 MB+ body | 413 before the body is read | 1 test |
| Out-of-order commits in the outbox | No notification skipped | 1 test (fails against the old query) |
| Growing list size | Constant number of SQL statements per page (no N+1) | 1 test |
| Concurrent seeders | Seeded exactly once | 1 test |
| Concurrent claimers / concurrent idempotent retries | One owner per request / one request per key | 2 tests |

### Safe deploys

- Migrations and seeding run in a **one-shot `migrate` job** before any API replica starts, not in every replica's startup, where they would race.
- As defence in depth, migrations hold a Postgres **advisory lock** and seeding takes a transaction-scoped one, so concurrent runs take turns.
- `pool_pre_ping` discards connections the database closed (restart or failover).
- Uvicorn gets 20 s to finish in-flight requests on `SIGTERM`, within compose's 25 s grace period.

### Observability

One JSON log line per request: correlation ID, method, **route template** (e.g. `/v1/reviewer/prior-auth-requests/{request_id}`), status and duration. No bodies, no query values, no PHI. Uvicorn's raw access log is off for the same reason.

```json
{"time": "2026-11-25T01:12:15+0000", "level": "INFO", "logger": "app.requests", "message": "request",
 "correlation_id": "demo-123", "method": "GET", "route": "/v1/provider/prior-auth-requests",
 "status": 401, "duration_ms": 2.1}
```

---

## 14. Code organization

```text
app/
  api/                  Thin HTTP layer, one module per audience
    provider.py         submission (with LogsSchemaRejections), lists, notifications
    member.py           outcome-only views
    reviewer.py         queue, claim, decide
    admin.py            search, audit trail, reassignment, support, workload
    dependencies.py     wiring: builds services from the request's session and clock
    common.py           shared base models, safe text types, OpenAPI error docs
    dev.py              fake identity service (dev only)
  domain/               Pure business rules, no I/O
    submission_rules.py every submission rule; the file the UM team's changes land in
    codes.py            CPT / HCPCS / ICD-10 format checks and normalization
  services/             Use cases; stage changes, never commit
    submissions.py      SubmissionService (validate → build → insert → audit, or replay)
    review.py           ReviewService (claim, claim-next, reassign, return, decide)
    conflicts.py        the conflict-of-interest rule
    eligibility.py      the member's coverage periods (submission and decision)
    visibility.py       who can see which requests; RequestReader
    audit.py            AuditTrail
    attempts.py         support log of submission attempts
    notifications.py    outbox + commit-ordered cursor
    oversight.py        admin read models (attempt search, workload)
  auth.py               token → Principal; role guard per router
  db.py                 engine with failure budgets; request session (explicit transactions)
  errors.py             error catalogue + envelope + transient-failure mapping
  middleware.py         correlation ID, JSON request log, size limit, last-resort errors
  models.py             ORM mappings
migrations/             Alembic; schema, constraints and triggers in plain SQL
tests/                  unit, integration and fault-injection tests
```

**Design principles applied throughout:**

- **Dependencies point inward.** The domain imports nothing from the web or database layers, and services don't import FastAPI.
- **Explicit transactions.** Endpoints open and commit them with `with session.begin():`; services only stage changes.
- **Explicit collaborators.** Services receive their session, clock and collaborators through constructors, wired in one place (`api/dependencies.py`). Nothing reaches for globals.
- **An injected clock.** All "now" and "today" logic goes through `Clock`, so tests pin time, including time-zone edge cases.
- **Names say what happens.** `RequestReader.open()` is documented as logging an audit view; a read with a hidden write would not be.
- **Linting** with `ruff` (pycodestyle, pyflakes, isort, bugbear, pyupgrade, naming, simplify).

---

## 15. Testing strategy

**152 tests** in 9 files, run against a real Postgres (the database is where many guarantees live, so mocking it would test the wrong thing).

| Layer | What it covers |
|---|---|
| Domain unit tests (`test_submission_rules.py`) | Every rule and threshold, code formats, leap days. No database; milliseconds. |
| API integration (`test_submission.py`, `test_review.py`, `test_visibility_and_audit.py`, `test_duplicate_requests.py`, `test_concurrent_admin_changes.py`, `test_input_safety.py`) | Each requirement end to end through HTTP: validation messages, time zones, idempotency, duplicates, claiming, conflicts, decisions (including coverage that ended in the queue), stale admin views, control characters, scoping, the audit trail. |
| Database guarantees | Raw SQL that **bypasses the application** to prove the constraints and triggers hold on their own. |
| Concurrency | 8 workers racing `claim-next`; 6 racing idempotent retries; 6 racing identical submissions without a key; two admins reassigning from the same view. |
| Fault injection (`test_resilience.py`) | Outages, lock contention, partial failures, crashes, oversized input, out-of-order commits, N+1, concurrent seeding. |
| Schema drift (`test_schema_sync.py`) | The ORM and the migrated database agree on every column and its nullability. |

Conventions: one behaviour per test, names that read as specifications (`test_unknown_and_unlinked_members_get_the_same_answer`), a fixed clock at a moment chosen so Maine and Hawaii are on different dates, and a clean, re-seeded database per test.

---

## 16. Every assumption and decision, in one place

The brief asked for anything unclear or contradictory to be called out. Here is every interpretation the implementation depends on.

**Submitting**
1. **"Today" is the practice's local date.** Offices span time zones, so a single server date would be wrong for someone.
2. **A same-day date of service is accepted.** A procedure later today hasn't "already happened".
3. **"More than a year out"** means after the same calendar date next year; Feb 29 maps to Feb 28.
4. **More than 30 units needs explicit confirmation,** not a hard cap ("almost always", not "always"); 999 is the absolute limit.
5. **Active coverage** means a coverage period containing the date of service, end date inclusive.
6. **Unknown and unlinked members return the same error,** to avoid revealing enrollment.
7. **Code validation is format-only;** real code sets are out of scope.
8. **One diagnosis per request,** as written; at most 20 procedures; no duplicate codes.
9. **"Attach a clinical note" means a text field;** file attachments are out of scope.
10. **All validation problems are returned at once.** Shape errors come before business-rule errors.

**Reviewing**

11. **Conflict of interest is conservative:** working at *any* practice the patient is linked to counts as treating them. Needs confirmation with the UM team; a real treatment-relationship feed would be more precise.
12. **The conflict check also runs at decision time,** not only at claim.
13. **Claiming your own request again is a no-op,** so retries are safe.
14. **Admins can return a request to the queue,** not only reassign it.
15. **Decisions cover every procedure in one submission;** mixed outcomes produce `partially_approved`.
16. **Denials require a reason; approvals may not carry one.**

**Visibility**

17. **Offices see their practice's requests,** not only ones they personally entered.
18. **Reviewers** (unspecified in the brief) see the queue items they may claim, plus their own cases.
19. **Denial reasons are visible to offices but not to members** through this API; member denial notices are assumed to go through a separate letters process (flagged for compliance).
20. **Members also don't see the diagnosis or anything about reviewers,** and see `pending` rather than internal workflow states.
21. **Out-of-scope requests return 404, not 403.**

**Compliance and operations**

22. **Opening a request is audited as a view;** list endpoints are not logged per row (trade-off to revisit with compliance).
23. **Audit events are kept forever for now;** a retention policy (at least 6 years for HIPAA documentation) is future work.
24. **Support records store errors, not submitted bodies** (PHI minimization).
25. **Identity:** tokens carry user ID and role (faked with HS256 JWTs); the role claim must match our user record.
26. **Notifications are polled, at-least-once, in commit order;** webhooks are future work.
27. **The API is unreleased,** so changing notifications from `after_id` to `cursor` needed no versioning; after release it would.

**Data integrity under retries and concurrency**

28. **One request per member, procedure and date of service,** open or decided, across practices. Resubmitting a denial is not a substitute for an appeal; a new episode of care has a new date. Other practices' requests are counted but not disclosed.
29. **Coverage is re-checked when deciding.** If it ended, approvals are refused and denials allowed. *Question for the business:* should such requests instead be held, or sent to eligibility before a reviewer sees them?
30. **Admin reassignment requires `If-Match`.** Reviewers' claims and decisions don't: ownership and the row lock already make them safe, and they act on their own work rather than on someone else's.
31. **Free text rejects control characters** (tabs and line breaks are allowed in notes and denial reasons). Nothing a person would type is lost; NULs and escape sequences are almost always corrupted input.

---

## 17. Trade-offs and what comes next

| Area | Today | Next step and why it waits |
|---|---|---|
| **Rate limiting** | None in the app; a noisy partner can use up the connection pool. | Enforce per partner at the API gateway or with a shared token bucket. An in-process limiter is wrong once there are several replicas. |
| **Reads that write** | Opening a request writes an audit row, so reads can't go to replicas and read load is also write load. | Stream access events asynchronously (outbox → log pipeline) to free reads for replicas. |
| **Pagination** | Offset-based for request lists: unstable under inserts, slower at depth. | Keyset cursors on `(submitted_at, id)`, as the notification feed already uses. |
| **Data growth** | `audit_events`, `submission_attempts` and `notifications` grow without bound. | Monthly partitions, retention policies, archiving of cold partitions. |
| **Clock skew** | Audit timestamps come from each replica's clock. Ordering within a request is still correct (by id, under the row lock). | NTP-disciplined hosts, or take audit time from the database. |
| **Webhooks** | Offices poll. | A relay draining the outbox with the same commit-ordered cursor: signed payloads, retries with backoff, dead-lettering. |
| **Metrics and alerts** | Structured logs only. | Per-route request rate, error rate and latency; queue depth and age of the oldest pending request (the real UM service-level objective); outbox lag; 503 rate. |
| **Database HA** | Single primary. | Managed Postgres with a synchronous standby. Write paths are idempotent or retry-safe, so failover shows up as a brief burst of retryable 503s. |
| **Identity** | Shared-secret JWTs. | Verify the real identity service's tokens against its published keys (JWKS), with key rotation; only `app/auth.py` changes. |
| **Code sets and attachments** | Format checks; text notes. | Licensed CPT/HCPCS/ICD-10 lookups; object storage with scanning for attachments. |
| **Chaos in production** | Fault injection in tests plus one manual drill. | Scheduled game days: kill the primary, inject latency (e.g. toxiproxy), saturate the pool; verify alerts fire and the 503 contract holds. |

---

## 18. How AI was used

I built this with Claude Code (an AI coding agent) in four directed passes, treating it like a fast pair programmer whose output needs review and tests:

1. **Build.** The first implementation from the brief: schema, services, per-audience API, tests and Docker setup.
2. **Code quality review.** I asked for a review of naming, function size, side effects, duplication, error handling and test design, then for every finding to be fixed. That pass produced the service classes, the unit of work per request, one error class per code, the removal of hidden side effects, and test suites with one behaviour per test.
3. **Systems review.** I asked for an evaluation of data correctness under concurrency and failure, behaviour under injected faults, and deployment and scaling concerns, and for the resulting improvements. That pass produced the commit-ordered outbox, failure budgets, the 503 contract, liveness vs. readiness, safe deploys and the fault-injection suite.
4. **Documentation.** This write-up.

**Where the AI got things wrong, and what caught it:**

- **A database constraint that let a reason-less denial through.** `length(btrim(denial_reason)) > 0` is NULL for a NULL reason, and a CHECK treats NULL as passing. Caught by the raw-SQL test; fixed with `coalesce`.
- **Enum columns loaded as plain strings,** breaking status logic. Caught by the integration tests.
- **An audit row inserted before the request row it references** (the ORM didn't know about the dependency). Caught as a foreign-key violation in tests; fixed with an explicit flush, later a savepoint.
- **A flaky queue-order test.** A pinned clock gave two requests identical timestamps. Fixed by letting the test clock advance.
- **A regression introduced by its own refactor.** After moving commits out of the services, the audit trail missed the admin's own view event in the same transaction. Caught by an existing test; fixed by flushing before reading.
- **The notification outbox was wrong in the first version.** `id > last_seen` looked correct and passed every test. It only surfaced when the design was reviewed specifically for ordering guarantees. The new test fails against the old query and passes against the fix.

**What I kept for myself:** the interpretations in §16, reviewing each change before it was committed, and deciding what goes into the repository.
