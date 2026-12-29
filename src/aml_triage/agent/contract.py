"""The tool contract shared by every MCP tool server (docs/case-and-tools.md, "Tool contract").

- **Results.** Every result carries both a text block and ``structuredContent``. A success is a
  JSON object, and its text is that object serialised (``MCPServer`` does this for a ``dict``
  return value). An error has ``isError: true``, its text is a plain message that says what to do
  next, and its ``structuredContent`` is ``{"error": <code>, "message": <the same text>}``.
- **Error codes.** ``invalid_argument`` (bad or missing argument, including schema validation),
  ``not_in_case`` (an account outside the case), ``too_large``, ``refused`` (the store refused,
  e.g. a sealed case), ``unknown_tool`` and ``internal_error``. A record that does not exist is
  not an error: lookups answer ``found: false``.
- **Output modes.** Tools with large results take ``response_format``: ``"detailed"`` (the
  default, unchanged) or ``"concise"`` (fewer fields per record; record ids and both account
  fields are always kept, so the gateway's case filter still sees every record).

``ContractServer`` is ``MCPServer`` with one change: a tool error (including argument validation,
which ``MCPServer`` raises before the tool runs) comes back as the structured error above, with
the tool's example call appended to ``invalid_argument`` messages.
"""

from __future__ import annotations

import logging
from typing import Annotated, Any, Literal

import mcp_types as types
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError
from pydantic import Field, ValidationError

log = logging.getLogger(__name__)

INVALID_ARGUMENT = "invalid_argument"
NOT_IN_CASE = "not_in_case"
TOO_LARGE = "too_large"
REFUSED = "refused"
UNKNOWN_TOOL = "unknown_tool"
INTERNAL_ERROR = "internal_error"
ERROR_CODES = (INVALID_ARGUMENT, NOT_IN_CASE, TOO_LARGE, REFUSED, UNKNOWN_TOOL, INTERNAL_ERROR)

DETAILED = "detailed"
CONCISE = "concise"
ResponseFormatArg = Annotated[
    Literal["detailed", "concise"],
    Field(
        description=(
            "'detailed' (default) = every field; 'concise' = tx_id, time, both accounts and the "
            "paid amount only, to save context. Use get_transaction / get_evidence for one "
            "record's full fields."
        )
    ),
]

# Fields a concise transaction record keeps (both accounts always, for the gateway's filter).
CONCISE_TX_FIELDS = (
    "tx_id",
    "timestamp",
    "from_account",
    "to_account",
    "amount_paid",
    "payment_currency",
    "memo",
)


class ContractError(ToolError):
    """A tool error with a contract error code."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def error_result(code: str, message: str) -> types.CallToolResult:
    """An error result: plain text message + ``{"error": code, "message": message}``."""
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=message)],
        structured_content={"error": code, "message": message},
        is_error=True,
    )


def concise_tx(rec: dict[str, Any]) -> dict[str, Any]:
    return {k: rec[k] for k in CONCISE_TX_FIELDS if k in rec}


class ContractServer(MCPServer):
    """``MCPServer`` whose tool errors follow the contract. ``examples`` maps a tool name to one
    example call, appended to that tool's ``invalid_argument`` messages."""

    def __init__(self, *args: Any, examples: dict[str, str] | None = None, **kw: Any):
        super().__init__(*args, **kw)
        self.examples = dict(examples or {})

    async def call_tool(self, name: str, arguments: dict[str, Any], context: Any = None) -> Any:
        try:
            return await super().call_tool(name, arguments, context)
        except UnexpectedToolError:
            log.exception("Tool %r raised an unexpected exception", name)
            return error_result(INTERNAL_ERROR, f"internal error in {name}; retrying will not help")
        except ToolError as exc:
            if self._tool_manager.get_tool(name) is None:
                return error_result(UNKNOWN_TOOL, f"unknown tool {name!r}")
            cause = exc.__cause__
            code, message = INVALID_ARGUMENT, str(cause if isinstance(cause, ToolError) else exc)
            if isinstance(cause, ContractError):
                code = cause.code
            elif isinstance(cause, ValidationError):
                # field names and pydantic's messages only, never the rejected values
                message = f"invalid arguments for {name}: " + "; ".join(
                    f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in cause.errors()
                )
        if code == INVALID_ARGUMENT and name in self.examples:
            message = f"{message}. Example call: {self.examples[name]}"
        return error_result(code, message)


def describe(summary: str, example: str) -> str:
    """A tool description: what it does, then one example call."""
    return f"{summary.strip()}\n\nExample: {example}"
