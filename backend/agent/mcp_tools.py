"""Side-effect-free wrappers for admitted, frozen MCP definitions."""
from __future__ import annotations

import uuid
from dataclasses import replace
from smolagents import Tool
from backend.mcp.contracts import MCPInvocationBinding, MCPToolInvocationResult, thaw
from backend.mcp.config import MCPDisclosureConfig
from backend.mcp.catalog import validate_instance
from backend.mcp.disclosure import (
    GATEWAY_SCHEMAS, MCPDisclosureError, bounded_result, cursor_scope,
    disclosure_failure, next_cursor, page_offset, purpose_description,
)
from backend.security.capabilities import require_capability


class MCPGatewayTool(Tool):
    """Repository gateway bound to one immutable context/profile selection."""
    output_type = 'string'

    def __init__(self, *, runtime, session, profile_name):
        self._runtime = runtime
        self._session = session
        self._profile_name = profile_name
        self._snapshot = getattr(session, 'tool_configuration_snapshot', None)
        self._capability = getattr(session, 'capability', None)
        self._disclosure = getattr(self._snapshot, 'mcp_disclosure', None)
        if self._disclosure is None:
            self._disclosure = getattr(getattr(runtime, 'config', None), 'disclosure', MCPDisclosureConfig())
        super().__init__()

    @property
    def mcp_gateway_schema(self):
        return thaw(next(schema for schema in GATEWAY_SCHEMAS if schema['function']['name'] == self.name))

    def _validate_request(self, arguments):
        if not isinstance(arguments, dict):
            raise MCPDisclosureError('mcp_protocol_error', 'Gateway arguments must be an object.')
        try:
            validate_instance(self.mcp_gateway_schema['function']['parameters'], arguments)
        except ValueError as exc:
            raise MCPDisclosureError('mcp_protocol_error', str(exc)) from exc

    def _authority(self):
        session = self._session
        snapshot = self._snapshot
        capability = getattr(self, '_injected_capability', self._capability)
        if session is None or snapshot is None or capability is None:
            raise MCPDisclosureError('mcp_capability_denied', 'A bound admitted MCP context is required.')
        try:
            require_capability(capability, 'session', session.session_id)
        except Exception as exc:
            raise MCPDisclosureError('mcp_capability_denied', 'The bound session capability is unavailable.') from exc
        if (getattr(session, 'tool_configuration_snapshot', None) is not snapshot
                or getattr(session, 'capability', None) is not capability
                or self._capability is not capability
                or self._profile_name not in ('basic_agent', 'manager_agent')
                or getattr(session, 'current_agent_name', None) != self._profile_name):
            raise MCPDisclosureError('mcp_capability_denied', 'The exact bound context/profile is required.')
        grants = snapshot.mcp_grants_for_profile(self._profile_name)
        if any(grant not in capability.mcp_server_grants for grant in grants):
            raise MCPDisclosureError('mcp_capability_denied', 'A bound MCP server grant is missing.')
        return snapshot, capability, grants

    def _active_call(self):
        from backend.agent.agent_runner import current_session_context, current_tool_call_context
        snapshot, capability, grants = self._authority()
        session = self._session
        scope = getattr(self, '_injected_abort_scope_id', None)
        call_id = current_tool_call_context.get_call_id()
        if (getattr(self, '_injected_capability', None) is not capability or not scope or not call_id
                or current_session_context.get() != session.session_id
                or current_session_context.get_abort_scope() != scope
                or scope not in session.capture_active_run_scopes()):
            raise MCPDisclosureError('mcp_capability_denied', 'MCP invocation requires the exact active session/run/tool call.')
        return snapshot, capability, grants, scope, call_id

    def _target(self, server, name):
        snapshot, capability, grants = self._authority()
        if not isinstance(server, str) or not server or not isinstance(name, str) or not name:
            raise MCPDisclosureError('mcp_protocol_error', 'server and name must be non-empty exact strings.')
        grant = next((grant for grant in grants if grant.server_name == server), None)
        if grant is None:
            raise MCPDisclosureError('mcp_capability_denied', 'Server is not authorized for the bound profile.')
        if dict(snapshot.mcp_catalog_revisions).get(server) != grant.catalog_revision:
            raise MCPDisclosureError('mcp_catalog_changed', 'The frozen MCP catalog revision is inconsistent.')
        definition = next((tool for tool in snapshot.mcp_tools_for_profile(self._profile_name)
                           if tool.server_name == server and tool.name == name), None)
        if definition is None:
            raise MCPDisclosureError('mcp_tool_unknown', 'Exact tool name is absent from the frozen server catalog.')
        return definition, grant


class MCPBrowseTools(MCPGatewayTool):
    name = 'browse_tools'
    description = GATEWAY_SCHEMAS[0]['function']['description']
    inputs = {
        'server': {'type': 'string', 'nullable': True, 'description': 'Exact server ID, or omit for authorized servers.'},
        'cursor': {'type': 'string', 'nullable': True, 'description': 'Opaque next_cursor from this directory.'},
        'limit': {'type': 'integer', 'nullable': True, 'description': 'Positive page size within the configured limit.'},
    }

    def preflight(self, arguments: dict) -> None:
        self._validate_request(arguments)
        snapshot, _, grants = self._authority()
        limit = arguments.get('limit', self._disclosure.browse_page_size)
        if type(limit) is not int or not 0 < limit <= self._disclosure.browse_page_size:
            raise MCPDisclosureError('mcp_protocol_error',
                                     f'limit must be a positive integer at most {self._disclosure.browse_page_size}.')
        server = arguments.get('server')
        if server is not None and not any(grant.server_name == server for grant in grants):
            raise MCPDisclosureError('mcp_capability_denied', 'Server is not authorized for the bound profile.')
        scope = cursor_scope(identity=self._session, profile_name=self._profile_name,
                             snapshot=snapshot, server=server, grants=grants)
        count = len(grants) if server is None else sum(
            tool.server_name == server for tool in snapshot.mcp_tools_for_profile(self._profile_name))
        page_offset(arguments.get('cursor'), scope, count)

    def forward(self, server: str | None = None, cursor: str | None = None, limit: int | None = None):
        try:
            self.preflight({key: value for key, value in {'server': server, 'cursor': cursor, 'limit': limit}.items()
                            if value is not None})
            snapshot, _, grants, _, _ = self._active_call()
            if limit is None:
                limit = self._disclosure.browse_page_size
            scope = cursor_scope(identity=self._session, profile_name=self._profile_name,
                                 snapshot=snapshot, server=server, grants=grants)
            if server is None:
                entries = [{'name': grant.server_name, 'available': True,
                            'catalog_revision': grant.catalog_revision} for grant in grants]
                revision = snapshot.catalog_revision
                key = 'servers'
            else:
                grant = next((grant for grant in grants if grant.server_name == server), None)
                if grant is None:
                    raise MCPDisclosureError('mcp_capability_denied', 'Server is not authorized for the bound profile.')
                definitions = sorted((tool for tool in snapshot.mcp_tools_for_profile(self._profile_name)
                                      if tool.server_name == server), key=lambda tool: tool.name)
                entries = [{'name': tool.name, 'description': purpose_description(tool)} for tool in definitions]
                revision = grant.catalog_revision
                key = 'tools'
            offset = page_offset(cursor, scope, len(entries))
            payload = {key: entries[offset:offset + limit], 'catalog_revision': revision,
                       'next_cursor': next_cursor(scope, offset + limit, len(entries))}
            if server is not None:
                payload['server'] = server
            elif not grants:
                payload['hint'] = (
                    f'No MCP server is authorized for the {self._profile_name} profile in this Agent context. '
                    'To use MCP, ask the user to select an MCP server for that profile in Settings before '
                    'sending the first message in a new Agent context.'
                )
            return bounded_result(payload, self._disclosure.max_observation_bytes)
        except MCPDisclosureError as exc:
            return disclosure_failure(exc.code, str(exc))
        except ValueError as exc:
            return disclosure_failure('mcp_protocol_error', str(exc))


class MCPReadTool(MCPGatewayTool):
    name = 'read_tool'
    description = GATEWAY_SCHEMAS[1]['function']['description']
    inputs = {'tools': {'type': 'array', 'description': 'Nonempty batch of exact server/name objects.'}}

    def preflight(self, arguments: dict) -> None:
        self._validate_request(arguments)
        self._authority()
        tools = arguments['tools']
        if not isinstance(tools, list) or not 0 < len(tools) <= self._disclosure.read_tool_max_batch_size:
            raise MCPDisclosureError('mcp_protocol_error',
                                     f'tools must contain 1 to {self._disclosure.read_tool_max_batch_size} items.')
        identities = [(item['server'], item['name']) for item in tools]
        if len(set(identities)) != len(identities):
            raise MCPDisclosureError('mcp_protocol_error', 'Duplicate server/name definitions are not allowed.')

    def forward(self, tools: list[dict]):
        try:
            self.preflight({'tools': tools})
            self._active_call()
            items = []
            contains_errors = False
            for item in tools:
                server, name = item['server'], item['name']
                try:
                    definition, grant = self._target(server, name)
                    value = {'server': server, 'name': name, 'catalog_revision': grant.catalog_revision,
                             'description': definition.description, 'inputSchema': thaw(definition.input_schema)}
                    try:
                        bounded_result({'tools': [value]}, self._disclosure.max_observation_bytes)
                    except MCPDisclosureError as exc:
                        raise MCPDisclosureError(exc.code,
                                                 f'Definition {server}/{name} exceeds max_observation_bytes; '
                                                 'increase the configured disclosure budget to read it intact.') from exc
                    items.append(value)
                except MCPDisclosureError as exc:
                    if exc.code == 'mcp_disclosure_budget_exceeded':
                        raise
                    contains_errors = True
                    items.append({'server': server, 'name': name, 'status': 'failed',
                                  'isError': True, 'error_code': exc.code, 'error': str(exc)})
            return bounded_result({'tools': items}, self._disclosure.max_observation_bytes,
                                  contains_errors=contains_errors)
        except MCPDisclosureError as exc:
            return disclosure_failure(exc.code, str(exc))
        except ValueError as exc:
            return disclosure_failure('mcp_protocol_error', str(exc))


def _bound_call_result(
    result: MCPToolInvocationResult, max_observation_bytes: int
) -> MCPToolInvocationResult:
    """Enforce max_observation_bytes on call_mcp_tool observations without losing status metadata."""
    budget = max(1, int(max_observation_bytes))
    raw_observation = result.observation
    original_bytes = len(raw_observation.encode('utf-8'))
    if original_bytes <= budget:
        return result

    suffix = ' ... [truncated to max_observation_bytes]'
    metadata = {
        'truncated': True,
        'original_bytes': original_bytes,
        'max_observation_bytes': budget,
    }

    def _build(preview_text: str | None) -> MCPToolInvocationResult:
        content = (
            ({'type': 'text', 'text': preview_text},)
            if preview_text is not None
            else ()
        )
        return MCPToolInvocationResult(
            status=result.status,
            content=content,
            structured_content=metadata,
            is_error=result.is_error,
            error_code=result.error_code,
            error=result.error,
            server_name=result.server_name,
            tool_name=result.tool_name,
        )

    # Check if metadata + empty text block fits; if so, binary-search the longest
    # UTF-8-safe prefix of raw_observation that fits within budget.
    if len(_build(suffix).observation.encode('utf-8')) <= budget:
        low, high = 0, min(len(raw_observation), budget)
        best = suffix
        while low <= high:
            mid = (low + high) // 2
            candidate_text = raw_observation[:mid] + suffix
            if len(_build(candidate_text).observation.encode('utf-8')) <= budget:
                best = candidate_text
                low = mid + 1
            else:
                high = mid - 1
        return _build(best)

    minimal = _build(None)
    if len(minimal.observation.encode('utf-8')) <= budget:
        return minimal

    return MCPToolInvocationResult(
        status=result.status,
        content=(),
        structured_content={'truncated': True},
        is_error=result.is_error,
        error_code=result.error_code,
        error=None,
        server_name=result.server_name,
        tool_name=result.tool_name,
    )


class MCPCallTool(MCPGatewayTool):
    name = 'call_mcp_tool'
    description = GATEWAY_SCHEMAS[2]['function']['description']
    inputs = {
        'server': {'type': 'string', 'description': 'Exact authorized MCP server ID.'},
        'name': {'type': 'string', 'description': 'Exact original MCP tool name.'},
        'arguments': {'type': 'object', 'description': 'Complete original target argument object.'},
    }

    def preflight(self, arguments: dict) -> str:
        self._validate_request(arguments)
        try:
            definition, _ = self._target(arguments['server'], arguments['name'])
            validate_instance(definition.input_schema, arguments['arguments'])
        except MCPDisclosureError:
            raise
        except ValueError as exc:
            raise MCPDisclosureError('mcp_protocol_error', str(exc)) from exc
        return definition.server_name

    def forward(self, server: str, name: str, arguments: dict):
        try:
            self.preflight({'server': server, 'name': name, 'arguments': arguments})
            _, capability, _, scope, call_id = self._active_call()
            _, grant = self._target(server, name)
            if self._runtime is None:
                raise MCPDisclosureError('mcp_state_lost', 'The MCP runtime is unavailable.')
            binding = MCPInvocationBinding(self._session, self._session.session_id, self._profile_name,
                                           scope, call_id, server, grant.catalog_revision,
                                           capability, uuid.uuid4().hex)
            result = self._runtime.invoke(binding, name, arguments)
            return _bound_call_result(
                replace(result, server_name=server, tool_name=name),
                self._disclosure.max_observation_bytes,
            )
        except MCPDisclosureError as exc:
            return disclosure_failure(exc.code, str(exc), server=server, name=name)


def build_mcp_gateway_tools(*, runtime, session, profile_name) -> list[MCPGatewayTool]:
    return [cls(runtime=runtime, session=session, profile_name=profile_name)
            for cls in (MCPBrowseTools, MCPReadTool, MCPCallTool)]
