"""Builds everything one task needs and runs it. Used by the terminal and the worker."""

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

from langgraph.checkpoint.memory import InMemorySaver

from app.core.config import load_yaml
from app.core.errors import AppError
from app.llm.cost_tracker import UsageTracker
from app.llm.fake import FakeLLM
from app.llm.providers import ClaudeCliClient, LLMClient
from app.llm.router import LLMCall, ModelRouter
from app.orchestration.graph import build_graph
from app.orchestration.nodes import Dependencies
from app.tools import sandbox
from app.tools.files import FileReadInput, FileStore, FileWriteInput
from app.tools.registry import ToolRegistry, ToolSpec
from app.tools.sandbox import CodeInput, CodeRunner, sandbox_is_ready
from app.tools.web_search import SearchInput, make_wikipedia_search, search_fixture


@dataclass(frozen=True)
class TaskRun:
    task_id: str
    state: dict[str, Any]
    usage: UsageTracker
    registry: ToolRegistry
    files: FileStore


def build_registry(
    search: Callable[..., dict[str, Any]] | None,
    run_code: CodeRunner | None = None,
    **hooks: Any,
) -> ToolRegistry:
    search_tools = [
        ToolSpec(
            name="web_search",
            description="Searches English Wikipedia. Returns article introductions.",
            input_model=SearchInput,
            agents=frozenset({"researcher"}),
            handler=search,
            rate_limit_per_minute=20,
            timeout_s=60,  # parallel researchers take turns
            gives_evidence=True,
        )
        for search in [search]
        if search
    ]
    code_tools = [
        ToolSpec(
            name="code_exec",
            description="Runs Python 3.13 with the standard library only and returns what it "
            "prints. No internet, 30 seconds, and every run starts empty.",
            input_model=CodeInput,
            agents=frozenset({"analyst", "coder"}),
            handler=run_code,
            rate_limit_per_minute=10,
            timeout_s=90,  # the sandbox has its own, shorter limits
        )
        for run_code in [run_code]
        if run_code
    ]
    return ToolRegistry(
        [
            *search_tools,
            *code_tools,
            ToolSpec(
                name="file_write",
                description="Saves a new text file for the user.",
                input_model=FileWriteInput,
                agents=frozenset({"writer", "coder"}),
                handler=lambda data, context: context.files.write(data.name, data.content),
            ),
            ToolSpec(
                name="file_read",
                description="Reads a file made earlier in this task, by its id.",
                input_model=FileReadInput,
                agents=frozenset({"researcher", "analyst", "writer", "coder"}),
                handler=lambda data, context: context.files.read(data.file_id),
                rate_limit_per_minute=60,
            ),
        ],
        **hooks,
    )


def make_client(
    mode: str, policy: dict[str, Any], *, calls_used: int = 0, fake_delay_s: float = 0
) -> LLMClient:
    if mode == "fake":
        return FakeLLM(delay_s=fake_delay_s)
    if mode == "claude_cli":
        limits = policy["claude_cli"]
        client = ClaudeCliClient(
            limits["max_calls_per_task"], limits["timeout_s"], calls_used=calls_used
        )
        client.check_login()
        return client
    raise AppError("MODE_NOT_AVAILABLE", f"LLM mode '{mode}' is not built yet.")


def build_dependencies(
    *,
    mode: str,
    policy: dict[str, Any],
    client: LLMClient,
    folder: Path,
    wikipedia_contact: str,
    emit: Callable[[str], None],
    guard: Callable[[], None] = lambda: None,
    on_llm_call: Callable[[LLMCall], None] = lambda call: None,
    run_code: CodeRunner | None = None,
    **registry_hooks: Any,
) -> Dependencies:
    """The same agent team for the terminal and the worker."""
    if mode == "fake":
        search = search_fixture
    elif wikipedia_contact:
        search = make_wikipedia_search(wikipedia_contact)
    else:
        search = None
        emit("Note: search is off. Set WIKIPEDIA_CONTACT in .env to turn it on.")
    if run_code is None and mode != "fake":
        if sandbox_is_ready():
            run_code = sandbox.run_code
        else:
            emit(
                "Note: agents cannot run code. Start Docker and build the sandbox once: "
                "docker build -t aos-sandbox sandbox"
            )
    models = load_yaml("models.yaml")[mode]
    return Dependencies(
        llm=ModelRouter(client, models, UsageTracker(), on_llm_call, guard),
        registry=build_registry(search, run_code, guard=guard, **registry_hooks),
        files=FileStore(folder),
        policy=policy,
        emit=emit,
    )


def run_task(
    request: str,
    *,
    mode: str,
    workspace: Path,
    emit: Callable[[str], None] = lambda message: None,
    client: LLMClient | None = None,
    wikipedia_contact: str = "",
    run_code: CodeRunner | None = None,
) -> TaskRun:
    """Run a task here and now, keeping progress in memory only. Used by the terminal."""
    request = request.strip()
    if not 1 <= len(request) <= 10_000:
        raise AppError("BAD_REQUEST", "The request must have 1 to 10,000 characters.")
    policy = load_yaml("policy.yaml")
    task_id = str(uuid4())
    deps = build_dependencies(
        mode=mode,
        policy=policy,
        client=client or make_client(mode, policy),
        folder=workspace / task_id,
        wikipedia_contact=wikipedia_contact,
        emit=emit,
        run_code=run_code,
    )
    graph = build_graph(deps, InMemorySaver())
    state = graph.invoke(
        {"task_id": task_id, "request": request},
        {
            "configurable": {"thread_id": task_id},
            "recursion_limit": policy["graph"]["recursion_limit"],
        },
    )
    return TaskRun(task_id, state, deps.llm.usage, deps.registry, deps.files)
