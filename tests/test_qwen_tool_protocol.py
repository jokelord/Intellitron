"""Native XML controls are lossless, schema-driven, and fail closed."""
import importlib.util
import pytest
from backend.agent.text_tool_protocol import NaturalText, TextToolCall, TextToolProtocolError, ToolCallSequence


def protocol():
    assert importlib.util.find_spec('backend.agent.qwen_tool_protocol') is not None, 'native protocol implementation missing'
    from backend.agent import qwen_tool_protocol
    return qwen_tool_protocol


SCHEMAS = {'run': {'type': 'object', 'properties': {
    'code': {'type': 'string'}, 'flag': {'type': 'boolean'},
    'count': {'type': 'integer'}, 'data': {'type': 'object'},
    'items': {'type': 'array'}, 'nil': {'type': 'null'}},
    'required': ['code'], 'additionalProperties': False}}


def xml(parameters, name='run'):
    return '<tool_call><function=' + name + '>' + ''.join(
        '<parameter=' + key + '>' + value + '</parameter>' for key, value in parameters
    ) + '</function></tool_call>'


def test_native_multiple_calls_roundtrip():
    p = protocol()
    raw = xml([('code', 'print(1)')]) + '\n' + xml([('code', 'print(2)')])
    result = p.parse_qwen_protocol(raw, tool_schemas=SCHEMAS)
    assert result == ToolCallSequence((TextToolCall('run', {'code': 'print(1)'}), TextToolCall('run', {'code': 'print(2)'})))
    assert p.parse_qwen_protocol(p.format_qwen_tool_calls(result.calls, tool_schemas=SCHEMAS), tool_schemas=SCHEMAS) == result


def test_native_schema_types_and_whitespace():
    p = protocol()
    code = ' \n' + '    print("true")\n' * 1000 + '\t '
    result = p.parse_qwen_protocol(xml([('code', code), ('flag', 'true'), ('count', '2'), ('data', '{"x":false}'), ('items', '[1,null]'), ('nil', 'null')]), tool_schemas=SCHEMAS)
    assert result.calls[0].arguments == {'code': code, 'flag': True, 'count': 2, 'data': {'x': False}, 'items': [1, None], 'nil': None}
    assert p.parse_qwen_protocol(xml([('code', ' true ')]), tool_schemas=SCHEMAS).calls[0].arguments['code'] == ' true '


@pytest.mark.parametrize('bad', [
    xml([('code', 'a')], 'unknown'), xml([('code', 'a'), ('code', 'b')]),
    xml([('bad', 'x')]), xml([]), xml([('code', 'x'), ('flag', 'True')]),
    xml([('code', 'x'), ('count', 'true')]), xml([('code', 'x'), ('data', '{"x":1,"x":2}')]),
    xml([('code', 'x'), ('items', '[NaN]')]), xml([('code', 'x'), ('items', '[1e999]')]),
    xml([('code', '<tool_call>')]), xml([('code', '</parameter>')]),
    '<tool_call>{"name":"run","arguments":{"code":"x"}}</tool_call>',
    xml([('code', 'x')]) + ' trailing prose', '<tool_call><function=run><parameter=code>x',
])
def test_native_rejects_invalid_batch(bad):
    p = protocol()
    with pytest.raises(TextToolProtocolError):
        p.parse_qwen_protocol(xml([('code', 'valid first')]) + '\n' + bad, tool_schemas=SCHEMAS)


@pytest.mark.parametrize('schema', [{'type': ['string', 'null']}, {'anyOf': [{'type': 'string'}, {'type': 'integer'}]}])
def test_native_rejects_ambiguous_union(schema):
    p = protocol()
    with pytest.raises(TextToolProtocolError):
        p.parse_qwen_protocol(xml([('code', 'null')]), tool_schemas={'run': {'type': 'object', 'properties': {'code': schema}}})


@pytest.mark.parametrize('text', ['```xml\n' + xml([('code', 'x')]) + '\n```', '~~~text\n' + xml([('code', 'x')]) + '\n~~~', '> ' + xml([('code', 'x')]), '`' + xml([('code', 'x')]) + '`', 'Mention <tool_call> as a token.', '<<TOOL_CALL>>\n{"name":"run","arguments":{}}\n<<END_TOOL_CALL>>'])
def test_native_fenced_examples_are_inert(text):
    p = protocol()
    assert p.parse_qwen_protocol(text, tool_schemas=SCHEMAS) == NaturalText(text)
    gate = p.QwenStreamControlGate()
    assert ''.join(gate.push(char) for char in text) + gate.finish() == text
    assert not gate.suppresses_visible_content


def test_native_fragmented_eof():
    p = protocol()
    gate = p.QwenStreamControlGate(tool_schemas=SCHEMAS)
    assert ''.join(gate.push(char) for char in xml([('code', 'x')])) + gate.finish() == ''
    assert gate.suppresses_visible_content
    gate = p.QwenStreamControlGate()
    assert gate.push('<tool_') == ''
    with pytest.raises(TextToolProtocolError):
        gate.finish()


def test_native_prose_prefix_stream_and_error_location():
    p = protocol()
    gate = p.QwenStreamControlGate(tool_schemas=SCHEMAS)
    text = 'I will read it.\n' + xml([('code', 'x')])
    assert ''.join(gate.push(char) for char in text) + gate.finish() == 'I will read it.\n'
    with pytest.raises(TextToolProtocolError) as caught:
        p.parse_qwen_protocol('\n' + xml([('code', 'x'), ('flag', 'FALSE')]), tool_schemas=SCHEMAS)
    assert caught.value.line == 2
    assert caught.value.column is not None
    assert 'flag' in str(caught.value)
    assert '<<TOOL_CALL>>' not in str(caught.value)


@pytest.mark.parametrize('raw', ['<tool_call extra>', '<tool_callx>', '<tool_call'])
def test_native_malformed_opener_never_leaks(raw):
    p = protocol()
    gate = p.QwenStreamControlGate()
    assert ''.join(gate.push(char) for char in raw) == ''
    with pytest.raises(TextToolProtocolError):
        gate.finish()


def test_native_stream_partial_noncontrol_line_does_not_hide_next_control():
    p = protocol()
    gate = p.QwenStreamControlGate(tool_schemas=SCHEMAS)
    text = '<\n' + xml([('code', 'x')])
    assert ''.join(gate.push(char) for char in text) + gate.finish() == '<\n'


def test_native_raw_entities_and_markup_are_lossless():
    p = protocol()
    value = ' &amp; &lt; <functional> <parameters> "null"\r\n '
    assert p.parse_qwen_protocol(xml([('code', value)]), tool_schemas=SCHEMAS).calls[0].arguments['code'] == value


def test_native_provider_validation_paths_and_constraints():
    p = protocol()
    schema = {'run': {'type': 'object', 'properties': {'count': {'type': 'integer', 'minimum': 1}}, 'required': ['count']}}
    with pytest.raises(TextToolProtocolError) as caught:
        p.validate_qwen_tool_calls([TextToolCall('run', {'count': 0})], tool_schemas=schema)
    assert caught.value.line is None and caught.value.column is None
    assert 'calls[0].function.arguments.count' in str(caught.value)
    with pytest.raises(TextToolProtocolError):
        p.validate_qwen_tool_calls([TextToolCall('run', {'count': 1.0})], tool_schemas=schema)


def test_native_full_openai_schema_and_codec_preserve_raw_string():
    p = protocol()
    schemas = {'run': {'type': 'function', 'function': {'name': 'run', 'parameters': SCHEMAS['run']}}}
    calls = [TextToolCall('run', {'code': ' true ', 'flag': False, 'nil': None})]
    assert p.format_qwen_tool_calls(calls, tool_schemas=schemas) == xml([('code', '\n true \n'), ('flag', '\nfalse\n'), ('nil', '\nnull\n')])


@pytest.mark.parametrize('value', ['/tmp/demo.txt', '  /tmp/demo.txt  ', '\n  code\n\n', '\r\n\tcode\r\n'])
@pytest.mark.parametrize('newline', ['\n', '\r\n'])
def test_native_template_parameter_framing_preserves_value(value, newline):
    p = protocol()
    # Hand-written equivalent of the serving template's parameter envelope.
    rendered = '<tool_call>\n<function=run>\n<parameter=code>' + newline + value + newline + '</parameter>\n</function>\n</tool_call>'
    assert p.parse_qwen_protocol(rendered, tool_schemas=SCHEMAS).calls[0].arguments['code'] == value
    calls = [TextToolCall('run', {'code': value})]
    assert p.parse_qwen_protocol(p.format_qwen_tool_calls(calls, tool_schemas=SCHEMAS), tool_schemas=SCHEMAS).calls == tuple(calls)


def test_native_control_prose_preserves_inert_examples_and_exact_prefix():
    p = protocol()
    prefix = 'Example:\n```xml\n' + xml([('code', 'inert')]) + '\n```\nNext:\n  '
    assert hasattr(p, 'native_control_prose'), 'native prose projection missing'
    assert p.native_control_prose(prefix + xml([('code', 'active')])) == prefix
    inert = '`<tool_call>` is a literal.'
    assert p.native_control_prose(inert) == inert


@pytest.mark.parametrize('indent', ['    ', '\t', '   \t'])
def test_native_markdown_indented_code_is_inert(indent):
    p = protocol()
    literal = indent + xml([('code', 'x')])
    assert p.parse_qwen_protocol(literal, tool_schemas=SCHEMAS) == NaturalText(literal)
    gate = p.QwenStreamControlGate()
    assert ''.join(gate.push(char) for char in literal) + gate.finish() == literal
    assert not gate.suppresses_visible_content


@pytest.mark.parametrize('marker', ['`', '``', '````'])
def test_native_completed_multiline_code_span_is_inert(marker):
    p = protocol()
    text = 'Literal ' + marker + 'example\n' + xml([('code', 'x')]) + '\n' + marker + ' ends here.'
    assert p.parse_qwen_protocol(text, tool_schemas=SCHEMAS) == NaturalText(text)
    gate = p.QwenStreamControlGate(tool_schemas=SCHEMAS)
    assert ''.join(gate.push(char) for char in text) + gate.finish() == text
    assert not gate.suppresses_visible_content


def test_native_completed_code_span_before_actual_control_keeps_prefix():
    p = protocol()
    prefix = '`literal\n<tool_call>\n`\n'
    text = prefix + xml([('code', 'x')])
    assert p.parse_qwen_protocol(text, tool_schemas=SCHEMAS).calls == (TextToolCall('run', {'code': 'x'}),)
    gate = p.QwenStreamControlGate(tool_schemas=SCHEMAS)
    assert ''.join(gate.push(char) for char in text) + gate.finish() == prefix
    assert gate.suppresses_visible_content


def test_native_nonclosing_fence_run_cannot_reactivate_example():
    p = protocol()
    text = '```xml\n```not-a-closer\n' + xml([('code', 'x')]) + '\n```'
    assert p.parse_qwen_protocol(text, tool_schemas=SCHEMAS) == NaturalText(text)
    gate = p.QwenStreamControlGate(tool_schemas=SCHEMAS)
    assert ''.join(gate.push(char) for char in text) + gate.finish() == text


def test_native_completed_inline_span_releases_before_eof_and_resumes_control_gate():
    p = protocol()
    gate = p.QwenStreamControlGate(tool_schemas=SCHEMAS)
    assert gate.push('Use `read_') == 'Use '
    assert gate.push('file` then explain.\n') == '`read_file` then explain.\n'
    assert gate.push('<tool_') == ''
    assert gate.push('call><function=run><parameter=code>x</parameter></function></tool_call>') == ''
    assert gate.finish() == ''
    assert gate.suppresses_visible_content


def test_native_raw_error_feedback_string_includes_location():
    p = protocol()
    with pytest.raises(TextToolProtocolError) as caught:
        p.parse_qwen_protocol('\n' + xml([('code', 'x'), ('flag', 'FALSE')]), tool_schemas=SCHEMAS)
    assert 'block 1' in str(caught.value)
    assert 'line 2' in str(caught.value)
    assert 'column ' in str(caught.value)


def test_native_completed_inline_span_single_delta_releases_without_finish():
    p = protocol()
    gate = p.QwenStreamControlGate()
    assert gate.push('Use `read_file` then explain.') == 'Use `read_file` then explain.'
    assert gate.finish() == ''


def test_native_partial_control_after_completed_inline_span_does_not_leak():
    p = protocol()
    gate = p.QwenStreamControlGate(tool_schemas=SCHEMAS)
    assert gate.push('Use `read_file`\n<') == 'Use `read_file`\n'
    assert gate.push('tool_call><function=run><parameter=code>x</parameter></function></tool_call>') == ''
    assert gate.finish() == ''


def test_native_openapi_nullable_parameters_accept_explicit_null_and_reject_invalid():
    from copy import deepcopy

    p = protocol()
    schemas = {
        'read_file': {
            'type': 'function',
            'function': {
                'name': 'read_file',
                'parameters': {
                    'type': 'object',
                    'properties': {
                        'file_path': {'type': 'string'},
                        'start_line': {'type': 'integer', 'nullable': True, 'minimum': 1},
                        'end_line': {'type': 'integer', 'nullable': False},
                    },
                    'required': ['file_path'],
                    'additionalProperties': False,
                },
            },
        },
        'glob': {
            'type': 'object',
            'properties': {
                'pattern': {'type': 'string'},
                'path': {'type': 'string', 'nullable': True},
            },
            'required': ['pattern'],
            'additionalProperties': False,
        },
        'exec_command': {
            'type': 'object',
            'properties': {
                'command': {'type': 'string'},
                'timeout': {'type': 'number', 'nullable': True},
                'extra': {'type': 'object', 'nullable': True},
            },
            'required': ['command'],
            'additionalProperties': False,
        },
    }
    snapshot = deepcopy(schemas)

    calls = [
        TextToolCall('read_file', {'file_path': '/tmp/a.py', 'start_line': None}),
        TextToolCall('glob', {'pattern': '**/*.py', 'path': None}),
        TextToolCall('exec_command', {'command': 'ls', 'timeout': None, 'extra': None}),
    ]
    validated = p.validate_qwen_tool_calls(calls, tool_schemas=schemas)
    assert validated.calls == tuple(calls)
    # Original schema dict must not be mutated.
    assert schemas == snapshot

    # XML codec accepts null for nullable non-string parameters.
    parsed = p.parse_qwen_protocol(
        xml([('file_path', '/tmp/a.py'), ('start_line', 'null')], name='read_file'),
        tool_schemas=schemas,
    )
    assert parsed.calls[0].arguments == {'file_path': '/tmp/a.py', 'start_line': None}

    # Non-nullable parameter still rejects explicit None.
    with pytest.raises(TextToolProtocolError):
        p.validate_qwen_tool_calls(
            [TextToolCall('read_file', {'file_path': '/tmp/a.py', 'end_line': None})],
            tool_schemas=schemas,
        )

    # Nullable parameter still enforces non-null type and numeric constraints.
    with pytest.raises(TextToolProtocolError):
        p.validate_qwen_tool_calls(
            [TextToolCall('read_file', {'file_path': '/tmp/a.py', 'start_line': 0})],
            tool_schemas=schemas,
        )
    with pytest.raises(TextToolProtocolError):
        p.validate_qwen_tool_calls(
            [TextToolCall('read_file', {'file_path': '/tmp/a.py', 'start_line': True})],
            tool_schemas=schemas,
        )


def test_native_inline_qwen4_prose_and_adjacent_calls():
    p = protocol()
    read_schemas = {
        'read_file': {
            'type': 'function',
            'function': {
                'name': 'read_file',
                'parameters': {
                    'type': 'object',
                    'properties': {'file_path': {'type': 'string'}},
                    'required': ['file_path'],
                    'additionalProperties': False,
                },
            },
        }
    }
    cases = [
        (
            'Now let me read the core logic files.',
            '<tool_call>\n<function=read_file>\n<parameter=file_path>\n/tmp/a.swift\n</parameter>\n</function>\n</tool_call>'
            '<tool_call>\n<function=read_file>\n<parameter=file_path>\n/tmp/b.swift\n</parameter>\n</function>\n</tool_call>',
            [
                TextToolCall('read_file', {'file_path': '/tmp/a.swift'}),
                TextToolCall('read_file', {'file_path': '/tmp/b.swift'}),
            ],
        ),
        (
            '...现在让我批量读取剩余的测试文件。',
            '<tool_call>\n<function=read_file>\n<parameter=file_path>\n/tmp/t1.swift\n</parameter>\n</function>\n</tool_call>'
            '<tool_call>\n<function=read_file>\n<parameter=file_path>\n/tmp/t2.swift\n</parameter>\n</function>\n</tool_call>'
            '<tool_call>\n<function=read_file>\n<parameter=file_path>\n/tmp/t3.swift\n</parameter>\n</function>\n</tool_call>',
            [
                TextToolCall('read_file', {'file_path': '/tmp/t1.swift'}),
                TextToolCall('read_file', {'file_path': '/tmp/t2.swift'}),
                TextToolCall('read_file', {'file_path': '/tmp/t3.swift'}),
            ],
        ),
    ]
    for prefix, calls_xml, expected in cases:
        raw = prefix + calls_xml
        parsed = p.parse_qwen_protocol(raw, tool_schemas=read_schemas)
        assert parsed == ToolCallSequence(tuple(expected))
        assert p.native_control_prose(raw) == prefix
        gate = p.QwenStreamControlGate(tool_schemas=read_schemas)
        emitted = ''.join(gate.push(ch) for ch in raw) + gate.finish()
        assert emitted == prefix
        assert gate.suppresses_visible_content
        # Single-chunk streaming must produce identical prose without leaking XML.
        gate_bulk = p.QwenStreamControlGate(tool_schemas=read_schemas)
        assert gate_bulk.push(raw) + gate_bulk.finish() == prefix
        assert gate_bulk.suppresses_visible_content


def test_native_inline_qwen4_invalid_parameter_raises_protocol_error():
    p = protocol()
    read_schemas = {
        'read_file': {
            'type': 'function',
            'function': {
                'name': 'read_file',
                'parameters': {
                    'type': 'object',
                    'properties': {'file_path': {'type': 'string'}},
                    'required': ['file_path'],
                    'additionalProperties': False,
                },
            },
        }
    }
    prefix = 'Let me start by reading all the specified files.'
    raw = (
        prefix
        + '<tool_call>\n<function=read_file>\n<parameter=path>\n/tmp/AppDelegate.swift\n</parameter>\n</function>\n</tool_call>'
    )
    with pytest.raises(TextToolProtocolError) as caught:
        p.parse_qwen_protocol(raw, tool_schemas=read_schemas)
    assert 'path' in str(caught.value)
    assert p.native_control_prose(raw) == prefix
    gate = p.QwenStreamControlGate(tool_schemas=read_schemas)
    emitted = ''.join(gate.push(ch) for ch in raw)
    assert emitted == prefix
    assert gate.suppresses_visible_content
    with pytest.raises(TextToolProtocolError):
        gate.finish()


def test_native_inline_qwen4_incomplete_call_raises_without_leak():
    p = protocol()
    prefix = 'Let me read it.'
    raw = prefix + '<tool_call>\n<function=run>\n<parameter=code>\nabc'
    with pytest.raises(TextToolProtocolError):
        p.parse_qwen_protocol(raw, tool_schemas=SCHEMAS)
    gate = p.QwenStreamControlGate(tool_schemas=SCHEMAS)
    emitted = ''.join(gate.push(ch) for ch in raw)
    assert emitted == prefix
    assert gate.suppresses_visible_content
    with pytest.raises(TextToolProtocolError):
        gate.finish()


@pytest.mark.parametrize('prefix', [
    'Mention <tool_call> ',
    'Mention <tool_call>\n',
    'Use <t',
    'Use `read_file` now.',
    'Example `<tool_call>` then run.',
    '```xml\nprose.<tool_call>\n<function=run>\n<parameter=code>\ninert\n</parameter>\n</function>\n</tool_call>\n```\nNow.',
])
def test_native_inline_literal_mention_before_real_inline_call(prefix):
    p = protocol()
    call_xml = '<tool_call>\n<function=run>\n<parameter=code>\nx\n</parameter>\n</function>\n</tool_call>'
    raw = prefix + call_xml
    assert p.parse_qwen_protocol(raw, tool_schemas=SCHEMAS) == ToolCallSequence((TextToolCall('run', {'code': 'x'}),))
    assert p.native_control_prose(raw) == prefix
    gate = p.QwenStreamControlGate(tool_schemas=SCHEMAS)
    emitted = ''.join(gate.push(ch) for ch in raw) + gate.finish()
    assert emitted == prefix
    assert gate.suppresses_visible_content


@pytest.mark.parametrize('text', [
    'Use <b>bold</b> and a < b.',
    'Mention <tool_call> as a token.',
    'Explain <tool_call>\n  ',
    'Mention <tool_call>`foo`<function=run><parameter=code>x</parameter></function></tool_call>',
    '> quoted prose.<tool_call>\n<function=run>\n<parameter=code>\nx\n</parameter>\n</function>\n</tool_call>',
    '```\nprose.<tool_call>\n<function=run>\n<parameter=code>\nx\n</parameter>\n</function>\n</tool_call>\n```',
])
def test_native_inline_prose_html_and_literal_mentions_stay_inert(text):
    p = protocol()
    assert p.parse_qwen_protocol(text, tool_schemas=SCHEMAS) == NaturalText(text)
    assert p.native_control_prose(text) == text
    gate = p.QwenStreamControlGate(tool_schemas=SCHEMAS)
    assert ''.join(gate.push(ch) for ch in text) + gate.finish() == text
    assert not gate.suppresses_visible_content
