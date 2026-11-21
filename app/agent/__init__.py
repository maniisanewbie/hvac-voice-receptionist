"""Reasoning package with lazy exports to keep domain models importable alone."""

__all__ = ["AgentDependencies", "ConversationState", "create_agent", "process_user_message"]


def __getattr__(name):
    if name in {"create_agent", "process_user_message"}:
        from app.agent import agent
        return getattr(agent, name)
    if name in {"AgentDependencies", "ConversationState"}:
        from app.agent import dependencies
        return getattr(dependencies, name)
    raise AttributeError(name)
