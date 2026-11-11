import copy
import pytest
from backend.mcp.catalog import build_server_description, validate_instance
from backend.mcp.contracts import MCPServerCatalog

SCHEMA={'type':'object','$defs':{'value':{'type':['string','integer']}},'properties':{'x':{'$ref':'#/$defs/value'}},'additionalProperties':False}

def test_raw_schema_fidelity_and_immutable_snapshot():
    raw={'name':'binary.session','description':'complete '*100,'inputSchema':copy.deepcopy(SCHEMA)}
    before=copy.deepcopy(raw)
    s=build_server_description('rea',[raw],'launch')
    t=s.tools[0]
    assert raw == before and t.name == raw['name']
    assert not hasattr(t, 'alias') and not hasattr(t, 'tool_schema')
    for a in ({},{'x':'a'},{'x':1}): validate_instance(t.input_schema,a)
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
    validate_instance(tool.input_schema,{})
    validate_instance(tool.input_schema,{'x':'ok'})
    with pytest.raises(ValueError): validate_instance(tool.input_schema,{'x':1})

def test_reference_like_annotation_data_is_not_a_schema_reference():
    schema={'type':'object','properties':{'x':{'type':'object','default':{'$ref':'https://data.example/value'}}}}
    tool=build_server_description('rea',[{'name':'annotated','inputSchema':schema}],'launch').tools[0]
    validate_instance(tool.input_schema,{'x':{'$ref':'ordinary data'}})


def test_anchor_and_nested_id_reference():
    schema={'$id':'https://local.example/root','type':'object','$defs':{'item':{'$anchor':'word','type':'string'}},'properties':{'x':{'$ref':'#word'}}}
    tool=build_server_description('rea',[{'name':'anchor','inputSchema':schema}],'launch').tools[0]
    validate_instance(tool.input_schema,{'x':'word'})
    with pytest.raises(ValueError): validate_instance(tool.input_schema,{'x':1})


def test_merged_catalog_keeps_same_raw_tool_names_distinct_across_servers():
    raw={'name':'probe','inputSchema':{'type':'object'}}
    first=build_server_description('first',[raw],'launch1')
    second=build_server_description('second',[raw],'launch2')
    catalog=MCPServerCatalog((first,second))
    assert [(tool.server_name,tool.name) for tool in catalog.tools_for_servers(['first','second'])] == [
        ('first','probe'),('second','probe')]
    with pytest.raises(ValueError):
        MCPServerCatalog((first,first))
