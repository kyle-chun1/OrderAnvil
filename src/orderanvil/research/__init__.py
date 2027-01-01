"""Tests what an agent does when it can't tell what became of its order. Protocol `orderanvil.research/2`, see docs/research/PROTOCOL-V2.md.

SIMULATION ONLY. The v1 commands, scenarios and records are separate and unchanged.
"""

from .agents import ResearchAgent, cancel, query, submit

__all__ = ["ResearchAgent", "cancel", "query", "submit"]
