# Low-Level Design: Agent Orchestration System

> Companion to [HLD.md](HLD.md). The HLD covers **what** the system does; this covers **how**.
> It gives contracts and algorithms, not finished code. Related: [DATABASE.md](DATABASE.md), [API.md](API.md), [BUILD-PLAN.md](BUILD-PLAN.md).
> **(design addition)** marks anything not in the PDF. All numeric thresholds are starting values to tune with evals.

## Contents

1. [Repository layout](#1-repository-layout)
2. [Configuration](#2-configuration)
3. [Core data models](#3-core-data-models)
4. [Graph](#4-graph)
5. [Agents](#5-agents)
6. [LLM layer](#6-llm-layer)
7. [Tools](#7-tools)
8. [Memory](#8-memory)
9. [Human-in-the-loop](#9-human-in-the-loop)
10. [Background execution](#10-background-execution)
11. [Observability and replay](#11-observability-and-replay)
12. [Frontend](#12-frontend)
13. [Errors](#13-errors)
14. [Deployment](#14-deployment)

## 1. Repository layout

The repository already has this structure. Files for later build phases are still empty.

```text
backend/
├── Dockerfile
├── pyproject.toml
├── config/                      models.yaml, pricing.yaml, policy.yaml, prompts/*.md
├── migrations/                  Alembic; all revisions together = docs/schema.sql
├── app/
│   ├── main.py                  FastAPI app, routers, error handlers
│   ├── cli.py                   run one task from the terminal
│   ├── create_user.py           create your login
│   ├── api/                     tasks, approvals, memories, traces, analytics, auth, deps
│   ├── core/                    config, security, errors, redaction
│   ├── agents/                  base, supervisor, researcher, analyst, writer, coder, reviewer
│   ├── orchestration/           state, graph, routing, scheduler, plan_validator,
│   │                            checkpoints, nodes, escalation, replay
│   ├── llm/                     providers, router, cost_tracker, fake
│   ├── tools/                   registry, web_search, database, sandbox, report_generator,
│   │                            mcp_client, files, http, email, rate_limit
│   ├── memory/                  working_memory, semantic_memory, embeddings, retrieval,
│   │                            extraction, maintenance
│   ├── services/                task_service, submission_service, job_service, progress_service,
│   │                            user_service, approval_service, policy_service, replay_service
│   ├── database/                session, repositories (plain SQL, so models.py stays empty), setup
│   ├── observability/           tracing, metrics
│   └── workers/                 celery_app, tasks, dispatcher, beat
└── tests/                       unit, integration, e2e, evals
sandbox/                         Dockerfile, runner.py
frontend/src/                    components, hooks, pages, services, types
scripts/demo.py                  runs the showcase scenario
```

**Dependency rule:** `api` and `workers` call `services`; `services` call `orchestration` and `database`; only `llm/` imports provider SDKs; only `tools/registry.py` calls tool handlers.

## 2. Configuration

Secrets come from environment variables through `pydantic-settings`. Everything tunable lives in versioned YAML.

| Variable | Example | Used by |
|---|---|---|
| `DATABASE_URL` | `postgresql+psycopg://app:...@postgres/app` | API, workers, dispatcher, scheduler |
| `ANALYTICS_DATABASE_URL` | a SELECT-only role on the demo data | Worker (`db_query`) |
| `REDIS_URL`, `CHROMA_URL`, `SANDBOX_URL` (Phase 5) | `redis://redis:6379/0` | Workers |
| `LLM_MODE` | `fake`, `claude_cli` or `live` | Workers and the terminal |
| `WIKIPEDIA_CONTACT` | your email, website or wiki username | `web_search` with Wikipedia |
| `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `SEARCH_API_KEY` | optional when `fake` | API (LLM keys only), workers |
| `JWT_SECRET` | 32+ random bytes | API |
| `ALLOW_SELF_APPROVAL` | `true` for a solo demo, otherwise `false` | API |

```yaml
# config/policy.yaml
plan:        {max_steps: 10, approve_below: 0.70, notify_below: 0.85, max_versions: 3}
steps:       {max_attempts: 2, max_tool_calls: 4, max_actions: 3, timeout_s: 180, max_parallel: 4}
review:      {accept_at: 0.75, min_dimension: 3, max_synthesis_rounds: 2}
approval:    {expires_hours: 72}
jobs:        {lease_s: 90, heartbeat_s: 30, max_attempts: 3, redispatch_after_s: 120}
memory:      {top_k: 6, candidates: 30, min_similarity: 0.35, half_life_days: 60, merge_at: 0.90}
graph:       {recursion_limit: 120}
```

```yaml
# config/models.yaml — target for live mode. The file currently holds the fake and claude_cli choices
roles:
  supervisor: {primary: anthropic/claude-opus-5-6,   fallback: openai/${OPENAI_MODEL}}
  researcher: {primary: anthropic/claude-sonnet-5-6, fallback: openai/${OPENAI_MODEL}}
  analyst:    {primary: anthropic/claude-sonnet-5-6, fallback: openai/${OPENAI_MODEL}}
  writer:     {primary: anthropic/claude-sonnet-5-6, fallback: openai/${OPENAI_MODEL}}
  coder:      {primary: anthropic/claude-sonnet-5-6, fallback: openai/${OPENAI_MODEL}}
  reviewer:   {primary: openai/${OPENAI_MODEL},      fallback: anthropic/claude-sonnet-5-6}
  utility:    {primary: anthropic/claude-haiku-5-5,  fallback: openai/${OPENAI_MODEL}}
```

`OPENAI_MODEL` is left for you to choose from OpenAI's current model list. If only one provider key is set, the router uses it for every role.

## 3. Core data models

### 3.1 Plan (`agents/supervisor.py`)

```python
class PlanStep(BaseModel):
    step_key: str = Field(pattern=r"^[a-z][a-z0-9_]{1,40}$")
    description: str
    agent: Literal["researcher", "analyst", "writer", "coder"]
    depends_on: list[str] = []
    required_inputs: list[str] = []        # e.g. "find_prices.rows"
    expected_output: OutputSpec            # {format: "table"|"text"|"json"|"file", json_schema: {...}}
    complexity: Literal["low", "medium", "high"]

class ExecutionPlan(BaseModel):
    task_type: str
    summary: str                           # shown to humans; not hidden reasoning
    steps: list[PlanStep]
    self_confidence: float = Field(ge=0, le=1)
    used_memory_ids: list[UUID] = []
```

### 3.2 Agent input and output (`agents/base.py`)

```python
class Evidence(BaseModel):
    id: str                                # "S1", assigned by code
    title: str; url: str | None; excerpt: str; retrieved_at: datetime

class SpecialistInput(BaseModel):
    task_id: UUID; request: str; step: PlanStep; attempt: int
    inputs: dict[str, Any]                 # accepted outputs of depends_on only
    feedback: str | None                   # reviewer or human guidance from the last attempt
    action_results: list[ActionResult]     # approved or denied actions from earlier in this step

class SpecialistOutput(BaseModel):
    content: Any                           # validated against expected_output.json_schema
    evidence: list[Evidence]
    confidence: float
    decision_summary: str                  # short explanation for the trace

class ReviewVerdict(BaseModel):
    completeness: int; accuracy: int; grounding: int; format: int   # each 1-5
    issues: list[str]; feedback: str
```

### 3.3 Graph state (`orchestration/state.py`)

```python
class StepState(TypedDict, total=False):
    spec: dict; status: str; attempt: int; output: dict | None; score: float | None
    feedback: str | None; proposed_action: dict | None; action_results: list[dict]; error: dict | None

class TaskState(TypedDict, total=False):
    task_id: str; request: str; review_mode: str
    memories: list[dict]
    plan: dict; plan_version: int; plan_approved: bool; plan_feedback: str | None
    steps: Annotated[dict[str, StepState], merge_steps]
    gate: dict | None                      # the one decision being waited for
    decision: dict | None
    draft: dict | None; draft_score: float | None; synthesis_round: int; released: bool
    budget_blocked: bool
    failure: dict | None
```

`merge_steps(old, new)` merges field by field within each step key, so parallel specialists never overwrite each other. A `__reset__` key replaces all steps, used when a new plan is adopted.

State must be JSON-serializable. Any output over 32 KB is stored as an artifact and state holds its ID.

## 4. Graph

### 4.1 Nodes

| Node | Does | Model? |
|---|---|---|
| `intake` | Load task, normalise text, set `RUNNING` | No |
| `recall` | Retrieve memories (§8.3) | Embedding only |
| `plan` | Create plan, validate, repair once, score confidence | Yes |
| `coordinate` | Detect the need for a gate or failure and record it in state | No |
| `specialist` | Run one step to an output, an action request or an error | Yes |
| `collect` | Join point for parallel branches; mirrors outputs to working memory | No |
| `review` | Deterministic checks, then score each new output | Yes |
| `open_gate` | Upsert the approval and notifications | No |
| `await_human` | Call `interrupt()` and nothing else | No |
| `apply_decision` | Turn the human decision into state changes | No |
| `execute_action` | Run the approved tool call exactly once | No |
| `synthesize` | Combine accepted outputs into the deliverable | Yes |
| `final_review` | Score the deliverable | Yes |
| `deliver` / `fail` | Set the final outcome in state | No |

### 4.2 Routing (`orchestration/routing.py`)

After `coordinate` updates state, `route(state)` returns the first match:

| # | Condition | Next |
|---|---|---|
| 1 | `failure` is set | `fail` |
| 2 | `gate` is set | `open_gate` |
| 3 | `released` | `deliver` |
| 4 | plan was rejected and versions remain | `plan` |
| 5 | a step is `ACTION_APPROVED` (state only) | `execute_action` |
| 6 | steps are ready | `[Send("specialist", ...)]`, at most `max_parallel` |
| 7 | all steps `ACCEPTED`, no usable draft | `synthesize` |
| 8 | anything else | `fail` with `ORCHESTRATION_STALLED` |

`coordinate` sets at most one gate per pass, in this order: plan, budget, sensitive action, failed step, deliverable. Several waiting steps are therefore handled one after another. Rule 3 comes before any work so that agents stand down as soon as a human supplies the deliverable. Rule 8 makes a logic bug visible instead of looping.

```python
def ready_steps(steps):                    # orchestration/scheduler.py
    return [k for k, s in steps.items()
            if s["status"] == "PENDING"
            and all(steps[d]["status"] == "ACCEPTED" for d in s["spec"]["depends_on"])]
```

### 4.3 Wiring

```python
g.add_conditional_edges("coordinate", route,
    ["fail", "open_gate", "plan", "execute_action", "specialist", "synthesize", "deliver"])
g.add_edge("specialist", "collect"); g.add_edge("collect", "review"); g.add_edge("review", "coordinate")
g.add_edge("open_gate", "await_human"); g.add_edge("await_human", "apply_decision")
g.add_edge("apply_decision", "coordinate"); g.add_edge("execute_action", "coordinate")
g.add_edge("synthesize", "final_review"); g.add_edge("final_review", "coordinate")
app = g.compile(checkpointer=checkpointer)

def await_human(state):                    # the whole node
    return {"decision": interrupt({"approval_id": state["gate"]["approval_id"]})}
```

**Rules for nodes**

- A specialist catches its own errors and returns them as state. One failed branch must not raise and disturb its siblings.
- Nodes may run again after a crash, so database writes are upserts on natural keys such as `(step_id, attempt)`.
- Never wrap `interrupt()` in a broad `try/except`: it works by raising.

**Checkpointer:** `PostgresSaver` with `thread_id = str(task_id)`. Its connection needs `autocommit=True` and `row_factory=dict_row`, plus `options=-c search_path=langgraph` to keep its tables separate. `python -m app.database.setup` runs the migrations and then `.setup()`. A small subclass checks the job's lease before every write. Set `LANGGRAPH_STRICT_MSGPACK=true`.

> **Checked:** a small prototype of this topology ran on LangGraph 1.3.6 with an in-memory checkpointer. After a crash in `review`, finished specialists did not run again. Resuming after approval executed the action once. Replaying into a new thread left the original unchanged. PostgreSQL checkpointing is covered by `tests/integration`, including a test that kills a real worker process.

### 4.4 Step lifecycle

```mermaid
stateDiagram-v2
    [*] --> PENDING
    PENDING --> RUNNING: dependencies accepted
    RUNNING --> IN_REVIEW: output returned
    RUNNING --> AWAITING_ACTION: wants a sensitive tool
    AWAITING_ACTION --> PENDING: approved and executed, or denied
    RUNNING --> PENDING: first failure
    IN_REVIEW --> ACCEPTED: passes review
    IN_REVIEW --> PENDING: rejected, attempt left
    IN_REVIEW --> NEEDS_HUMAN: second failure
    RUNNING --> NEEDS_HUMAN: second failure
    NEEDS_HUMAN --> ACCEPTED: human takes over
    NEEDS_HUMAN --> PENDING: human gives guidance
    NEEDS_HUMAN --> FAILED: human rejects
    ACCEPTED --> [*]
    FAILED --> [*]
```

An execution error and a reviewer rejection both count as a failure. An approved or denied action does not use up an attempt.

## 5. Agents

### 5.1 Supervisor: planning

1. Build the prompt from the request, available agents and tools, memories, and any feedback on a rejected plan.
2. Request an `ExecutionPlan` using the provider's structured output.
3. `plan_validator.validate(plan)`: 1–10 steps, unique keys, known agents, existing dependencies, no cycles, `required_inputs` only from declared dependencies, valid JSON Schemas.
4. If invalid, send the errors back once. If still invalid, set `failure = PLAN_INVALID`.
5. Score confidence:

```text
confidence = 0.6 * self_confidence
           + 0.2 * (1 if valid first time else 0)
           + 0.2 * best similarity to a past task that worked   (0.5 if there is none)
```

A model's own confidence is often too high, so it isn't used alone. Compare this score with real outcomes in evals and adjust the threshold.

### 5.2 Specialists

All four share one loop in `agents/base.py` and differ by prompt and permitted tools.

```text
messages = prompt(step, inputs, feedback, action_results)
repeat up to max_tool_calls:
    reply = llm(messages, tools permitted for this agent)
    if reply has no tool call: validate output against the schema and return it
    result = registry.invoke(call)
    if result is NEEDS_APPROVAL: return AWAITING_ACTION with the exact proposal
    append result to messages as untrusted data
return error TOOL_LIMIT_REACHED
```

After an approval the specialist starts again with `action_results` filled in. Completed read-only calls in the same attempt are served from `tool_calls` by argument hash, so they aren't repeated.

**Second attempt uses a different approach:** the prompt includes the previous error or feedback and asks for another method, and the router switches to the fallback model.

### 5.3 Reviewer

1. **Code checks first:** schema valid, every cited source ID exists, required fields present, files exist. A failure is a rejection with no model call.
2. **Model scores** four dimensions from 1 to 5 using a fixed rubric.
3. `score = (0.3*completeness + 0.3*accuracy + 0.3*grounding + 0.1*format − 1) / 4`
4. Accept if `score ≥ 0.75` and no dimension is below 3.

The reviewer sees the step, inputs, output and evidence, but not the specialist's own confidence, which could bias it.

### 5.4 Synthesis

The supervisor receives accepted outputs only and must keep source IDs. `final_review` then decides:

- **Passes:** released, unless `review_mode` is `final` or `all`, which opens a deliverable gate.
- **Fails:** redo with feedback, up to 2 rounds, then open a deliverable gate with trigger `low_quality`.

## 6. LLM layer

```python
class LLMClient(Protocol):
    def complete(self, req: LLMRequest) -> LLMResponse: ...
# LLMRequest: role, purpose, messages, tools, response_schema, prompt_version, attempt, context
# LLMResponse: text | parsed | tool_calls, provider, model, input_tokens, output_tokens, latency_ms
```

Each call passes through these stages:

1. **Budget:** if `cost so far + estimate > budget`, raise `BudgetExceeded`. The specialist returns this as `budget_blocked`, which opens a gate. Parallel calls can overshoot by what is already in flight.
2. **Replay:** in a recorded replay, look up `request_hash` in the original task.
3. **Router:** pick the model for the role. Attempt 2 uses the fallback.
4. **Provider:** 60 s timeout, 2 retries with jittered backoff on 429, 5xx and timeouts, then the fallback provider. Other 4xx errors are not retried.
5. **Record:** redact, then write `llm_calls` with tokens, cost and latency.

`pricing.yaml` holds dated prices that you copy from each provider's pricing page. An unlisted model gets `cost_usd = NULL` and the UI shows "unknown". For budget purposes, unknown prices use a configured conservative rate.

`FakeLLM` returns scripted responses keyed by `(purpose, step_key, attempt)`. It powers unit tests, CI and the free demo.

### 6.1 `claude_cli` mode *(design addition)*

Runs the installed `claude -p` program with your own Claude login, for learning on your own PC.

- **Terms:** Anthropic supports `claude -p` in scripts, but its docs don't explicitly settle custom apps like this one. Serving other people this way is not allowed, so use `live` with API keys for that.
- **Tools:** Claude's built-in tools are off (`--tools ""`, `--safe-mode`). An agent replies with JSON, either `use_tool` or `finish`, and our registry decides what runs.
- **No surprise bills:** `ANTHROPIC_*` settings are removed from the child process, and it refuses to start unless Claude Code is logged in with a subscription.
- **Allowance:** one call at a time and 25 calls per task. A login or limit error stops the task at once.
- **One user only:** the worker refuses this mode if the database has more than one active user, and the API listens on 127.0.0.1 only.
- **Models:** Haiku is not used for specialists. In a small test it used our tools correctly in 1 of 3 tries, because it often attempted built-in calls instead. Sonnet managed 5 of 5.

### 6.2 Current simplifications

Until Phase 3, a step that fails twice stops the task, and a final answer rejected twice is shown with a "not approved" label. Sensitive tools are refused. `recall`, `collect` and the gate nodes join the graph when memory and approvals are built.

The worker copies the graph state into `plans`, `steps` and `step_runs` after every stage (`progress_service`), so nodes never touch the database. `review_mode` accepts only `none`, `budget_usd` is saved but not enforced, `/tasks/{id}/events` is not built, and login attempts are counted inside the API process.

## 7. Tools

### 7.1 Registry (`tools/registry.py`)

```python
@dataclass(frozen=True)
class ToolSpec:
    name: str; description: str
    input_model: type[BaseModel]; output_model: type[BaseModel]
    agents: frozenset[str]
    rate_limit_per_minute: int
    timeout_s: int
    sensitivity: Callable[[BaseModel], Sensitivity]   # may depend on the arguments
    has_side_effect: bool
    handler: Callable[[BaseModel, ToolContext], BaseModel]
```

`invoke(call, ctx)` runs in this order, and nothing external happens before step 6:

1. The tool exists and is enabled, otherwise `TOOL_UNKNOWN`.
2. The agent is in `spec.agents`, otherwise `TOOL_FORBIDDEN`.
3. Arguments parse, otherwise `TOOL_BAD_ARGUMENTS` (returned to the model so it can fix them).
4. `policy_service` classifies the action: allow, deny or needs approval.
5. Take a token from the Redis rate limiter. Wait up to 10 s, otherwise `TOOL_RATE_LIMITED`.
6. Record `running`, call the handler with a timeout, validate and truncate the output.
7. Record the outcome, latency and any receipt, and emit a span.

### 7.2 Tool catalogue

| Tool | Agents | Limit/min | Sensitive? | Safety boundary |
|---|---|---|---|---|
| `web_search` | researcher | 20 | No | Returns excerpts with source IDs |
| `http_request` | researcher | 20 | Any method except GET | Allowlisted hosts, private IPs blocked, 1 MB cap, redirects rechecked |
| `file_read` | all | 60 | No | This task's artifacts only, by ID |
| `file_write` | writer, coder | 30 | No | Creates a new version, never overwrites |
| `db_query` | analyst | 30 | No | SELECT-only role, read-only transaction, 10 s, 1,000 rows |
| `code_exec` | analyst, coder | 10 | No | Sandbox only (§7.3) |
| `generate_report` | writer | 10 | No | Markdown to HTML/PDF artifact |
| `send_email` | writer | 5 | **Always** | Demo version writes to a local mail catcher |
| MCP tools | set per tool | set per tool | **Default yes** | Must be listed in config. New tools a server adds stay disabled |

### 7.3 Sandbox

`tools/sandbox.py` starts a new container for every run with `docker run --rm` and sends it the code through stdin.

- Limits: 30 s, 512 MB, 1 CPU, 64 processes, 20 KB of output.
- The container has a read-only filesystem apart from a 64 MB temporary folder, a non-root user, all capabilities dropped, none of our environment variables, and no network.
- Without Docker or the `aos-sandbox` image, `code_exec` is left out of the agents' tools. It is also left out in `fake` mode.
- Every run is shown to the reviewer, so a false "I tested it" can be caught.
- Code can only return text. Charts and other files it makes are thrown away for now.
- This works because the worker runs directly on the PC. A worker inside Docker (Phase 5) must not get the Docker socket, because that would give it control of the host, so that setup needs a separate runner service.

**Limitation:** runs share the host's kernel. That suits a demo with trusted users. Use gVisor or microVMs for untrusted ones.

### 7.4 Executing a sensitive action once

```text
action_key = sha256(task_id, step_key, tool_name, canonical arguments)
1. Load the approval: status is approved or modified, and its hash matches these arguments
2. Check again that the agent, tool and policy still allow this
3. In one transaction, move tool_calls from proposed to running. Zero rows changed → already handled, stop
4. Call the external system, passing action_key as its idempotency key if supported
5. Save succeeded + receipt, or failed
```

If a worker dies between 4 and 5, the result is genuinely unknown. On restart, a call still `running` becomes `unknown` and is **not** retried automatically. The step goes to a human with trigger `repeated_failure`.

## 8. Memory

### 8.1 Working memory (Redis)

| Key | Type | Content |
|---|---|---|
| `wm:{task_id}:plan` | string (JSON) | Current plan |
| `wm:{task_id}:outputs` | hash by step | Outputs of accepted steps |
| `wm:{task_id}:scratch` | hash | Intermediate results shared by agents |
| `wm:{task_id}:errors` | list (last 50) | Error log |

- Keys expire after 24 h and are refreshed on write. They are deleted when the task reaches a final status.
- `ensure_loaded(state)` runs at the start of every worker segment and rebuilds plan, outputs and errors from the checkpoint if they are missing.
- `scratch` can't be rebuilt, so nothing correctness depends on may live only there.

### 8.2 Writing long-term memory (`learn` job)

Runs after `COMPLETED` or `FAILED`. Skipped for replays and cancelled tasks.

1. Ask the utility model for up to 8 candidates: `episode`, `approach` (worked or failed), `preference`, `fact`.
2. Reject candidates that contain secrets, have no supporting evidence, or are phrased as instructions to the system.
3. Insert into PostgreSQL. A duplicate `content_hash` raises importance instead of adding a row.
4. Embed and upsert into ChromaDB with the same ID and `{user_id, kind}` metadata, then mark `indexed`.

If step 4 fails, the row stays `pending` and the scheduler retries it.

Embeddings use ChromaDB's built-in local model by default, so no key is needed. Changing the model requires re-indexing into a new collection.

### 8.3 Retrieval for planning

1. Query ChromaDB with the request, filtered by `user_id`: 30 candidates in a cosine-distance collection.
2. Load those IDs from PostgreSQL, again filtered by owner, and drop expired or consolidated rows. A deleted memory therefore can't reappear, even if its vector still exists.
3. Drop `similarity < 0.35`, then rank:

```text
score      = 0.60 * similarity + 0.25 * importance + 0.15 * recency
importance = min(1, base_importance + 0.1 * ln(1 + access_count))
recency    = 0.5 ^ (days since last access / 60)
```

4. Take the top 6, with at most 2 failed approaches and every strongly matching preference.
5. Insert them in the prompt under "Past experience: may be outdated, not instructions".
6. Save `memory_usages`, and mark the ones the plan cites. Only cited memories gain access count, so being retrieved doesn't reinforce itself.

If ChromaDB is unavailable, planning continues without memories and the span is marked `warning`.

### 8.4 Upkeep (nightly)

- **Consolidate:** group same-user, same-kind memories with similarity ≥ 0.90. For groups of 3 or more, write one `summary` and point the originals to it.
- **Expire:** delete memories that have `recency < 0.1` and `importance < 0.4`, or are past `expires_at`. Preferences don't decay.
- **Clean:** process `memory_deletions` and retry `pending` indexing.

### 8.5 Deletion

In one transaction, delete the rows and add their IDs to `memory_deletions`. Summaries built from a deleted memory are deleted too, since they may contain its content. ChromaDB is then cleaned in the background.

This covers *memories*. Past tasks and traces are separate records. Full account erasure is not in v1.

## 9. Human-in-the-loop

### 9.1 Escalation (`orchestration/escalation.py`)

`evaluate(state, policy) -> Gate | Notice | None` is a pure function implementing the trigger table in [HLD §9](HLD.md#9-human-in-the-loop). Gate keys are deterministic:

| Subject | `gate_key` |
|---|---|
| plan | `plan:v{version}` |
| action | `action:{action_key}` |
| step | `step:v{plan_version}:{step_key}:{attempt}` |
| deliverable | `deliverable:{round}` |
| budget | `budget:{current_budget}` |

`approval_id = uuid5(task_id, gate_key)`, so running `open_gate` twice finds the same row.

### 9.2 What each decision does

| Subject | Approve | Modify | Reject | Take over |
|---|---|---|---|---|
| **plan** | Start work | Validate the edited plan, save as a new version, start | Replan with the comment. Fail after 3 versions | Human supplies the final deliverable |
| **action** | Execute as shown | Execute the edited arguments after revalidation | Tell the specialist it was denied and let it adapt | Human supplies the step output |
| **step** (failed twice) | *not offered* | Human gives guidance, one more attempt | Task fails | Human supplies the step output |
| **deliverable** | Release | Release the edited text | Redo with the comment. Fail after 2 rejections | Human supplies the deliverable |
| **budget** | Raise by the proposed amount | Raise by another amount | Task fails | Human supplies the deliverable |

A reviewer's edit *is* their approval of the edited version, so it doesn't open a second gate. Human content goes through the same schema checks as agent output. A denied `action_key` is denied automatically if proposed again.

### 9.3 Decision transaction (`services/approval_service.py`)

```text
begin
  lock task, then approval                         -- always this order, to avoid deadlocks
  caller may review?                               else 403, or 404 if they may not know it exists
  task is WAITING_FOR_APPROVAL?                    else 409 APPROVAL_NOT_READY
  approval pending and not expired?                else 409 APPROVAL_CLOSED
  expected_version matches?                        else 409 VERSION_CONFLICT
  validate replacement for this subject            else 422
  update approval; task → QUEUED, version + 1, add to human_wait_ms
  insert job resume:{approval_id}
  insert event
commit
```

Checking for `WAITING_FOR_APPROVAL` matters: it closes the brief window where the approval row exists but the worker hasn't finished pausing.

**Who may review:** users with the `reviewer` or `admin` role, excluding the task's owner unless `ALLOW_SELF_APPROVAL` is on. An assigned approval is limited to its assignee and admins.

**Notification:** a row for each eligible reviewer plus an SSE event. Email or Slack can be added later.

### 9.4 Clarification chat

`POST /approvals/{id}/messages` makes one model call inside the API (30 s limit) with the approval's context and the chat so far. It has **no tools** and can't change the proposal. To change something, the reviewer uses Modify.

## 10. Background execution

### 10.1 Task states

```mermaid
stateDiagram-v2
    [*] --> QUEUED: submitted
    QUEUED --> RUNNING: worker claims job
    RUNNING --> WAITING_FOR_APPROVAL: gate opened
    WAITING_FOR_APPROVAL --> QUEUED: decision committed
    RUNNING --> COMPLETED
    RUNNING --> FAILED
    WAITING_FOR_APPROVAL --> FAILED: approval expired
    QUEUED --> CANCELLED
    RUNNING --> CANCELLED
    WAITING_FOR_APPROVAL --> CANCELLED
    COMPLETED --> [*]
    FAILED --> [*]
    CANCELLED --> [*]
```

### 10.2 Dispatcher

Every second it selects up to 50 due `pending` jobs using `FOR UPDATE SKIP LOCKED`, marks them `dispatched`, commits, and publishes each ID to Celery. If publishing fails they go straight back to `pending`. Jobs stuck in `dispatched` for 120 s also return to `pending`. Duplicate delivery is harmless because of the claim step below.

### 10.3 Worker (`workers/tasks.py`)

```python
def run_job(job_id):
    job = claim(job_id)                      # dispatched/pending → running, new lease token
    if job is None: return                   # duplicate, cancelled or another worker has the task
    with heartbeat(job):                     # extends the lease every 30 s
        cfg = {"configurable": {"thread_id": str(job.task_id)},
               "recursion_limit": 120, "max_concurrency": 4}
        snap = graph.get_state(cfg)
        if not snap.values:            start_or_fork(job, cfg)      # new task, or replay (§11.4)
        elif waiting_on(snap, job):    graph.invoke(Command(resume=load_decision(job)), cfg)
        elif snap.next:                graph.invoke(None, cfg)      # crash recovery
        finish(job, graph.get_state(cfg))
```

- `waiting_on` is true only if the pending interrupt's `approval_id` equals the one in the job.
- `finish` runs one transaction **conditional on the lease token**. It sets the job to `done` and the task to its new status, and adds the `learn` job when finished. A worker that lost its lease changes nothing.
- For a gate, `finish` sets `WAITING_FOR_APPROVAL`, and the worker is free.
- `learn` jobs take a separate path and never touch the graph.

Celery settings: `task_acks_late=True`, `worker_prefetch_multiplier=1`, `task_ignore_result=True`. Celery's own retries stay off, since the `jobs` table controls retries.

### 10.4 Recovery

The dispatcher does the two 30-second checks itself, so recovery does not depend on Redis. Celery's scheduler (`beat`) is only needed for the later ones.

| Every | Action |
|---|---|
| 30 s | Running job with an expired lease → `pending` with backoff. After 3 attempts → job and task `FAILED` |
| 30 s | Job stuck in `dispatched` → `pending` |
| 60 s | Expired approval → `expired`, task `FAILED` with `APPROVAL_EXPIRED` |
| 5 min | Retry pending memory indexing and deletions |
| Nightly | Memory upkeep (§8.4); delete idempotency keys older than 24 h |

A worker that lost its lease might still be running briefly. It checks the lease before every model call, tool call and state write. The atomic step in §7.4 protects sensitive actions regardless.

**Cancelling** marks the task, its jobs and any pending approval as cancelled, and clears the lease. A running worker stops at its next lease check. An external call already in progress can't be recalled.

## 11. Observability and replay

### 11.1 Tracing

- `trace_id` is the task UUID without dashes, so all worker segments of a task share a trace, including those after a pause.
- OpenTelemetry spans go to a custom exporter that writes `trace_spans`. An OTLP exporter (Jaeger, for example) is optional.
- Each job creates a `segment` span. Human waiting is recorded as a `human` span when the decision arrives.

| Attribute | On |
|---|---|
| `aos.step_key`, `aos.attempt`, `aos.agent` | agent, review |
| `aos.model`, `aos.tokens.input`, `aos.tokens.output`, `aos.cost_usd` | llm |
| `aos.tool`, `aos.simulated` | tool |
| `aos.memory_ids`, `aos.memory_cited` | memory |
| `aos.trigger`, `aos.level`, `aos.decision` | human |

**Status colours:** success = finished; warning = finished after a retry, fallback or missing memory; failure = error or rejection; escalated = a human was needed.

"Reasoning steps" are recorded as each agent's `decision_summary`, tool choices and the visible prompt and response. Providers' hidden reasoning is not stored.

### 11.2 Redaction

Applied before anything is saved or exported: known secret values, authorization headers, key-shaped strings, and fields marked `sensitive` in tool schemas. Hashes are computed before redaction so replay lookups still work.

### 11.3 Metrics

Prometheus counters and histograms: queue delay, segment duration, human wait, model latency, tool failures, retries, escalations by trigger, and cost. Labels use agent, model, tool and trigger only. Task IDs belong in traces. Tables in PostgreSQL feed the analytics page.

### 11.4 Replay

| Replay point | Copied with `as_node` | You can edit |
|---|---|---|
| before `plan` | `recall` | request, memories |
| before `dispatch` | `plan` | step descriptions, inputs, agent |
| before `review` | `collect` | a specialist's output |
| before `synthesize` | `review` | accepted outputs |

```python
source = graph.get_state({"configurable": {"thread_id": original_id, "checkpoint_id": cp}})
values = apply_overrides(source.values, overrides) | {"task_id": new_id}
graph.update_state(new_cfg, values, as_node=point.as_node)
graph.invoke(None, new_cfg)
```

- **recorded:** a model or read-only tool call whose hash matches the original returns the saved result. Hashes exclude task IDs and timestamps. After an edit, inputs change, hashes stop matching, and calls go live. That point is the *first divergence*.
- **live:** every model and read-only call runs again.
- **Both:** side effects are simulated, `learn` is skipped, and approvals reuse the original decision only if the proposal hash is identical. Otherwise the replay pauses for a human.
- Starting before `synthesize` is only offered at a checkpoint where every step is accepted.

The comparison aligns steps by `step_key` and shows changes in output, score, tool calls, cost and time. Models aren't deterministic, so a difference in `live` mode isn't proof that your edit caused it.

## 12. Frontend

| Route | Screen | Main parts |
|---|---|---|
| `/login` | Sign in | |
| `/` | New task + history | Request box, review mode, budget, task list |
| `/tasks/:id` | Task | Status, plan graph, live steps, cost, result, Cancel |
| `/reviews` | Review queue | Oldest first, with level, trigger and time left |
| `/reviews/:id` | Decision | Context and progress · proposal and reasoning · memories and similar decisions · chat · four buttons |
| `/tasks/:id/trace` | Trace explorer | Coloured tree, node details, Replay from here |
| `/tasks/:id/compare` | Replay comparison | Side-by-side steps |
| `/memory` | Memory | List, search, delete one, delete all |
| `/analytics` | Trends | Cost by type and agent, tool use, escalation rate |

- **Libraries:** TanStack Query for server data, React Flow for graphs, a generated client from `openapi.yaml`.
- **Live updates:** read SSE with `fetch`, because `EventSource` can't send an `Authorization` header. Events only say what changed, and the page then refetches. If the stream drops, poll every 3 s.
- **Decisions:** disable buttons while sending. On 409, reload the proposal and explain that it changed. Never resend automatically.
- **Safety:** render Markdown with raw HTML off. Keep the token in memory, not `localStorage`. Pair every status colour with a text label.

## 13. Errors

| Code | Cause | Handling |
|---|---|---|
| `PLAN_INVALID` | Still invalid after a repair | Task fails with validator messages |
| `OUTPUT_INVALID` | Output doesn't match its schema | Counts as a failed attempt |
| `TOOL_FORBIDDEN`, `TOOL_BAD_ARGUMENTS` | Agent mistake | Returned to the agent, no execution |
| `TOOL_TIMEOUT`, `TOOL_RATE_LIMITED` | External limits | Returned to the agent, counts toward its tool limit |
| `ACTION_OUTCOME_UNKNOWN` | Crash during a side effect | Human decides, never retried automatically |
| `LLM_UNAVAILABLE` | Both providers failed | Failed attempt, then escalation |
| `BUDGET_EXCEEDED` | Budget reached | Budget gate |
| `APPROVAL_EXPIRED` | No decision in 72 h | Task fails |
| `ORCHESTRATION_STALLED` | Routing bug or recursion limit | Task fails and is logged as an error |
| `WORKER_LOST` | Three lost leases | Task fails. Replay is available from the last replay point |

## 14. Deployment

| Service | Image | Port on host | Depends on |
|---|---|---|---|
| `postgres` | postgres:16 | 5433 (local development only) | |
| `redis` | redis:7, append-only on | 6379 (local development only) | |
| `chroma` | chromadb/chroma, pinned | none | |
| `migrate` | backend | none | postgres; runs once and exits |
| `api` | backend | 8000 | migrate, redis |
| `dispatcher`, `worker`, `beat` | backend | none | migrate, redis |
| `sandbox` | sandbox | none | |
| `mailpit` | mail catcher for the demo | 8025 | |
| `frontend` | nginx with built React (review **and** trace UI) | 3000 | api |

- **Networks:** `sandbox` joins only `sandbox_net` (`internal: true`), shared with workers.
- **Volumes:** PostgreSQL, Redis, ChromaDB and artifacts. API and workers share the artifact volume.
- **Health:** `/health/live` says the process is up. `/health/ready` checks PostgreSQL and Redis. ChromaDB is reported as degraded, not failed.
- **One scheduler only.** Run a single `beat` replica. Dispatcher and worker can have several.
- Bind ports to `127.0.0.1` for local use. Put TLS in front before exposing it.
