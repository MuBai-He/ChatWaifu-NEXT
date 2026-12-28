"""Character-agent orchestration isolated from providers and product Skills."""

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from chatwaifu_runtime.agent.tool_calling import AgentTurnOrchestrator


def __getattr__(name: str) -> Any:
    # The standalone material reader must start without loading the model stack.
    if name == "AgentTurnOrchestrator":
        from chatwaifu_runtime.agent.tool_calling import AgentTurnOrchestrator

        return AgentTurnOrchestrator
    raise AttributeError(name)


__all__ = ["AgentTurnOrchestrator"]
