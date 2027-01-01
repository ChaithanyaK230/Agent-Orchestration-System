-- Agent Orchestration System: application schema (PostgreSQL 16+)
-- Explained in DATABASE.md. Shows the current schema: all migrations in backend/migrations together.
-- LangGraph's own checkpoint tables are created by PostgresSaver.setup() in the
-- separate "langgraph" schema and must never be edited by application code.

BEGIN;

CREATE SCHEMA IF NOT EXISTS langgraph;

-- ---------------------------------------------------------------- identity
CREATE TABLE users (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    email         text NOT NULL,
    password_hash text NOT NULL,
    role          text NOT NULL DEFAULT 'user'
                  CHECK (role IN ('user', 'reviewer', 'admin')),
    is_active     boolean NOT NULL DEFAULT true,
    created_at    timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX users_email_uq ON users (lower(email));

-- ------------------------------------------------------------------- tasks
CREATE TABLE tasks (
    id                    uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id               uuid NOT NULL REFERENCES users(id),
    request               text NOT NULL CHECK (length(btrim(request)) BETWEEN 1 AND 10000),
    task_type             text NOT NULL DEFAULT 'general',   -- set by the supervisor; groups analytics
    review_mode           text NOT NULL DEFAULT 'none'
                          CHECK (review_mode IN ('none', 'plan', 'final', 'all')),
    status                text NOT NULL DEFAULT 'QUEUED'
                          CHECK (status IN ('QUEUED', 'RUNNING', 'WAITING_FOR_APPROVAL',
                                            'COMPLETED', 'FAILED', 'CANCELLED')),
    version               integer NOT NULL DEFAULT 1,        -- optimistic lock, +1 per status change
    budget_usd            numeric(10,4) NOT NULL DEFAULT 1.0 CHECK (budget_usd > 0),
    cost_usd              numeric(12,6) NOT NULL DEFAULT 0,
    total_tokens          bigint NOT NULL DEFAULT 0,
    human_wait_ms         bigint NOT NULL DEFAULT 0,
    result                text,
    result_details        jsonb,                             -- sources, and whether the reviewer approved
    error_code            text,
    error_message         text,
    replay_of_task_id     uuid REFERENCES tasks(id) ON DELETE SET NULL,
    replay_checkpoint_id  text,
    replay_mode           text CHECK (replay_mode IN ('recorded', 'live')),
    replay_overrides      jsonb,
    created_at            timestamptz NOT NULL DEFAULT now(),
    started_at            timestamptz,
    finished_at           timestamptz,
    CHECK (status <> 'COMPLETED' OR result IS NOT NULL),
    CHECK ((status IN ('COMPLETED', 'FAILED', 'CANCELLED')) = (finished_at IS NOT NULL)),
    CHECK ((replay_of_task_id IS NULL) OR (replay_mode IS NOT NULL))
);
CREATE INDEX tasks_user_created_ix ON tasks (user_id, created_at DESC, id DESC);
CREATE INDEX tasks_active_ix       ON tasks (status) WHERE finished_at IS NULL;
CREATE INDEX tasks_type_created_ix ON tasks (task_type, created_at);
CREATE INDEX tasks_replay_ix       ON tasks (replay_of_task_id) WHERE replay_of_task_id IS NOT NULL;

-- -------------------------------------------------- plans, steps, attempts
CREATE TABLE plans (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    task_id      uuid NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    version      integer NOT NULL CHECK (version >= 1),
    author       text NOT NULL CHECK (author IN ('supervisor', 'human')),
    body         jsonb NOT NULL,                 -- the full ExecutionPlan
    confidence   numeric(4,3) CHECK (confidence BETWEEN 0 AND 1),
    status       text NOT NULL DEFAULT 'proposed'
                 CHECK (status IN ('proposed', 'active', 'rejected', 'superseded')),
    created_at   timestamptz NOT NULL DEFAULT now(),
    UNIQUE (task_id, version)
);
CREATE UNIQUE INDEX plans_one_active_uq ON plans (task_id) WHERE status = 'active';

CREATE TABLE steps (
    id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    plan_id          uuid NOT NULL REFERENCES plans(id) ON DELETE CASCADE,
    step_key         text NOT NULL,
    position         integer NOT NULL,
    description      text NOT NULL,
    agent            text NOT NULL CHECK (agent IN ('researcher', 'analyst', 'writer', 'coder')),
    depends_on       text[] NOT NULL DEFAULT '{}',
    required_inputs  text[] NOT NULL DEFAULT '{}',
    expected_output  jsonb NOT NULL,             -- format name + JSON Schema
    complexity       text NOT NULL CHECK (complexity IN ('low', 'medium', 'high')),
    status           text NOT NULL DEFAULT 'PENDING'
                     CHECK (status IN ('PENDING', 'RUNNING', 'AWAITING_ACTION', 'IN_REVIEW',
                                       'NEEDS_HUMAN', 'ACCEPTED', 'FAILED', 'CANCELLED')),
    accepted_output  jsonb,
    UNIQUE (plan_id, step_key),
    CHECK (status <> 'ACCEPTED' OR accepted_output IS NOT NULL)
);

-- One row per attempt, so a retry never overwrites earlier evidence.
CREATE TABLE step_runs (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    step_id         uuid NOT NULL REFERENCES steps(id) ON DELETE CASCADE,
    attempt         integer NOT NULL CHECK (attempt >= 1),
    producer        text NOT NULL DEFAULT 'agent' CHECK (producer IN ('agent', 'human')),
    strategy        text NOT NULL DEFAULT 'default',
    status          text NOT NULL DEFAULT 'running'
                    CHECK (status IN ('running', 'succeeded', 'rejected', 'failed', 'cancelled')),
    output          jsonb,
    review          jsonb,                       -- ReviewVerdict
    quality_score   numeric(4,3) CHECK (quality_score BETWEEN 0 AND 1),
    error_code      text,
    error_message   text,
    started_at      timestamptz NOT NULL DEFAULT now(),
    finished_at     timestamptz,
    UNIQUE (step_id, attempt)
);

-- --------------------------------------------------------------- approvals
-- The id is deterministic: uuid5(task_id, gate_key). Re-running the graph node
-- that opens a gate therefore finds the existing row and creates no duplicate.
CREATE TABLE approvals (
    id               uuid PRIMARY KEY,
    task_id          uuid NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    step_id          uuid REFERENCES steps(id) ON DELETE CASCADE,
    gate_key         text NOT NULL,
    trigger          text NOT NULL
                     CHECK (trigger IN ('low_plan_confidence', 'repeated_failure', 'sensitive_action',
                                        'low_quality', 'user_requested', 'budget_exceeded')),
    level            text NOT NULL CHECK (level IN ('approve_action', 'approve_plan', 'take_over')),
    subject          text NOT NULL CHECK (subject IN ('plan', 'action', 'step', 'deliverable', 'budget')),
    proposal         jsonb NOT NULL,             -- exactly what will happen if approved
    proposal_hash    text NOT NULL,              -- sha256 of canonical JSON
    reasoning        text NOT NULL,
    context          jsonb NOT NULL,             -- plan, finished steps, memories, similar decisions
    version          integer NOT NULL DEFAULT 1,
    status           text NOT NULL DEFAULT 'pending'
                     CHECK (status IN ('pending', 'approved', 'modified', 'rejected',
                                       'taken_over', 'expired', 'cancelled')),
    assigned_to      uuid REFERENCES users(id),
    decided_by       uuid REFERENCES users(id),
    decision         jsonb,                      -- replacement content, comment
    created_at       timestamptz NOT NULL DEFAULT now(),
    expires_at       timestamptz NOT NULL,
    decided_at       timestamptz,
    UNIQUE (task_id, gate_key),
    CHECK ((status IN ('approved', 'modified', 'rejected', 'taken_over'))
           = (decided_by IS NOT NULL AND decided_at IS NOT NULL))
);
-- A task pauses on one decision at a time.
CREATE UNIQUE INDEX approvals_one_pending_uq ON approvals (task_id) WHERE status = 'pending';
CREATE INDEX approvals_queue_ix  ON approvals (created_at) WHERE status = 'pending';
CREATE INDEX approvals_expiry_ix ON approvals (expires_at) WHERE status = 'pending';

CREATE TABLE approval_messages (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    approval_id  uuid NOT NULL REFERENCES approvals(id) ON DELETE CASCADE,
    sender       text NOT NULL CHECK (sender IN ('human', 'agent')),
    user_id      uuid REFERENCES users(id),
    content      text NOT NULL,
    created_at   timestamptz NOT NULL DEFAULT now(),
    CHECK ((sender = 'human') = (user_id IS NOT NULL))
);
CREATE INDEX approval_messages_ix ON approval_messages (approval_id, id);

-- Both "Notify" escalations and "you have a review waiting" messages.
CREATE TABLE notifications (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id      uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    task_id      uuid NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    approval_id  uuid REFERENCES approvals(id) ON DELETE CASCADE,
    dedupe_key   text NOT NULL,
    message      text NOT NULL,
    read_at      timestamptz,
    created_at   timestamptz NOT NULL DEFAULT now(),
    UNIQUE (user_id, dedupe_key)
);
CREATE INDEX notifications_unread_ix ON notifications (user_id, id DESC) WHERE read_at IS NULL;

-- -------------------------------------------------- tool and model records
CREATE TABLE tool_calls (
    id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    task_id          uuid NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    step_run_id      uuid REFERENCES step_runs(id) ON DELETE CASCADE,
    approval_id      uuid REFERENCES approvals(id) ON DELETE SET NULL,
    action_key       text NOT NULL,              -- idempotency key for this invocation
    tool_name        text NOT NULL,
    agent            text NOT NULL,
    arguments        jsonb NOT NULL,             -- redacted copy
    arguments_hash   text NOT NULL,
    output           jsonb,                      -- redacted, truncated; large bodies become artifacts
    status           text NOT NULL
                     CHECK (status IN ('proposed', 'denied', 'running', 'succeeded', 'failed', 'unknown')),
    is_simulated     boolean NOT NULL DEFAULT false,
    error_code       text,
    error_message    text,
    receipt          text,                       -- external system's id for the effect
    latency_ms       integer CHECK (latency_ms >= 0),
    created_at       timestamptz NOT NULL DEFAULT now(),
    UNIQUE (task_id, action_key)
);
CREATE INDEX tool_calls_run_ix       ON tool_calls (step_run_id);
CREATE INDEX tool_calls_analytics_ix ON tool_calls (tool_name, created_at);

CREATE TABLE llm_calls (
    id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    task_id          uuid NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    step_run_id      uuid REFERENCES step_runs(id) ON DELETE CASCADE,
    span_id          text,
    agent            text NOT NULL,
    purpose          text NOT NULL,              -- plan, act, review, synthesize, chat, learn ...
    provider         text NOT NULL,
    model            text NOT NULL,
    prompt_version   text NOT NULL,
    request_hash     text NOT NULL,              -- lookup key for recorded replay
    prompt           jsonb NOT NULL,             -- redacted
    response         jsonb,
    input_tokens     integer NOT NULL DEFAULT 0,
    output_tokens    integer NOT NULL DEFAULT 0,
    cost_usd         numeric(12,6),              -- NULL = price unknown, never silently 0
    pricing_version  text,
    latency_ms       integer,
    status           text NOT NULL CHECK (status IN ('ok', 'error')),
    error_message    text,
    created_at       timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX llm_calls_task_ix      ON llm_calls (task_id, created_at);
CREATE INDEX llm_calls_replay_ix    ON llm_calls (task_id, request_hash);
CREATE INDEX llm_calls_analytics_ix ON llm_calls (created_at, agent, model);

-- ----------------------------------------------------------------- tracing
CREATE TABLE trace_spans (
    trace_id        text NOT NULL,               -- 32 hex chars = tasks.id without dashes
    span_id         text NOT NULL,               -- 16 hex chars
    parent_span_id  text,
    task_id         uuid NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    name            text NOT NULL,
    kind            text NOT NULL
                    CHECK (kind IN ('task', 'segment', 'node', 'agent', 'llm', 'tool', 'memory', 'review', 'human')),
    status          text NOT NULL CHECK (status IN ('success', 'warning', 'failure', 'escalated')),
    summary         text,
    attributes      jsonb NOT NULL DEFAULT '{}',
    checkpoint_id   text,                        -- present on spans that replay can start from
    started_at      timestamptz NOT NULL,
    ended_at        timestamptz NOT NULL,
    PRIMARY KEY (trace_id, span_id),
    CHECK (ended_at >= started_at)
);
CREATE INDEX trace_spans_task_ix ON trace_spans (task_id, started_at);

-- Append-only feed behind GET /tasks/{id}/events (SSE).
CREATE TABLE task_events (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    task_id     uuid NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    seq         integer NOT NULL,
    type        text NOT NULL,
    payload     jsonb NOT NULL DEFAULT '{}',
    created_at  timestamptz NOT NULL DEFAULT now(),
    UNIQUE (task_id, seq)
);

CREATE TABLE artifacts (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    task_id      uuid NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    step_run_id  uuid REFERENCES step_runs(id) ON DELETE SET NULL,
    name         text NOT NULL,
    version      integer NOT NULL DEFAULT 1,
    media_type   text NOT NULL,
    storage_key  text NOT NULL UNIQUE,           -- generated by the server, never by a model
    size_bytes   bigint NOT NULL CHECK (size_bytes >= 0),
    sha256       text NOT NULL,
    created_at   timestamptz NOT NULL DEFAULT now(),
    UNIQUE (task_id, name, version)
);

-- -------------------------------------------------------- long-term memory
-- PostgreSQL holds the truth; ChromaDB holds a rebuildable vector per row (same id).
CREATE TABLE memories (
    id                uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id           uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    source_task_id    uuid REFERENCES tasks(id) ON DELETE SET NULL,
    kind              text NOT NULL
                      CHECK (kind IN ('episode', 'approach', 'preference', 'fact', 'summary')),
    outcome           text CHECK (outcome IN ('worked', 'failed')),
    content           text NOT NULL,
    content_hash      text NOT NULL,
    details           jsonb NOT NULL DEFAULT '{}',   -- plan outline, tools used, evidence ids
    base_importance   numeric(4,3) NOT NULL DEFAULT 0.5 CHECK (base_importance BETWEEN 0 AND 1),
    access_count      integer NOT NULL DEFAULT 0,
    last_accessed_at  timestamptz NOT NULL DEFAULT now(),
    consolidated_into uuid REFERENCES memories(id) ON DELETE SET NULL,
    index_status      text NOT NULL DEFAULT 'pending'
                      CHECK (index_status IN ('pending', 'indexed', 'failed')),
    embedding_model   text,
    expires_at        timestamptz,
    created_at        timestamptz NOT NULL DEFAULT now(),
    CHECK (kind <> 'approach' OR outcome IS NOT NULL)
);
CREATE UNIQUE INDEX memories_dedupe_uq ON memories (user_id, kind, content_hash)
    WHERE consolidated_into IS NULL;
CREATE INDEX memories_user_ix  ON memories (user_id, kind, last_accessed_at DESC);
CREATE INDEX memories_index_ix ON memories (created_at) WHERE index_status <> 'indexed';

-- Which memories were shown to the supervisor, and which it said it used.
CREATE TABLE memory_usages (
    task_id       uuid NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    memory_id     uuid NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
    plan_version  integer NOT NULL,
    score         numeric(5,4) NOT NULL,
    was_cited     boolean NOT NULL DEFAULT false,
    PRIMARY KEY (task_id, memory_id, plan_version)
);

-- Vector deletions that still have to reach ChromaDB. Holds ids only.
CREATE TABLE memory_deletions (
    memory_id   uuid PRIMARY KEY,
    created_at  timestamptz NOT NULL DEFAULT now()
);

-- ------------------------------------------------------ jobs (the outbox)
CREATE TABLE jobs (
    id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    task_id        uuid NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    kind           text NOT NULL CHECK (kind IN ('start', 'resume', 'replay', 'learn')),
    job_key        text NOT NULL UNIQUE,         -- e.g. resume:<approval_id>
    payload        jsonb NOT NULL DEFAULT '{}',
    status         text NOT NULL DEFAULT 'pending'
                   CHECK (status IN ('pending', 'dispatched', 'running', 'done', 'failed', 'cancelled')),
    attempts       integer NOT NULL DEFAULT 0,
    max_attempts   integer NOT NULL DEFAULT 3,
    run_after      timestamptz NOT NULL DEFAULT now(),
    dispatched_at  timestamptz,
    lease_token    uuid,
    lease_until    timestamptz,
    last_error     text,
    created_at     timestamptz NOT NULL DEFAULT now(),
    finished_at    timestamptz,
    CHECK ((status = 'running') = (lease_token IS NOT NULL AND lease_until IS NOT NULL))
);
-- At most one worker may be executing a given task's graph.
CREATE UNIQUE INDEX jobs_one_running_uq ON jobs (task_id) WHERE status = 'running';
CREATE INDEX jobs_due_ix        ON jobs (run_after)     WHERE status = 'pending';
CREATE INDEX jobs_dispatched_ix ON jobs (dispatched_at) WHERE status = 'dispatched';
CREATE INDEX jobs_lease_ix      ON jobs (lease_until)   WHERE status = 'running';

-- ------------------------------------------------------- API idempotency
CREATE TABLE idempotency_keys (
    user_id        uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    endpoint       text NOT NULL,
    key            text NOT NULL CHECK (length(key) BETWEEN 8 AND 200),
    request_hash   text NOT NULL,
    response_code  integer NOT NULL,
    response_body  jsonb NOT NULL,
    created_at     timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, endpoint, key)
);

COMMIT;
