"""Opt-in source verification, independent of semantic relevance. Direct queries never import the model stack."""
import os


def enabled():
    mode = os.getenv("MUSNAD_VERIFICATION", "off").strip().lower()
    if mode not in ("on", "off"):
        raise ValueError("MUSNAD_VERIFICATION must be on or off")
    return mode == "on"
