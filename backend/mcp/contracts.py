"""Immutable MCP host boundary values; no sessions, processes or secrets in catalogs."""
from __future__ import annotations
from dataclasses import dataclass, field
from collections.abc import Mapping
from types import MappingProxyType
from typing import Any
import json


def freeze(value):
    if isinstance(value, Mapping): return MappingProxyType({k: freeze(v) for k,v in value.items()})
    if isinstance(value, (list, tuple)): return tuple(freeze(v) for v in value)
    return value


def thaw(value):
    if isinstance(value, Mapping): return {k: thaw(v) for k,v in value.items()}
    if isinstance(value, (tuple, list)): return [thaw(v) for v in value]
    return value


def canonical_json(value):
    return json.dumps(thaw(value), ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


@dataclass(frozen=True, slots=True)
class MCPServerGrant:
    server_name: str
    catalog_revision: str
    launch_fingerprint: str


@dataclass(frozen=True, slots=True)
class MCPToolDefinition:
    server_name: str
    name: str
    description: str
    input_schema: Mapping
    output_schema: Mapping | None = None
    annotations: Mapping | None = None
    title: str | None = None
    def __post_init__(self):
        for name in ('input_schema','output_schema','annotations'):
            object.__setattr__(self, name, freeze(getattr(self,name)))


@dataclass(frozen=True, slots=True)
class MCPServerDescription:
    name: str
    available: bool
    revision: str
    tools: tuple[MCPToolDefinition, ...] = ()
    reason_code: str | None = None
    reason: str | None = None
    launch_fingerprint: str = field(default='', repr=False)
    skills: tuple[str, ...] = ()
    def __post_init__(self):
        object.__setattr__(self,'tools',tuple(self.tools))
        object.__setattr__(self,'skills',tuple(self.skills))
        if len({tool.name for tool in self.tools})!=len(self.tools):
            raise ValueError('duplicate MCP tool name in server catalog')
        if any(tool.server_name!=self.name for tool in self.tools):
            raise ValueError('MCP tool server identity mismatch')


@dataclass(frozen=True, slots=True)
class MCPServerCatalog:
    servers: tuple[MCPServerDescription, ...] = ()
    def __post_init__(self):
        servers=tuple(self.servers)
        if len({server.name for server in servers})!=len(servers):
            raise ValueError('duplicate MCP server name in merged catalog')
        object.__setattr__(self,'servers',servers)
    def get_server(self, name): return next((s for s in self.servers if s.name == name), None)
    def tools_for_servers(self, names):
        selected=set(names)
        if any(self.get_server(n) is None or not self.get_server(n).available for n in selected):
            raise ValueError('mcp_server_unavailable')
        return tuple(t for s in self.servers if s.name in selected for t in s.tools)
    def grants_for_servers(self,names):
        self.tools_for_servers(names)
        return tuple(MCPServerGrant(s.name,s.revision,s.launch_fingerprint) for s in self.servers if s.name in names)
    def public_metadata(self):
        return [dict(name=s.name,transport='stdio',available=s.available,
                     tool_count=len(s.tools) if s.available else None,catalog_revision=s.revision,
                     exposure_mode='progressive',
                     **({} if s.available else {'reason_code':s.reason_code,'reason':s.reason}))
                for s in self.servers]


@dataclass(frozen=True, slots=True)
class MCPInvocationBinding:
    session_identity: Any = field(repr=False)
    session_id: str
    profile_name: str
    run_scope_id: str
    call_id: str
    server_name: str
    catalog_revision: str
    capability: Any = field(repr=False)
    registration_token: Any = field(repr=False)


@dataclass(frozen=True, slots=True)
class MCPToolInvocationResult:
    status: str
    content: tuple = ()
    structured_content: Any = None
    is_error: bool = False
    error_code: str | None = None
    error: str | None = None
    server_name: str | None = None
    tool_name: str | None = None
    def __post_init__(self):
        object.__setattr__(self,'content',freeze(self.content))
        object.__setattr__(self,'structured_content',freeze(self.structured_content))
    @property
    def observation(self):
        supported=[]
        for block in self.content:
            if block.get('type') in ('text','resource_link') or (block.get('type')=='resource' and 'text' in block.get('resource',{})):
                supported.append(block)
            else: supported.append({'type':block.get('type'),'unsupported':True})
        return canonical_json(dict(status=self.status,content=supported,structuredContent=self.structured_content,
                                   isError=self.is_error,error_code=self.error_code,error=self.error,
                                   **({'server':self.server_name,'name':self.tool_name} if self.server_name is not None else {})))


@dataclass(frozen=True, slots=True)
class CancellationReceipt:
    completed: tuple = ()
    pending: tuple = ()
    failed: tuple = ()


@dataclass(frozen=True, slots=True)
class CleanupReceipt:
    completed: tuple = ()
    pending: tuple = ()
    failed: tuple = ()
    @property
    def ok(self): return not self.pending and not self.failed
