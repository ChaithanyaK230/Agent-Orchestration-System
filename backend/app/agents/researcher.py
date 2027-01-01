from app.agents.base import AgentDefinition

RESEARCHER = AgentDefinition(
    name="researcher",
    description="Finds facts with sources.",
    needs_sources=True,
)
