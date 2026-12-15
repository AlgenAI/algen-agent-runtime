from __future__ import annotations

from algen_agent_runtime.exceptions.errors import ConfigurationError, ConflictError, NotFoundError
from algen_agent_runtime.tools.adapters import _RemoteTool
from algen_agent_runtime.tools.contracts import Tool
from algen_agent_runtime.tools.process import check_process_handler


class ToolRegistry:
    def __init__(self, *, offline: bool = False) -> None:
        """``offline`` (``network.mode: offline``) refuses a ``remote_tool`` that is not local:
        its requests do not pass the egress gate."""
        self._tools: dict[str, Tool] = {}
        self._offline = offline

    def register(self, tool: Tool) -> None:
        name = tool.definition.name
        if name in self._tools:
            raise ConflictError(f"tool {name!r} already registered")
        if self._offline and isinstance(tool, _RemoteTool) and not tool.is_local:
            raise ConfigurationError(
                f"network.mode is offline: remote tool {name!r} is not local; serve it on a "
                "loopback address, pass remote_tool(..., local=True) for a service you run, or "
                "set network.mode: online"
            )
        if tool.definition.execution == "process":
            check_process_handler(name, tool.handler)
        self._tools[name] = tool

    def get(self, name: str) -> Tool:
        try:
            return self._tools[name]
        except KeyError as exc:
            raise NotFoundError(f"tool {name!r} is not registered") from exc

    def list(self) -> tuple[Tool, ...]:
        return tuple(self._tools[name] for name in sorted(self._tools))
