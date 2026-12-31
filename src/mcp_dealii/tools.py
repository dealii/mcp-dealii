"""Transport-independent tool handler interface placeholder for M04/M05."""

from typing import Any, Protocol


class ToolHandler(Protocol):
    def __call__(self, arguments: dict[str, Any]) -> dict[str, Any]: ...


def tool_registry() -> dict[str, ToolHandler]:
    """Return implemented read-only handlers once M04/M05 supply them."""
    return {}
