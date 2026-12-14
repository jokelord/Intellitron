import assert from "node:assert/strict";
import { createRequire } from "node:module";
import path from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";

const require = createRequire(import.meta.url);
const testDir = path.dirname(fileURLToPath(import.meta.url));
const frontendRoot = path.resolve(testDir, "../..");
const { createRenderer, installTask6TypeScriptHook } = require("../lib/vision-automation/react-component-renderer.cjs");

installTask6TypeScriptHook(frontendRoot);

const React = require("react");
const AgentStepDisplay = require("./AgentStepDisplay.tsx").default;
const steps = [{ id: "thought-1", step_type: "thought", content: "正在推理" }];

const testWebUIConfig = {
  components: {
    component_titles: {
      thought: "🤔 #{index} 思考",
      tool_call: "🔧 #{index} 工具调用",
      observation: "👁 #{index} 观察结果",
      orchestration: "🎯 编排执行 ({count} 个工具)",
      thinking_chain: "思维链 ({count} 步)",
      reasoning_collapsed: "展开推理过程",
      reasoning_expanded: "收起推理过程",
    },
  },
};

function render(defaultCollapsed: boolean) {
  return createRenderer(React.createElement(AgentStepDisplay, {
    steps,
    defaultCollapsed,
    webUIConfig: testWebUIConfig,
  }));
}

test("AgentStepDisplay starts collapsed during inference when requested and remains manually expandable", () => {
  const renderer = render(true);
  const toggle = renderer.findOne((node: any) => node.type === "button" && renderer.text(node).includes("思维链"));

  assert.equal(toggle.props["aria-expanded"], false);
  assert.equal(renderer.text(renderer.container).includes("正在推理"), false);

  renderer.click(toggle);
  assert.equal(toggle.props["aria-expanded"], true);
  assert.equal(renderer.text(renderer.container).includes("正在推理"), true);
  renderer.unmount();
});

test("AgentStepDisplay keeps its existing expanded default when collapsing is not requested", () => {
  const renderer = render(false);
  const toggle = renderer.findOne((node: any) => node.type === "button" && renderer.text(node).includes("思维链"));

  assert.equal(toggle.props["aria-expanded"], true);
  assert.equal(renderer.text(renderer.container).includes("正在推理"), true);
  renderer.unmount();
});

test('streaming thought cards render their newest line beyond the configured character limit', () => {
  const renderer = createRenderer(React.createElement(AgentStepDisplay, {
    steps: [{ id: 'thought-live', step_type: 'thought', partial: true, content: 'old line\nLATEST' }],
    bubbleCharacterLimit: 8,
  }));
  assert.equal(renderer.text(renderer.container).includes('LATEST'), true);
  renderer.unmount();
});

const AssistantReasoningSection = require('./AssistantReasoningSection.tsx').default;
test('streaming Chat reasoning exposes its latest line and keeps the user collapse preference', () => {
  const render = (collapsed: boolean) => React.createElement(AssistantReasoningSection, {
    messageId: 'chat-live', reasoning: 'old line\nLATEST', isStreaming: true,
    defaultExpanded: true, collapsed, bubbleCharacterLimit: 8, onToggle() {},
  });
  const renderer = createRenderer(render(false));
  assert.equal(renderer.text(renderer.container).includes('LATEST'), true);
  renderer.update(render(true));
  assert.equal(renderer.text(renderer.container).includes('LATEST'), false);
  renderer.unmount();
});

test('the latest observation exposes its bottom line during an active turn and completed turns retain collapse defaults', () => {
  const props = {
    steps: [{ id: 'observation', step_type: 'observation', content: 'old line\nLATEST' }],
    bubbleCharacterLimit: 8,
  };
  const renderer = createRenderer(React.createElement(AgentStepDisplay, { ...props, turnComplete: false }));
  assert.equal(renderer.text(renderer.container).includes('LATEST'), true);
  renderer.update(React.createElement(AgentStepDisplay, { ...props, turnComplete: true }));
  assert.equal(renderer.text(renderer.container).includes('LATEST'), false);
  renderer.unmount();
});

test('MCP gateway call and observation cards display actual targets while preserving gateway identity', () => {
  const renderer = createRenderer(React.createElement(AgentStepDisplay, {
    steps: [
      {id:'gateway-call',step_type:'tool_call',name:'call_mcp_tool',input:{server:'rea',name:'open_binary',arguments:{path:'/tmp/example'}}},
      {id:'gateway-result',step_type:'observation',content:JSON.stringify({status:'completed',server:'rea',name:'open_binary',structuredContent:{}})},
    ],
  }));
  const labels = renderer.findAll((node:any) => node.type === 'code' && renderer.text(node) === 'rea/open_binary');
  assert.equal(labels.length,2);
  assert.equal(labels[0].props.title,'call_mcp_tool → rea/open_binary');
  renderer.unmount();
});

test('OrchestrationView computes completed/failed/total and stage counts from ordinaryStages excluding parallel children', () => {
  const renderer = createRenderer(React.createElement(AgentStepDisplay, {
    webUIConfig: testWebUIConfig,
    steps: [
      {
        id: 'orch-plan',
        step_type: 'orchestration',
        orchestration_type: 'plan',
        stages: [
          {
            stage_id: 1,
            parallel: true,
            tools: [
              { call_id: 'child-1', name: 'dispatching_parallel_agent', args: { child_id: 'a' }, status: 'completed' },
              { call_id: 'child-2', name: 'dispatching_parallel_agent', args: { child_id: 'b' }, status: 'completed' },
            ],
          },
          {
            stage_id: 2,
            parallel: true,
            tools: [
              { call_id: 'tool-1', name: 'read_file', args: { path: 'a.txt' }, status: 'completed' },
              { call_id: 'tool-2', name: 'write_file', args: { path: 'b.txt' }, status: 'failed' },
              { call_id: 'child-3', name: 'dispatching_parallel_agent', args: { child_id: 'c' }, status: 'completed' },
            ],
          },
        ],
        orchestration_summary: {
          total: 5,
          completed: 4,
          failed: 1,
          skipped: 0,
          timeout: 0,
          duration_ms: 800,
        },
      },
    ],
  }));

  const renderedText = renderer.text(renderer.container);
  assert.match(renderedText, /🎯 编排执行 \(2 个工具\)/);
  assert.doesNotMatch(renderedText, /个阶段|Stage \d+/);
  assert.match(renderedText, /1\/2 成功/);
  assert.match(renderedText, /完成: 1 \| 失败: 1$/);
  assert.doesNotMatch(renderedText, /4\/5 成功/);
  renderer.unmount();
});

test('OrchestrationToolCard expands to show full arguments, full output, and errors without stage labels', () => {
  const longCmd = 'find /home/example/project/with/a/very/long/directory/path/exceeding/thirty/characters --name "*.npy"';
  const longResult = `${'line\n'.repeat(60)}FINAL_RESULT_TAIL_MARKER`;
  const renderer = createRenderer(React.createElement(AgentStepDisplay, {
    bubbleCharacterLimit: 20_000,
    steps: [
      {
        id: 'orch-full',
        step_type: 'orchestration',
        orchestration_type: 'plan',
        stages: [
          {
            stage_id: 0,
            parallel: true,
            tools: [
              {
                call_id: 'call-1',
                name: 'exec_command',
                args: { command: longCmd },
                status: 'completed',
                result_preview: longResult,
                duration_ms: 100,
              },
              {
                call_id: 'call-2',
                name: 'read_file',
                args: { file_path: '/tmp/missing.txt' },
                status: 'failed',
                error: 'Permission denied on /tmp/missing.txt',
                duration_ms: 50,
              },
            ],
          },
        ],
        orchestration_summary: {
          total: 2,
          completed: 1,
          failed: 1,
          skipped: 0,
          timeout: 0,
          duration_ms: 150,
        },
      },
    ],
  }));

  const buttons = renderer.findAll((node: any) => node.type === 'button' && node.props['aria-expanded'] === false);
  assert.equal(buttons.length, 2);
  renderer.click(buttons[0]);
  renderer.click(buttons[1]);

  const renderedText = renderer.text(renderer.container);
  assert.equal(renderedText.includes(JSON.stringify(longCmd)), true);
  assert.match(renderedText, /FINAL_RESULT_TAIL_MARKER/);
  assert.match(renderedText, /Permission denied on \/tmp\/missing\.txt/);
  renderer.unmount();
});

test('AgentStepDisplay and AssistantReasoningSection honor custom component_titles templates', () => {
  const webUIConfig = {
    components: {
      component_titles: {
        thought: '#{index} thought',
        tool_call: '#{index} tool',
        observation: '#{index} observation',
        orchestration: 'Parallel ({count})',
        thinking_chain: 'Steps ({count})',
        reasoning_collapsed: 'Show reasoning',
        reasoning_expanded: 'Hide reasoning',
      },
    },
  };
  const renderer = createRenderer(React.createElement(AgentStepDisplay, {
    webUIConfig,
    steps: [
      ...Array.from({ length: 40 }, (_, idx) => ({ id: `t-${idx}`, step_type: 'thought' as const, content: 'x' })),
      { id: 'obs-41', step_type: 'observation' as const, content: 'obs body' },
      {
        id: 'orch',
        step_type: 'orchestration' as const,
        orchestration_type: 'plan' as const,
        stages: [{ stage_id: 0, parallel: true, tools: [{ call_id: 'c1', name: 'list_skills', args: {}, status: 'completed' as const }] }],
      },
    ],
  }));
  const stepText = renderer.text(renderer.container);
  assert.match(stepText, /Steps \(42\)/);
  assert.match(stepText, /#1 thought/);
  assert.match(stepText, /#41 observation/);
  assert.match(stepText, /Parallel \(1\)/);
  assert.doesNotMatch(stepText, /👁|🤔|🎯|观察结果|思维链/);
  renderer.unmount();

  const reasoningRenderer = createRenderer(React.createElement(AssistantReasoningSection, {
    messageId: 'm1',
    reasoning: 'thinking...',
    collapsed: true,
    defaultExpanded: false,
    isStreaming: false,
    webUIConfig,
    onToggle() {},
  }));
  assert.match(reasoningRenderer.text(reasoningRenderer.container), /Show reasoning/);
  reasoningRenderer.update(React.createElement(AssistantReasoningSection, {
    messageId: 'm1',
    reasoning: 'thinking...',
    collapsed: false,
    defaultExpanded: true,
    isStreaming: false,
    webUIConfig,
    onToggle() {},
  }));
  assert.match(reasoningRenderer.text(reasoningRenderer.container), /Hide reasoning/);
  reasoningRenderer.unmount();
});

test('omitted or blank component_titles render no fallback title text', () => {
  const renderer = createRenderer(React.createElement(AgentStepDisplay, {
    steps: [
      { id: 't1', step_type: 'thought', content: 'thought body' },
      { id: 'obs1', step_type: 'observation', content: 'obs body' },
      {
        id: 'orch1',
        step_type: 'orchestration',
        orchestration_type: 'plan',
        stages: [{ stage_id: 0, parallel: true, tools: [{ call_id: 'c1', name: 'read_file', args: {}, status: 'completed' }] }],
        orchestration_summary: { total: 1, completed: 1, failed: 0, skipped: 0, timeout: 0, duration_ms: 100 },
      },
    ],
  }));
  const stepText = renderer.text(renderer.container);
  assert.match(stepText, /thought body/);
  assert.match(stepText, /obs body/);
  assert.doesNotMatch(stepText, /思维链|思考|观察结果|编排执行|🤔|👁|🎯|#1|#2/);
  renderer.unmount();

  const reasoningRenderer = createRenderer(React.createElement(AssistantReasoningSection, {
    messageId: 'm-empty',
    reasoning: 'reasoning body',
    collapsed: false,
    defaultExpanded: true,
    isStreaming: false,
    onToggle() {},
  }));
  const reasoningText = reasoningRenderer.text(reasoningRenderer.container);
  assert.match(reasoningText, /reasoning body/);
  assert.doesNotMatch(reasoningText, /展开推理过程|收起推理过程/);
  reasoningRenderer.unmount();
});

test('AgentStepDisplay stays expanded on turnComplete when no final answer exists and folds once final answer arrives', () => {
  const baseProps = {
    steps: [{ id: 'thought-last', step_type: 'thought', content: '正在停留在思考阶段等待指令' }],
    webUIConfig: testWebUIConfig,
    autoFoldOnTurnComplete: true,
    defaultCollapsed: false,
  };
  const renderer = createRenderer(React.createElement(AgentStepDisplay, {
    ...baseProps,
    turnComplete: true,
    hasFinalAnswer: false,
  }));
  const toggle = () => renderer.findOne((node: any) => node.type === 'button' && renderer.text(node).includes('思维链'));

  assert.equal(toggle().props['aria-expanded'], true);
  assert.equal(renderer.text(renderer.container).includes('正在停留在思考阶段等待指令'), true);

  renderer.update(React.createElement(AgentStepDisplay, {
    ...baseProps,
    turnComplete: true,
    hasFinalAnswer: true,
  }));
  assert.equal(toggle().props['aria-expanded'], false);
  assert.equal(renderer.text(renderer.container).includes('正在停留在思考阶段等待指令'), false);
  renderer.unmount();
});
