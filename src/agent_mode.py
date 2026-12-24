"""Routing configuration shared by the lightweight CLI and retrieval pipeline."""

import os

DEFAULT_AGENT_MODE = "auto"
AGENT_ENV_VAR = "MUSNAD_AGENT"


def resolve_agent_mode(agent=None):
    """Resolve agent routing mode: ``'auto'``, ``'on'``, or ``'off'``."""
    raw = agent if agent is not None else os.environ.get(AGENT_ENV_VAR, DEFAULT_AGENT_MODE)
    if isinstance(raw, bool):
        return "on" if raw else "off"
    normalized = str(raw).strip().lower()
    if normalized == "":
        normalized = DEFAULT_AGENT_MODE
    if normalized == "auto":
        return "auto"
    if normalized in ("on", "true", "1", "yes"):
        return "on"
    if normalized in ("off", "false", "0", "no"):
        return "off"
    raise ValueError(
        f"Invalid {AGENT_ENV_VAR} value {raw!r}; expected 'auto', 'on', or 'off'."
    )


def resolve_agent_enabled(agent=None, question=None, retriever=None):
    """Resolve whether agent tool-calling is active (evaluating ``auto`` via router)."""
    mode = resolve_agent_mode(agent)
    if mode == "on":
        return True
    if mode == "off":
        return False
    if question is None:
        return False
    if getattr(retriever, "mode", None) == "adaptive":
        return retriever.route(question)["intent"] == "chain"
    try:
        from src.router import classify_intent
    except ImportError:
        from router import classify_intent
    return classify_intent(question, retriever=retriever) == "chain"
