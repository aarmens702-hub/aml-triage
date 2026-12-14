"""Mailo v2 investigation assistant (Phase 2B): case lead + specialists on the Claude Agent SDK.

ML triages, agents investigate and draft, a human decides. No agent can clear, close or file.
See docs/assistant.md.
"""

from aml_triage.assistant.orchestrator import CaseResult, Orchestrator, investigate

__all__ = ["CaseResult", "Orchestrator", "investigate"]
