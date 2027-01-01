# Database Design

> The exact DDL is in [schema.sql](schema.sql). It was loaded into PostgreSQL 16, and the job and task-completion constraints were tested there.
> This page explains the shape and the reasons. PostgreSQL is the source of truth for everything here.

## 1. Entity relationships

Main columns only. See `schema.sql` for the rest.

```mermaid
erDiagram
    users ||--o{ tasks : owns
    users ||--o{ memories : owns
    users ||--o{ notifications : receives
    users ||--o{ idempotency_keys : sends
    tasks ||--o{ plans : "versions of"
    plans ||--|{ steps : contains
    steps ||--o{ step_runs : "attempted as"
    step_runs ||--o{ tool_calls : makes
    step_runs ||--o{ llm_calls : makes
    tasks ||--o{ approvals : "pauses on"
    approvals ||--o{ approval_messages : discusses
    approvals |o--o{ tool_calls : authorizes
    tasks ||--o{ jobs : "executed by"
    tasks ||--o{ trace_spans : records
    tasks ||--o{ task_events : streams
    tasks ||--o{ artifacts : produces
    tasks |o--o{ tasks : "replayed as"
    tasks |o--o{ memories : teaches
    tasks ||--o{ memory_usages : consults
    memories ||--o{ memory_usages : "used in"

    tasks {
        uuid id PK
        uuid user_id FK
        text request
        text review_mode
        text status
        int version
        numeric budget_usd
        numeric cost_usd
        text result
        uuid replay_of_task_id FK
    }
    plans {
        uuid id PK
        uuid task_id FK
        int version
        text author
        jsonb body
        numeric confidence
        text status
    }
    steps {
        uuid id PK
        uuid plan_id FK
        text step_key
        text agent
        text_array depends_on
        jsonb expected_output
        text status
        jsonb accepted_output
    }
    step_runs {
        uuid id PK
        uuid step_id FK
        int attempt
        text producer
        jsonb output
        jsonb review
        numeric quality_score
    }
    approvals {
        uuid id PK
        uuid task_id FK
        text gate_key
        text trigger
        text level
        jsonb proposal
        text proposal_hash
        int version
        text status
        timestamptz expires_at
    }
    tool_calls {
        uuid id PK
        uuid task_id FK
        text action_key
        text tool_name
        jsonb arguments
        text status
        text receipt
    }
    jobs {
        uuid id PK
        uuid task_id FK
        text kind
        text job_key UK
        text status
        uuid lease_token
        timestamptz lease_until
    }
    memories {
        uuid id PK
        uuid user_id FK
        text kind
        text outcome
        text content
        numeric base_importance
        text index_status
    }
```

## 2. Tables by purpose

| Group | Tables | Purpose |
|---|---|---|
| Identity | `users`, `idempotency_keys` | Login, roles, safe request retries |
| Work | `tasks`, `plans`, `steps`, `step_runs` | What was asked, how it was split, every attempt |
| Humans | `approvals`, `approval_messages`, `notifications` | Decisions, chat, alerts |
| Records | `tool_calls`, `llm_calls`, `trace_spans`, `task_events`, `artifacts` | Audit, cost, traces, live updates, files |
| Memory | `memories`, `memory_usages`, `memory_deletions` | What was learned, what influenced a plan, pending vector clean-up |
| Execution | `jobs` | The outbox and worker leases |

## 3. Guarantees enforced by the database

These hold even if application code has a bug.

| Guarantee | Enforced by |
|---|---|
| Only one worker runs a task at a time | `jobs_one_running_uq` |
| A decision resumes a task only once | unique `job_key = resume:{approval_id}` |
| A task waits on one decision at a time | `approvals_one_pending_uq` |
| Reopening a gate creates no duplicate | unique `(task_id, gate_key)` |
| A sensitive action has one record | unique `(task_id, action_key)` |
| One active plan per task | `plans_one_active_uq` |
| Retries keep earlier attempts | unique `(step_id, attempt)` |
| A completed task has a result | `CHECK` on `tasks` |
| A decision always records who and when | `CHECK` on `approvals` |

## 4. Two stores that can't commit together

LangGraph saves checkpoints in its own `langgraph` schema and its own transactions, so a crash can leave checkpoint and application tables slightly out of step.

- The **checkpoint** decides where execution continues.
- **Application tables** decide what users see and who may do what.
- Nodes write application rows with upserts, so re-running a node repairs any gap.

Never query or edit checkpoint tables from application code. Use `get_state`, `get_state_history` and `update_state`.

## 5. Transaction rules

1. Keep transactions short. Never hold one open during a model or tool call.
2. Lock in the order **task → approval → job**.
3. Every worker write to `tasks` or `jobs` includes `AND lease_token = :token`.
4. Commit a status change, its event and any follow-up job together.
5. Every repository read takes a `user_id` or an explicit reviewer check. Avoid an unscoped `get_by_id`.
6. Assign `task_events.seq` while holding the task row lock.

**Claiming a job**

```sql
UPDATE jobs
SET status = 'running', lease_token = :token,
    lease_until = now() + interval '90 seconds', attempts = attempts + 1
WHERE id = :id AND status IN ('pending', 'dispatched') AND run_after <= now()
RETURNING *;
```

No row returned means someone else has it. A unique violation means another job for this task is running, so leave this one for later.

## 6. ChromaDB

| Item | Value |
|---|---|
| Collection | `memories__{embedding_model}`, cosine distance |
| ID | Same UUID as `memories.id` |
| Metadata | `user_id`, `kind` |
| Rebuild | Delete the collection, set `index_status = 'pending'`, let the scheduler re-index |

ChromaDB results are only candidates. PostgreSQL confirms ownership and existence before anything is used.

## 7. Roles

| Role | Access |
|---|---|
| `migrator` | Owns schemas. Used only by the `migrate` service |
| `app` | Read and write on application and checkpoint tables. No DDL |
| `analytics_ro` | `SELECT` on a **separate** demo database. Used by the `db_query` tool |

Agent-written SQL never uses a connection that can see application tables.

## 8. Retention and deletion

| Data | Default |
|---|---|
| Prompts, responses and tool output | Clear content after 30 days, keep tokens and cost |
| `task_events` | Delete 7 days after the task finishes |
| Checkpoints | Delete 30 days after the task finishes. Replay is then unavailable |
| Memories | Decay rules in [LLD §8.4](LLD.md#84-upkeep-nightly) |
| Tasks, plans, approvals | Keep |

Deleting a task cascades to its records. Memories learned from it survive with `source_task_id = NULL`. A user with tasks can't be deleted directly, which prevents accidental loss of audit history.
