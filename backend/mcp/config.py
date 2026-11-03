"""Strict deployment configuration, independent of Agent/profile construction."""
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from collections.abc import Mapping
import hashlib
import math
import re
from backend.security.environment_builder import _PROTECTED_ENVIRONMENT_NAMES
from .contracts import canonical_json

@dataclass(frozen=True, slots=True)
class MCPServerConfig:
    name: str
    command: str
    args: tuple[str,...] = ()
    env: Mapping = field(default_factory=lambda: MappingProxyType({}), repr=False)
    cwd: str | None = None
    transport: str = 'stdio'
    startup_timeout_seconds: float = 30
    tool_timeout_seconds: float = 450
    cancel_grace_seconds: float = 5
    shutdown_timeout_seconds: float = 10
    max_message_bytes: int = 16777216
    max_catalog_bytes: int = 33554432
    max_stderr_bytes: int = 1048576
    def __post_init__(self):
        object.__setattr__(self,'args',tuple(self.args))
        object.__setattr__(self,'env',MappingProxyType(dict(self.env)))
    @property
    def launch_fingerprint(self):
        return hashlib.sha256(canonical_json({k:getattr(self,k) for k in self.__dataclass_fields__}).encode()).hexdigest()

@dataclass(frozen=True, slots=True)
class MCPConfig:
    servers: tuple[MCPServerConfig,...] = ()
    def __post_init__(self): object.__setattr__(self,'servers',tuple(self.servers))


def parse_mcp_config(raw, *, project_root, default_cwd, termination_grace_seconds):
    def invalid(path): raise ValueError(f'mcp_config_invalid: {path}')
    if raw is None: raw={}
    if not isinstance(raw,dict) or set(raw)-{'servers'}: invalid('mcp')
    servers=raw.get('servers')
    if servers is None: servers=[]
    if not isinstance(servers,list): invalid('mcp.servers')
    result=[]; names=set()
    for i,entry in enumerate(servers):
        path=f'mcp.servers[{i}]'
        if not isinstance(entry,dict): invalid(path)
        allowed=set(MCPServerConfig.__dataclass_fields__)|{'url'}
        if set(entry)-allowed: invalid(path+'.unknown_field')
        name=entry.get('name'); command=entry.get('command')
        if not isinstance(name,str) or not re.fullmatch(r'[a-z][a-z0-9_-]{0,31}',name) or name in names: invalid(path+'.name')
        names.add(name)
        if not isinstance(command,str) or not command.strip() or '\0' in command: invalid(path+'.command')
        if entry.get('url') not in (None,'') or entry.get('transport','stdio')!='stdio': invalid(path+'.transport/url')
        args=entry.get('args',[])
        if not isinstance(args,list) or any(not isinstance(a,str) or '\0' in a for a in args): invalid(path+'.args')
        env=entry.get('env',{})
        if not isinstance(env,dict) or any(not isinstance(k,str) or not re.fullmatch('[A-Za-z_][A-Za-z0-9_]*',k) or not isinstance(v,str) or '\0' in v or k in _PROTECTED_ENVIRONMENT_NAMES or k=='LLM_MCP_OWNER_TOKEN' for k,v in env.items()): invalid(path+'.env')
        cwd=entry.get('cwd',default_cwd)
        if not isinstance(cwd,(str,Path)) or '\0' in str(cwd): invalid(path+'.cwd')
        cwd=Path(cwd).expanduser()
        if not cwd.is_absolute(): cwd=Path(project_root)/cwd
        if not cwd.is_dir(): invalid(path+'.cwd')
        values=dict(name=name,command=command,args=tuple(args),env=env,cwd=str(cwd.resolve()))
        for k in ('startup_timeout_seconds','tool_timeout_seconds','cancel_grace_seconds','shutdown_timeout_seconds'):
            v=entry.get(k,MCPServerConfig.__dataclass_fields__[k].default)
            if isinstance(v,bool) or not isinstance(v,(int,float)) or not math.isfinite(v) or v<=0: invalid(path+'.'+k)
            values[k]=float(v)
        if values['shutdown_timeout_seconds']<termination_grace_seconds: invalid(path+'.shutdown_timeout_seconds')
        for k in ('max_message_bytes','max_catalog_bytes','max_stderr_bytes'):
            v=entry.get(k,MCPServerConfig.__dataclass_fields__[k].default)
            if type(v) is not int or v<=0: invalid(path+'.'+k)
            values[k]=v
        result.append(MCPServerConfig(**values))
    return MCPConfig(tuple(result))


class MCPLaunchPolicy:
    """Compile administrator-pinned deployments without widening exec_command.

    An absolute command is explicit deployment authority, independently of the
    ordinary tool executable allowlist. Bare names still resolve only through
    EnvironmentBuilder's controlled PATH; no shell or model fields are used.
    """

    @staticmethod
    def compile(server, command_runtime_config):
        from dataclasses import replace
        import os
        from backend.security.environment_builder import EnvironmentBuilder, ArgvExecutionPlan

        runtime = replace(command_runtime_config, work_dir=server.cwd or command_runtime_config.work_dir)
        builder = EnvironmentBuilder(runtime)
        environment = builder.build_environment()
        command = (builder._expand_absolute(server.command, 'mcp command')
                   if server.command.startswith('~') else Path(server.command))
        if command.is_absolute():
            if not command.is_file() or not os.access(command, os.X_OK):
                raise ValueError('mcp_server_unavailable: configured executable unavailable')
            executable = str(command)
        elif command.name == server.command:
            executable = builder.build_argv((server.command,)).argv[0]
        else:
            # A relative deployment path resolves against its fixed cwd.
            command = Path(environment.cwd) / command
            if not command.is_file() or not os.access(command, os.X_OK):
                raise ValueError('mcp_server_unavailable: configured executable unavailable')
            executable = str(command.absolute())
        return ArgvExecutionPlan(argv=(executable, *server.args),
            env={**environment.env, **server.env}, cwd=environment.cwd)
