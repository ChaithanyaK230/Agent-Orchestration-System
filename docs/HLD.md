# High-Level Design: Agent Orchestration System

> Source: *BASWE 15 AI Engineering Projects Guide*, **Project 15** (pp. 44–48).
> Every requirement in the guide is mapped to this design in [BUILD-PLAN.md §5](BUILD-PLAN.md#5-traceability-matrix).
> Items marked **(design addition)** are not in the PDF. They are decisions needed to make the system complete.

## 1. Purpose

A user submits a complex task in plain English. The system:

1. **Plans** it: a supervisor agent breaks it into subtasks with dependencies.
2. **Executes** it: specialist agents do the subtasks, in parallel where possible, using real tools.
3. **Checks** it: a reviewer agent scores every output and sends weak work back.
4. **Escalates** it: a human decides when confidence is low or an action is sensitive.
5. **Remembers** it: lessons from each task improve later plans.
6. **Explains** it: every decision can be traced, priced and replayed.

**The central rule: models propose, code decides.** Models plan, write and judge quality. Permissions, ordering, retry limits, budgets and approvals are ordinary code that no prompt can override.

**Out of scope for v1:** multiple organizations, billing, Kubernetes, voice or mobile clients, and agents that create other agents.

## 2. Quality goals

These are design targets to measure against, not measured results.

| Goal | Target |
|---|---|
| No lost work | A committed task survives a restart of any service |
| No repeated side effects | A sensitive action runs at most once per approval. If the outcome is unknown, a human decides |
| Fast submission | `POST /tasks` responds in under 300 ms (p95). No model call is made in the request |
| Cheap waiting | A task waiting for a human uses no worker |
| Bounded cost | Every task has a budget. Overshoot is limited to calls already in flight |
| Explainable | Any final answer can be traced to its plan, prompts, tool calls and approvals |

## 3. Tech stack

| Component | Choice | Why |
|---|---|---|
| Language | Python 3.11+ | Set by the guide |
| Orchestration | LangGraph 1.3+ | State machine with checkpoints and human interrupts |
| LLM providers | Anthropic + OpenAI, plus a fake provider | Multi-model routing. The fake one gives free, repeatable tests |
| Tools | Custom registry + MCP client | One policy check for built-in and external tools |
| Working memory | Redis | Fast store shared by a task's agents |
| Long-term memory | PostgreSQL + ChromaDB | PostgreSQL holds the truth, ChromaDB makes it searchable |
| API | FastAPI | Typed contracts, streaming |
| Queue | Celery + Redis | Runs tasks outside the HTTP request |
| UI | React + TypeScript | Your repo already has a React layout. It covers review and trace screens |
| Tracing | OpenTelemetry | Named by the guide |
| Packaging | Docker Compose | Whole system starts with one command |

## 4. System context

```mermaid
flowchart LR
    U([Requester]) -->|submits tasks, reads results| SYS[Agent Orchestration System]
    H([Reviewer]) -->|approves, modifies, rejects, takes over| SYS
    D([Developer / admin]) -->|inspects traces, replays, costs| SYS
    SYS -->|prompts| LLM[Anthropic / OpenAI]
    SYS -->|queries| WEB[Web search and allowlisted APIs]
    SYS -->|tool protocol| MCP[MCP servers]
```

## 5. Container architecture

```mermaid
flowchart TB
    subgraph Browser
        UI[React app<br/>tasks · review queue · trace explorer · memory]
    end
    subgraph App["Application services (one Python codebase)"]
        API[API<br/>FastAPI]
        DIS[Dispatcher<br/>publishes due jobs]
        WRK[Celery workers<br/>run the LangGraph graph]
        BEAT[Scheduler<br/>expiry, recovery, memory upkeep]
    end
    subgraph Data
        PG[(PostgreSQL<br/>source of truth<br/>+ checkpoints)]
        RD[(Redis<br/>queue · working memory · rate limits)]
        CH[(ChromaDB<br/>memory vectors)]
        FS[(Artifact volume)]
    end
    SBX[Sandbox<br/>no internet, no secrets]
    EXT[LLM providers · search · MCP]

    UI -->|REST + SSE| API
    API --> PG
    API -->|clarifying chat| EXT
    DIS -->|claims jobs| PG
    DIS -->|job id| RD
    RD --> WRK
    WRK --> PG
    WRK --> RD
    WRK --> CH
    WRK --> FS
    WRK -->|code to run| SBX
    WRK --> EXT
    BEAT --> PG
    BEAT --> CH
```

| Service | Owns | Must not do |
|---|---|---|
| API | Authentication, validation, committing tasks and decisions | Run the graph |
| Dispatcher | Moving committed jobs to Redis | Hold state in memory |
| Worker | Running the graph, tools and memory extraction | Decide who has permission by asking a model |
| Scheduler | Expired approvals, dead workers, memory decay | Execute agent work |
| Sandbox | Running generated Python | Reach the internet, database or any secret |

**If a data store fails:** losing Redis delays work but loses none of it. Losing ChromaDB means planning without memories until the index is rebuilt from PostgreSQL. PostgreSQL is the only store that needs backups, together with the artifact volume.

## 6. Agent hierarchy

```mermaid
flowchart TB
    SUP["Supervisor<br/>plans, delegates, synthesizes"]
    SUP --> RES["Researcher<br/>web_search · http_request · file_read"]
    SUP --> ANA["Analyst<br/>db_query · code_exec · file_read"]
    SUP --> WRI["Writer<br/>file_read · file_write · generate_report · send_email"]
    SUP --> COD["Coder<br/>code_exec · file_read · file_write"]
    RES & ANA & WRI & COD --> REV["Reviewer<br/>no tools"]
    REV -->|accepted output| SUP
    REV -.->|rejected with feedback| RES & ANA & WRI & COD
    HUM([Human]) -.->|decides at gates| SUP
```

Agents never talk to each other directly. Each receives an explicit input and returns a typed output, so every hand-off is visible and testable.

The reviewer runs on a **different provider** from the specialist when both keys are configured **(design addition)**: a model is more likely to miss its own kind of mistake.

## 7. Workflow

```mermaid
flowchart TD
    S([START]) --> IN[intake] --> RC[recall<br/>memories] --> PL[plan<br/>create + validate]
    PL --> CO{{coordinate<br/>code only}}
    CO -->|steps ready| SP["specialist × N<br/>in parallel"]
    SP --> CL[collect] --> RV[review] --> CO
    CO -->|human needed| OG[open_gate] --> AH[await_human<br/>PAUSE] --> AD[apply_decision] --> CO
    CO -->|action approved| EX[execute_action] --> CO
    CO -->|replan| PL
    CO -->|all steps accepted| SY[synthesize] --> FR[final_review] --> CO
    CO -->|released| DL[deliver] --> E([END])
    CO -->|cannot continue| FL[fail] --> E
```

This is the guide's flow (intake → planning → execution → review → synthesis → delivery). All its conditional edges go through a single node, `coordinate`. It contains no model call: it reads state and picks the next move from a fixed priority list, so routing can be unit tested exhaustively.

**Why the pause has its own node.** LangGraph restarts a node from its first line when it resumes. If a specialist paused halfway, its earlier model and tool calls would run again. Here specialists only *return* a request for approval; `await_human` does nothing but wait.

**Known trade-off:** parallel steps run in waves, and the next wave starts when the slowest step finishes. This is simple and predictable, at the cost of some idle time in uneven plans.

## 8. One task, end to end

```mermaid
sequenceDiagram
    actor U as User
    participant API
    participant PG as PostgreSQL
    participant D as Dispatcher
    participant W as Worker
    actor H as Reviewer
    U->>API: POST /tasks
    API->>PG: commit task + start job together
    API-->>U: 202 with task id
    D->>PG: claim due job
    D->>W: job id via Redis
    W->>PG: take lease, run graph, checkpoint each stage
    Note over W: a step wants to send an email
    W->>PG: save proposal, status WAITING_FOR_APPROVAL
    Note over W: worker is released
    H->>API: open review, ask questions, approve
    API->>PG: commit decision + resume job together
    D->>W: resume job
    W->>W: recheck proposal, send once, record receipt
    W->>PG: commit result, COMPLETED + learn job
    U->>API: GET /tasks/{id}/result
    W->>PG: extract lessons into memory
```

**Why jobs live in PostgreSQL first.** Writing to the database and then to Redis can fail in between, leaving a task nobody will run. Committing the job in the same transaction removes that gap (the *transactional outbox* pattern).

## 9. Human-in-the-loop

| Level | Meaning | Pauses? |
|---|---|---|
| **Notify** | Carry on, but tell the human | No |
| **Approve action** | Confirm one specific thing before it happens | Yes |
| **Approve plan** | Review the full plan before work begins | Yes |
| **Take over** | Human provides the output and agents stand down | Yes |

| Trigger | Condition (default) | Level |
|---|---|---|
| Low plan confidence | below 0.70 | Approve plan |
| Borderline plan confidence | 0.70 to 0.85 | Notify |
| Repeated failure | same step fails twice | Take over |
| Sensitive operation | money, deletion, external communication | Approve action |
| Low quality score | final deliverable below 0.75 | Approve action |
| User asked for review | `review_mode` is not `none` | Approve plan and/or approve deliverable |
| Budget exceeded **(design addition)** | next call would pass the task budget | Approve action |

Approval binds to an exact proposal through its version and hash. If the proposal changes, the approval no longer applies.

## 10. Memory

```mermaid
flowchart LR
    subgraph During["During one task"]
        ST[Graph state<br/>checkpointed] --> WM[(Redis working memory<br/>plan · outputs · errors)]
    end
    subgraph Across["Across tasks"]
        LE[learn job] --> MP[(PostgreSQL memories)] --> VC[(ChromaDB vectors)]
    end
    ST -->|task finished| LE
    VC -->|candidates| RK[check owner + rank] -->|top 6| PLN[planning prompt]
    MP --> RK
```

- **Working memory** is shared by one task's agents and cleared when it ends. It can be rebuilt from the checkpoint at any time.
- **Long-term memory** stores past tasks, approaches that worked *and failed*, preferences and facts. It scores importance, merges similar items, fades unused ones, and supports deletion by the user.
- Memories are advice, never authority. They cannot grant permissions or skip an approval.

## 11. Observability

Each task is one trace. Spans cover planning, model calls, tool calls, reviews, memory lookups and human decisions. The trace explorer draws them as a tree coloured by status, and clicking a node shows its prompt and response. Cost, tokens and latency roll up per agent, model, tool and task type.

**Replay** copies a saved checkpoint into a *new* task, optionally with edits, and runs from there. Steps that haven't changed reuse recorded responses. External side effects are always simulated. The two runs can then be compared.

## 12. Security

| Threat | Defence |
|---|---|
| Web page or file tells an agent what to do (prompt injection) | Tool output is passed as untrusted data. Role permissions and approvals are enforced in code |
| Agent uses a tool it shouldn't | Registry allowlist per agent. Denied before the handler runs |
| Generated code attacks the system | Separate sandbox: no internet, no secrets, non-root, CPU/memory/time limits |
| HTTP tool reaches internal services | Host allowlist, private addresses blocked, redirects rechecked |
| Generated SQL changes data | Separate read-only role, read-only transaction, timeout, row cap |
| One user sees another's work | Every query filtered by owner. Inaccessible records return 404 |
| Secrets leak into traces | Redaction before storage. Hidden model reasoning is never stored |

**Accepted risk:** a prompt injection can still degrade the *content* of an answer. Source citations, the reviewer and final approval reduce this but don't eliminate it.

## 13. Key decisions

| # | Decision | Alternative | Reason |
|---|---|---|---|
| 1 | One codebase, several processes | Microservice per agent | Same isolation where it matters, far less to operate |
| 2 | One Celery job runs a task's graph. Specialists run in parallel inside it | One Celery job per specialist | LangGraph already handles joining and checkpointing. Many tasks still spread across workers |
| 3 | One deterministic coordinator | A model picks the next node | Predictable, testable, cheaper |
| 4 | PostgreSQL is the truth, Redis and ChromaDB are rebuildable | Redis as main state | Restarts and evictions can't lose work |
| 5 | Pause in a dedicated node | Pause inside specialists | Avoids repeating model and tool calls |
| 6 | Learning is a separate job | Final graph step | A memory failure can't delay or fail a delivered answer |
| 7 | Replay creates a new task | Rewind the original | The original stays intact as evidence |

Decision 2 is an interpretation: the guide says "Celery workers (async specialists)". To scale single tasks across machines later, make each specialist its own job.

## 14. Scaling path

1. Add worker replicas. The database allows only one worker per task at a time.
2. Split queues, so `learn` jobs never delay user tasks.
3. Put PgBouncer in front of PostgreSQL and move artifacts to S3-compatible storage.
4. Run the sandbox under gVisor or a microVM before accepting code from untrusted users.
