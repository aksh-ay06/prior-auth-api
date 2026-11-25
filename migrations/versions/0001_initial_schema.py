"""Initial schema.

Business invariants that must hold no matter which code path writes the row
(e.g. "a decided request always records who decided it") are enforced here as
CHECK constraints, not only in application code.

Revision ID: 0001
Revises:
Create Date: 2026-11-24
"""

from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


UPGRADE_SQL = """
-- Reference data ------------------------------------------------------------------------

CREATE TABLE practices (
    id          uuid PRIMARY KEY,
    name        text NOT NULL,
    npi         text NOT NULL UNIQUE CHECK (npi ~ '^[0-9]{10}$'),
    timezone    text NOT NULL
);

CREATE TABLE members (
    id              uuid PRIMARY KEY,
    member_number   text NOT NULL UNIQUE,
    first_name      text NOT NULL,
    last_name       text NOT NULL,
    date_of_birth   date NOT NULL
);

CREATE TABLE coverages (
    id          uuid PRIMARY KEY,
    member_id   uuid NOT NULL REFERENCES members(id),
    plan_name   text NOT NULL,
    start_date  date NOT NULL,
    end_date    date,
    CHECK (end_date IS NULL OR end_date >= start_date)
);
CREATE INDEX coverages_member_idx ON coverages (member_id);

CREATE TABLE patient_practice_links (
    member_id   uuid NOT NULL REFERENCES members(id),
    practice_id uuid NOT NULL REFERENCES practices(id),
    PRIMARY KEY (member_id, practice_id)
);
CREATE INDEX patient_practice_links_practice_idx ON patient_practice_links (practice_id);

CREATE TABLE clinicians (
    id          uuid PRIMARY KEY,
    npi         text NOT NULL UNIQUE CHECK (npi ~ '^[0-9]{10}$'),
    full_name   text NOT NULL
);

CREATE TABLE clinician_practices (
    clinician_id uuid NOT NULL REFERENCES clinicians(id),
    practice_id  uuid NOT NULL REFERENCES practices(id),
    PRIMARY KEY (clinician_id, practice_id)
);

CREATE TABLE users (
    id              uuid PRIMARY KEY,
    role            text NOT NULL CHECK (role IN ('member', 'provider_office', 'reviewer', 'admin')),
    display_name    text NOT NULL,
    member_id       uuid REFERENCES members(id),
    practice_id     uuid REFERENCES practices(id),
    clinician_id    uuid REFERENCES clinicians(id),
    -- Each role carries exactly the links it needs.
    CHECK ((role = 'member') = (member_id IS NOT NULL)),
    CHECK ((role = 'provider_office') = (practice_id IS NOT NULL)),
    CHECK (clinician_id IS NULL OR role = 'reviewer')
);

-- Prior authorization -------------------------------------------------------------------

CREATE TABLE prior_auth_requests (
    id                      uuid PRIMARY KEY,
    member_id               uuid NOT NULL REFERENCES members(id),
    practice_id             uuid NOT NULL REFERENCES practices(id),
    submitted_by_user_id    uuid NOT NULL REFERENCES users(id),
    submitted_at            timestamptz NOT NULL,
    diagnosis_code          text NOT NULL,
    date_of_service         date NOT NULL,
    clinical_note           text,
    status                  text NOT NULL CHECK (status IN
                                ('pending_review', 'in_review', 'approved', 'denied', 'partially_approved')),
    assigned_reviewer_id    uuid REFERENCES users(id),
    assigned_at             timestamptz,
    decided_by_user_id      uuid REFERENCES users(id),
    decided_at              timestamptz,
    idempotency_key         text,
    payload_fingerprint     text,

    -- In the queue: nobody owns it. In review: exactly one reviewer owns it.
    CONSTRAINT queue_has_no_owner CHECK (
        status <> 'pending_review' OR (assigned_reviewer_id IS NULL AND assigned_at IS NULL)),
    CONSTRAINT review_has_owner CHECK (
        status <> 'in_review' OR (assigned_reviewer_id IS NOT NULL AND assigned_at IS NOT NULL)),
    -- The audit finding: a decided request must say who decided it and when.
    CONSTRAINT decision_is_attributed CHECK (
        (status IN ('approved', 'denied', 'partially_approved'))
        = (decided_by_user_id IS NOT NULL AND decided_at IS NOT NULL)),
    CONSTRAINT idempotency_key_has_fingerprint CHECK (
        (idempotency_key IS NULL) = (payload_fingerprint IS NULL))
);
CREATE INDEX prior_auth_requests_queue_idx ON prior_auth_requests (submitted_at)
    WHERE status = 'pending_review';
CREATE INDEX prior_auth_requests_reviewer_idx ON prior_auth_requests (assigned_reviewer_id)
    WHERE status = 'in_review';
CREATE INDEX prior_auth_requests_practice_idx ON prior_auth_requests (practice_id, submitted_at);
CREATE INDEX prior_auth_requests_member_idx ON prior_auth_requests (member_id, submitted_at);
CREATE UNIQUE INDEX prior_auth_requests_idempotency_idx
    ON prior_auth_requests (practice_id, idempotency_key) WHERE idempotency_key IS NOT NULL;

CREATE TABLE service_lines (
    id                  uuid PRIMARY KEY,
    request_id          uuid NOT NULL REFERENCES prior_auth_requests(id),
    line_number         integer NOT NULL CHECK (line_number >= 1),
    code                text NOT NULL,
    code_system         text NOT NULL CHECK (code_system IN ('CPT', 'HCPCS')),
    units               integer NOT NULL CHECK (units >= 1),
    outcome             text CHECK (outcome IN ('approved', 'denied')),
    denial_reason       text,
    decided_by_user_id  uuid REFERENCES users(id),
    decided_at          timestamptz,
    UNIQUE (request_id, line_number),
    UNIQUE (request_id, code),
    CONSTRAINT line_decision_is_attributed CHECK (
        (outcome IS NULL) = (decided_by_user_id IS NULL AND decided_at IS NULL)),
    CONSTRAINT denial_has_reason CHECK (
        outcome IS DISTINCT FROM 'denied' OR coalesce(length(btrim(denial_reason)), 0) > 0),
    CONSTRAINT only_denials_have_reasons CHECK (
        denial_reason IS NULL OR outcome = 'denied')
);

-- Decisions are final: once decided, neither the request nor its lines can change.
CREATE FUNCTION reject_change_to_decided_request() RETURNS trigger AS $$
BEGIN
    IF OLD.status IN ('approved', 'denied', 'partially_approved') THEN
        RAISE EXCEPTION 'prior auth request % is decided and cannot change', OLD.id;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER prior_auth_requests_decisions_final
    BEFORE UPDATE OR DELETE ON prior_auth_requests
    FOR EACH ROW EXECUTE FUNCTION reject_change_to_decided_request();

CREATE FUNCTION reject_change_to_decided_line() RETURNS trigger AS $$
BEGIN
    IF OLD.outcome IS NOT NULL THEN
        RAISE EXCEPTION 'service line % is decided and cannot change', OLD.id;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER service_lines_decisions_final
    BEFORE UPDATE OR DELETE ON service_lines
    FOR EACH ROW EXECUTE FUNCTION reject_change_to_decided_line();

-- Audit trail: append-only --------------------------------------------------------------

CREATE TABLE audit_events (
    id              bigserial PRIMARY KEY,
    occurred_at     timestamptz NOT NULL,
    actor_user_id   uuid NOT NULL REFERENCES users(id),
    actor_role      text NOT NULL,
    action          text NOT NULL,
    request_id      uuid REFERENCES prior_auth_requests(id),
    correlation_id  text,
    details         jsonb NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX audit_events_request_idx ON audit_events (request_id, id);

CREATE FUNCTION reject_audit_mutation() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'audit_events is append-only (% rejected)', TG_OP;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER audit_events_append_only
    BEFORE UPDATE OR DELETE ON audit_events
    FOR EACH ROW EXECUTE FUNCTION reject_audit_mutation();

-- Support & integrations ----------------------------------------------------------------

CREATE TABLE submission_attempts (
    id              bigserial PRIMARY KEY,
    occurred_at     timestamptz NOT NULL,
    correlation_id  text NOT NULL,
    user_id         uuid REFERENCES users(id),
    practice_id     uuid REFERENCES practices(id),
    idempotency_key text,
    outcome         text NOT NULL CHECK (outcome IN ('accepted', 'rejected', 'replayed')),
    http_status     integer NOT NULL,
    request_id      uuid REFERENCES prior_auth_requests(id),
    errors          jsonb NOT NULL DEFAULT '[]'::jsonb
);
CREATE INDEX submission_attempts_practice_idx ON submission_attempts (practice_id, occurred_at);
CREATE INDEX submission_attempts_correlation_idx ON submission_attempts (correlation_id);

CREATE TABLE notifications (
    id          bigserial PRIMARY KEY,
    created_at  timestamptz NOT NULL,
    practice_id uuid NOT NULL REFERENCES practices(id),
    request_id  uuid NOT NULL REFERENCES prior_auth_requests(id),
    event_type  text NOT NULL,
    payload     jsonb NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX notifications_practice_idx ON notifications (practice_id, id);
"""

DOWNGRADE_SQL = """
DROP TABLE notifications;
DROP TABLE submission_attempts;
DROP TABLE audit_events;
DROP FUNCTION reject_audit_mutation();
DROP TABLE service_lines;
DROP FUNCTION reject_change_to_decided_line();
DROP TABLE prior_auth_requests;
DROP FUNCTION reject_change_to_decided_request();
DROP TABLE users;
DROP TABLE clinician_practices;
DROP TABLE clinicians;
DROP TABLE patient_practice_links;
DROP TABLE coverages;
DROP TABLE members;
DROP TABLE practices;
"""


def upgrade() -> None:
    op.execute(UPGRADE_SQL)


def downgrade() -> None:
    op.execute(DOWNGRADE_SQL)
