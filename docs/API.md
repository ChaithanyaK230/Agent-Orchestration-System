# API Design

> The exact contract is [openapi.yaml](openapi.yaml), which passes OpenAPI 3.1 validation. This page covers rules, examples and errors.
> Base path: `/api/v1`. Health checks sit outside it: `/health/live` and `/health/ready`.

## 1. Endpoints

| Method and path | Who | Purpose |
|---|---|---|
| `POST /auth/token` | anyone | Log in |
| `GET /me` | user | Current user and role |
| `POST /tasks` | user | Submit a task |
| `GET /tasks` | user | Own history |
| `GET /tasks/{id}` | owner, reviewer* | Status, plan, steps, cost |
| `GET /tasks/{id}/result` | owner | Final deliverable |
| `POST /tasks/{id}/cancel` | owner | Stop the task |
| `GET /tasks/{id}/events` | owner, reviewer* | Live updates (SSE) |
| `GET /artifacts/{id}` | owner, reviewer* | Download a file |
| `GET /approvals` | reviewer | Review queue |
| `GET /approvals/{id}` | reviewer | Full decision context |
| `POST /approvals/{id}/decision` | reviewer | Approve, modify, reject, take over |
| `GET` / `POST /approvals/{id}/messages` | reviewer | Ask the agent questions |
| `GET /notifications`, `POST /notifications/{id}/read` | user | Alerts |
| `GET /memories` | user | What is remembered about me |
| `DELETE /memories/{id}`, `DELETE /memories?confirm=true` | user | Forget one or all |
| `GET /tasks/{id}/traces`, `GET /tasks/{id}/traces/{span_id}` | owner | Trace tree and node details |
| `GET /tasks/{id}/replay-points` | owner | Where a replay can start |
| `POST /tasks/{id}/replays` | owner | Start a replay |
| `GET /tasks/{id}/comparison` | owner | Compare a replay with its original |
| `GET /analytics?from=&to=` | user | Cost and usage trends |
| `GET /tools` | user | Registered tools |

\* Reviewers can open a task only while it has an approval they may decide. Admins can read everything except other users' memories.

## 2. Conventions

- **Auth:** `Authorization: Bearer <jwt>`, valid for 60 minutes. The user always comes from the token, never from the body.
- **Privacy:** a record you can't access returns **404**, not 403, so IDs can't be probed. 403 means your role can't use the endpoint.
- **Idempotency:** `Idempotency-Key` is required on creating a task, deciding, and starting a replay. The same key and body returns the original response. The same key with a different body returns `409 IDEMPOTENCY_CONFLICT`. Keys last 24 h.
- **Paging:** `limit` and an opaque `cursor`. A `next_cursor` of `null` means the end.
- **Time and money:** UTC ISO 8601, and US dollars.
- **Unknown fields** in a request body return 422.

## 3. Submit and follow a task

```http
POST /api/v1/tasks
Authorization: Bearer eyJ...
Idempotency-Key: 5f0c7c9e-task-1

{"request": "Compare three CRM tools for a 20-person team and email me a summary",
 "review_mode": "final", "budget_usd": 1.5}
```

```http
HTTP/1.1 202 Accepted
Location: /api/v1/tasks/7b0e1f8e-2f0e-4a43-9a53-0d6a5a0a7c11

{"id": "7b0e1f8e-2f0e-4a43-9a53-0d6a5a0a7c11", "status": "QUEUED", "version": 1}
```

`review_mode`: `none` (only automatic escalations), `plan`, `final`, or `all`. It adds review and never removes a mandatory one.

`GET /tasks/{id}` (shortened):

```json
{
  "id": "7b0e1f8e-2f0e-4a43-9a53-0d6a5a0a7c11",
  "status": "WAITING_FOR_APPROVAL",
  "version": 3,
  "plan": {
    "version": 1, "author": "supervisor", "confidence": 0.88,
    "steps": [
      {"step_key": "find_options", "agent": "researcher", "depends_on": [], "complexity": "medium",
       "description": "Find three CRM tools", "status": "ACCEPTED", "attempts": 2, "quality_score": 0.84},
      {"step_key": "send_summary", "agent": "writer", "depends_on": ["find_options"], "complexity": "low",
       "description": "Email the summary", "status": "AWAITING_ACTION", "attempts": 1, "quality_score": null}
    ]
  },
  "usage": {"total_tokens": 18240, "tool_calls": 6, "cost_usd": 0.21,
            "wall_clock_ms": 48200, "human_wait_ms": 0, "by_agent_model": []},
  "pending_approval_id": "c1f3a0de-54a6-5b0e-8a55-3f2b8a3f9d10"
}
```

## 4. Live events

```text
id: 14
event: step.updated
data: {"step_key": "find_options", "status": "ACCEPTED"}
```

| Event | Sent when |
|---|---|
| `task.updated` | Status changes |
| `plan.created` | A plan version is saved |
| `step.updated` | A step changes status |
| `tool.finished` | A tool call ends |
| `approval.opened`, `approval.closed` | A gate opens or closes |
| `notice` | Notify-level escalation |

Reconnect with `Last-Event-ID` to receive what you missed. A comment line every 15 s keeps the connection open. The stream closes when the task finishes.

## 5. Decide an approval

```json
{"action": "modify", "expected_version": 1,
 "replacement": {"to": "me@example.com", "subject": "CRM comparison", "body": "..."},
 "comment": "Shortened the intro"}
```

| Subject | `replacement` for modify | `replacement` for take over |
|---|---|---|
| `plan` | a full `ExecutionPlan` | `{"content": "markdown"}` |
| `action` | the complete tool arguments | `{"output": ...}` matching the step's schema |
| `step` | `{"guidance": "..."}` | `{"output": ...}` matching the step's schema |
| `deliverable` | `{"content": "markdown"}` | `{"content": "markdown"}` |
| `budget` | `{"budget_usd": 3.0}` | `{"content": "markdown"}` |

Check `allowed_actions` in `GET /approvals/{id}`. For example, `step` can't be approved because there is no acceptable output to approve. The effect of each decision is in [LLD §9.2](LLD.md#92-what-each-decision-does).

## 6. Replay

```json
{"checkpoint_id": "1f0c...", "mode": "recorded",
 "overrides": {"steps": {"find_options": {"description": "Find three open-source CRM tools"}}}}
```

Returns `202` with a **new** task ID. Only fields listed in the replay point's `editable` can change. Follow it like any task, then call `/comparison`.

## 7. Errors

All errors use `application/problem+json`:

```json
{"type": "about:blank", "title": "Proposal changed", "status": 409,
 "code": "VERSION_CONFLICT", "detail": "Expected version 1, current version is 2.",
 "request_id": "req_9f2c"}
```

| Status | Codes | What the client should do |
|---|---|---|
| 401 | `UNAUTHENTICATED` | Log in again |
| 403 | `FORBIDDEN_ROLE`, `SELF_APPROVAL_FORBIDDEN` | Explain it, don't retry |
| 404 | `NOT_FOUND` | |
| 409 | `VERSION_CONFLICT`, `APPROVAL_CLOSED` | Reload and show the current state |
| 409 | `APPROVAL_NOT_READY` | Retry after a second |
| 409 | `RESULT_NOT_READY`, `TASK_FINISHED`, `NOT_A_REPLAY`, `REPLAY_UNAVAILABLE` | Show the task status |
| 409 | `IDEMPOTENCY_CONFLICT` | Client bug: use a new key |
| 422 | `VALIDATION_ERROR` | Show `errors` beside the fields |
| 429 | `RATE_LIMITED` | Wait for `Retry-After` |
| 503 | `LLM_UNAVAILABLE` | Chat only. The decision buttons still work |

**Limits:** 10 task submissions per minute and 5 active tasks per user. 5 login attempts per minute per address.
