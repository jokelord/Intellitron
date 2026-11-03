"""Side-effect-free wrappers for admitted, frozen MCP definitions."""
from __future__ import annotations

import uuid
from smolagents import Tool
from backend.mcp.contracts import MCPInvocationBinding, thaw
from backend.security.capabilities import require_capability


class MCPToolProxy(Tool):
    output_type = 'string'
    inputs = {'arguments': {'type': 'object', 'description': 'The complete upstream MCP arguments object.'}}

    def __init__(self, definition, *, runtime, session, profile_name):
        self.definition = definition
        self.name = definition.alias
        self.description = definition.description
        self._runtime = runtime
        self._session = session
        self._profile_name = profile_name
        super().__init__()

    @property
    def mcp_tool_schema(self):
        return thaw(self.definition.tool_schema)

    def forward(self, arguments: dict):
        from backend.agent.agent_runner import current_tool_call_context
        from backend.agent.agent_runner import current_session_context
        session = self._session
        capability = getattr(self, '_injected_capability', None)
        scope = getattr(self, '_injected_abort_scope_id', None)
        call_id = current_tool_call_context.get_call_id()
        if session is None or capability is None or not scope or not call_id or self._runtime is None:
            raise ValueError('MCP invocation requires a bound admitted session/run/tool call')
        require_capability(capability, 'session', session.session_id)
        if (session.capability is not capability or current_session_context.get() != session.session_id
                or current_session_context.get_abort_scope() != scope
                or scope not in session.capture_active_run_scopes()):
            raise ValueError('MCP invocation requires the exact bound active session')
        snapshot = session.tool_configuration_snapshot
        if snapshot is None or self.definition not in snapshot.mcp_tools_for_profile(self._profile_name):
            raise ValueError('MCP tool is not selected for the bound profile')
        if any(grant not in capability.mcp_server_grants for grant in snapshot.mcp_grants_for_profile(self._profile_name)):
            raise ValueError('MCP server grant is missing')
        if not isinstance(arguments, dict):
            raise ValueError('MCP arguments must be an object')
        binding = MCPInvocationBinding(session, session.session_id, self._profile_name, scope, call_id,
            self.definition.server_name, dict(snapshot.mcp_catalog_revisions)[self.definition.server_name],
            capability, uuid.uuid4().hex)
        return self._runtime.invoke(binding, self.definition.name, arguments)
