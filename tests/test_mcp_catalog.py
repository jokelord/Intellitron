import copy
import pytest
from backend.mcp.catalog import build_server_description, validate_instance
from backend.mcp.contracts import MCPServerCatalog

SCHEMA={'type':'object','$defs':{'value':{'type':['string','integer']}},'properties':{'x':{'$ref':'#/$defs/value'}},'additionalProperties':False}

def test_envelope_fidelity_and_immutable_snapshot():
    raw={'name':'binary.session','description':'complete '*100,'inputSchema':copy.deepcopy(SCHEMA)}
    before=copy.deepcopy(raw)
    s=build_server_description('rea',[raw],'launch')
    t=s.tools[0]
    assert raw == before and len(t.alias)<=60
    for a in ({},{'x':'a'},{'x':1}): validate_instance(t.tool_schema['function']['parameters'],{'arguments':a})
    with pytest.raises(ValueError): validate_instance(t.input_schema,{'x':False})
    with pytest.raises(TypeError): t.input_schema['type']='array'
    c=MCPServerCatalog((s,))
    assert c.tools_for_servers(['rea']) == s.tools
    assert c.grants_for_servers(['rea'])[0].launch_fingerprint == 'launch'
    assert 'launch' not in str(c.public_metadata())

def test_external_ref_rejected():
    with pytest.raises(ValueError):
        build_server_description('rea',[{'name':'x','inputSchema':{'type':'object','properties':{'a':{'$ref':'https://example.com/schema'}}}}],'launch')

def test_duplicate_tools_rejected():
    t={'name':'x','inputSchema':{'type':'object'}}
    with pytest.raises(ValueError): build_server_description('rea',[t,t],'launch')

def test_root_reference_object_schema_keeps_scope_and_optional_fields():
    schema={'$ref':'#/$defs/root','$defs':{'root':{'type':'object','properties':{'x':{'type':'string'}}}}}
    tool=build_server_description('rea',[{'name':'root','inputSchema':schema}],'launch').tools[0]
    assert tool.input_schema['$ref']=='#/$defs/root'
    envelope=tool.tool_schema['function']['parameters']
    validate_instance(envelope,{'arguments':{}})
    validate_instance(envelope,{'arguments':{'x':'ok'}})
    with pytest.raises(ValueError): validate_instance(envelope,{'arguments':{'x':1}})

def test_reference_like_annotation_data_is_not_a_schema_reference():
    schema={'type':'object','properties':{'x':{'type':'object','default':{'$ref':'https://data.example/value'}}}}
    tool=build_server_description('rea',[{'name':'annotated','inputSchema':schema}],'launch').tools[0]
    validate_instance(tool.input_schema,{'x':{'$ref':'ordinary data'}})


def test_anchor_and_nested_id_reference():
    schema={'$id':'https://local.example/root','type':'object','$defs':{'item':{'$anchor':'word','type':'string'}},'properties':{'x':{'$ref':'#word'}}}
    tool=build_server_description('rea',[{'name':'anchor','inputSchema':schema}],'launch').tools[0]
    validate_instance(tool.tool_schema['function']['parameters'],{'arguments':{'x':'word'}})
    with pytest.raises(ValueError): validate_instance(tool.input_schema,{'x':1})


def test_merged_catalog_rejects_cross_server_alias_collision():
    from dataclasses import replace
    raw={'name':'probe','inputSchema':{'type':'object'}}
    first=build_server_description('first',[raw],'launch1')
    second=build_server_description('second',[raw],'launch2')
    collision=replace(second.tools[0],alias=first.tools[0].alias)
    second=replace(second,tools=(collision,))
    with pytest.raises(ValueError,match='alias'):
        MCPServerCatalog((first,second))
