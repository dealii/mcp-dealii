"""M05 MCP SDK adapter boundary; no server is exposed by M00."""

from .tools import ToolHandler


def build_server(handlers: dict[str, ToolHandler]):
    """Build an SDK server with an explicit handler allowlist (M05)."""
    raise NotImplementedError("MCP transport is implemented in M05")
