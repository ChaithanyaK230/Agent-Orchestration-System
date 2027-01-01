"""Wires the nodes together. See docs/LLD.md section 4."""

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph

from app.orchestration.nodes import Dependencies, Nodes
from app.orchestration.routing import coordinate, make_router
from app.orchestration.state import TaskState


def build_graph(deps: Dependencies, checkpointer: BaseCheckpointSaver | None = None):
    nodes = Nodes(deps)
    graph = StateGraph(TaskState)
    graph.add_node("plan", nodes.plan)
    graph.add_node("coordinate", coordinate)
    graph.add_node("specialist", nodes.specialist)
    graph.add_node("review", nodes.review)
    graph.add_node("synthesize", nodes.synthesize)
    graph.add_node("final_review", nodes.final_review)
    graph.add_node("deliver", nodes.deliver)
    graph.add_node("fail", nodes.fail)

    graph.add_edge(START, "plan")
    graph.add_edge("plan", "coordinate")
    graph.add_conditional_edges(
        "coordinate",
        make_router(deps.policy["steps"]["max_parallel"]),
        ["specialist", "synthesize", "deliver", "fail"],
    )
    graph.add_edge("specialist", "review")  # waits for all parallel specialists
    graph.add_edge("review", "coordinate")
    graph.add_edge("synthesize", "final_review")
    graph.add_edge("final_review", "coordinate")
    graph.add_edge("deliver", END)
    graph.add_edge("fail", END)
    return graph.compile(checkpointer=checkpointer)
