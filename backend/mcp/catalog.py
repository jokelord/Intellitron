"""Lossless tool projections and offline JSON Schema resolution."""
from __future__ import annotations
from copy import deepcopy
import hashlib
import re
from urllib.parse import urljoin
from jsonschema import validators
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT202012
from .contracts import MCPToolDefinition, MCPServerDescription, canonical_json, thaw

ADAPTER_VERSION='mcp-envelope-v1'
DIALECTS={'https://json-schema.org/draft/2020-12/schema','https://json-schema.org/draft/2019-09/schema','http://json-schema.org/draft-07/schema#'}


def _prepared(schema):
    raw=thaw(schema)
    if not isinstance(raw,dict): raise ValueError('mcp_schema_unsupported: schema must be an object')
    if '$schema' in raw and raw['$schema'] not in DIALECTS: raise ValueError('mcp_schema_unsupported: dialect')
    raw.setdefault('$id','urn:llm-mcp:schema:'+hashlib.sha256(canonical_json(raw).encode()).hexdigest())
    return raw


def _validator(schema):
    raw=_prepared(schema)
    cls=validators.validator_for(raw)
    cls.check_schema(raw)
    def no_retrieve(uri): raise ValueError('mcp_schema_unsupported: external reference')
    resource=Resource.from_contents(raw,default_specification=DRAFT202012)
    registry=Registry(retrieve=no_retrieve).with_resource(raw['$id'],resource).crawl()
    def check(resource,resolver):
        node=resource.contents
        if isinstance(node,dict):
            if '$schema' in node and node['$schema'] not in DIALECTS:
                raise ValueError('mcp_schema_unsupported: dialect')
            resolver=resolver.in_subresource(resource)
            for key in ('$ref','$dynamicRef','$recursiveRef'):
                if key in node: resolver.lookup(node[key])
            # Resource knows which positions are schemas in this dialect.
            # Annotation/default/example dictionaries are ordinary data.
            for child in resource.subresources(): check(child,resolver)
    check(resource,registry.resolver(raw['$id']))
    return cls(raw,registry=registry)


def validate_instance(schema,instance):
    try:
        validator=_validator(schema)
        error=next(validator.iter_errors(thaw(instance)),None)
        if error is not None:
            path='.'.join(str(x) for x in error.absolute_path)
            raise ValueError(f'{path}: {error.message}')
    except ValueError: raise
    except Exception as exc: raise ValueError('mcp_schema_unsupported: '+type(exc).__name__) from exc


def _object_root(schema):
    """Prove object-only input without deleting or weakening the original ref."""
    raw=_prepared(schema)
    resource=Resource.from_contents(raw,default_specification=DRAFT202012)
    registry=Registry().with_resource(raw['$id'],resource).crawl()
    def prove(node,resolver,seen):
        if not isinstance(node,dict) or id(node) in seen: return False
        seen=seen|{id(node)}
        if node.get('type')=='object': return True
        if '$ref' in node:
            resolved=resolver.lookup(node['$ref'])
            return prove(resolved.contents,resolved.resolver,seen)
        return any(prove(part,resolver,seen) for part in node.get('allOf',()))
    return prove(raw,registry.resolver(raw['$id']),set())


def build_server_description(server_name,raw_tools,launch_fingerprint):
    tools=[]; seen=set(); aliases=set()
    try:
        for raw in sorted(raw_tools,key=lambda t:t['name']):
            name=raw['name']
            if not isinstance(name,str) or not name or name in seen: raise ValueError('duplicate/invalid tool name')
            seen.add(name)
            digest=hashlib.sha256((server_name+'\0'+name).encode()).hexdigest()[:12]
            slug=lambda s,n: re.sub('[^A-Za-z0-9_]','_',s)[:n]
            alias=f'mcp__{slug(server_name,16)}__{slug(name,24)}_{digest}'
            if alias in aliases: raise ValueError('alias collision')
            aliases.add(alias)
            original=deepcopy(raw['inputSchema'])
            if not _object_root(original): raise ValueError('inputSchema must have object root')
            _validator(original)
            output=deepcopy(raw.get('outputSchema'))
            if output is not None: _validator(output)
            projected=_prepared(original)
            projected.setdefault('type','object')
            envelope={'type':'object','properties':{'arguments':projected},'required':['arguments'],'additionalProperties':False}
            _validator(envelope)
            description=raw.get('description') or ''
            schema={'type':'function','function':{'name':alias,'description':description,'parameters':envelope}}
            tools.append(MCPToolDefinition(server_name,name,alias,description,original,output,schema,raw.get('annotations'),raw.get('title')))
        revision=hashlib.sha256(canonical_json({'adapter':ADAPTER_VERSION,'tools':[{'name':t.name,'description':t.description,'inputSchema':t.input_schema,'outputSchema':t.output_schema,'tool_schema':t.tool_schema,'annotations':t.annotations,'title':t.title} for t in tools]}).encode()).hexdigest()
        return MCPServerDescription(server_name,True,revision,tuple(tools),launch_fingerprint=launch_fingerprint)
    except Exception as exc:
        raise ValueError('mcp_schema_unsupported: '+str(exc)) from exc
