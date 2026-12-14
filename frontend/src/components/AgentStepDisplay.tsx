'use client';

import React, { useEffect, useState } from 'react';
import { ChevronDown, ChevronRight } from 'lucide-react';
import type { AgentStep, OrchestrationStage, OrchestrationTool, OrchestrationSummary } from '@/lib/api';
import { getDispatchCardCopy, getDispatchCardLiveText, getDispatchMarqueeSegments } from '@/lib/dispatch-message';
import { getOrdinaryOrchestrationStages } from '@/lib/timeline-projection';
import { getAgentToolDisplayName } from '@/lib/mcp-tool-display';
import {
  formatWebUIComponentTitle,
  getWebUIComponentTitles,
  type WebUIComponentTitles,
  type WebUIConfig,
} from '@/lib/web-ui-config';
import CollapsibleBubbleContent from './CollapsibleBubbleContent';

/**
 * 步骤颜色映射
 */
const STEP_COLORS: Record<string, { bg: string; border: string; text: string }> = {
  thought: {
    bg: 'bg-blue-50 dark:bg-blue-900/20',
    border: 'border-blue-200 dark:border-blue-800',
    text: 'text-blue-700 dark:text-blue-300',
  },
  tool_call: {
    bg: 'bg-amber-50 dark:bg-amber-900/20',
    border: 'border-amber-200 dark:border-amber-800',
    text: 'text-amber-700 dark:text-amber-300',
  },
  observation: {
    bg: 'bg-green-50 dark:bg-green-900/20',
    border: 'border-green-200 dark:border-green-800',
    text: 'text-green-700 dark:text-green-300',
  },
  orchestration: {
    bg: 'bg-indigo-50 dark:bg-indigo-900/20',
    border: 'border-indigo-200 dark:border-indigo-700/50',
    text: 'text-indigo-700 dark:text-indigo-300',
  },
  dispatch: {
    bg: 'bg-slate-900',
    border: 'border-slate-700',
    text: 'text-slate-100',
  },
};

/**
 * 格式化工具调用输入
 */
function formatToolInput(input: string | Record<string, unknown> | undefined): string {
  if (!input) return '';
  if (typeof input === 'string') return input;
  try {
    return JSON.stringify(input, null, 2);
  } catch {
    return String(input);
  }
}

const WAITING_TOOL_NAMES = new Set([
  'search_and_fetch',
  'wikipedia_search_and_fetch',
]);

/** Status icon for orchestration tool */
const ORCH_STATUS_ICON: Record<string, string> = {
  pending: '⏳',
  running: '🔄',
  completed: '✅',
  failed: '❌',
  skipped: '⏭️',
  timeout: '⏰',
  aborted: '⏹️',
};

const ORCH_STATUS_COLORS: Record<string, string> = {
  pending: 'text-gray-400 dark:text-gray-500',
  running: 'text-blue-500 dark:text-blue-400',
  completed: 'text-green-500 dark:text-green-400',
  failed: 'text-red-500 dark:text-red-400',
  skipped: 'text-yellow-500 dark:text-yellow-400',
  timeout: 'text-orange-500 dark:text-orange-400',
};

function OrchestrationToolCard({
  tool,
  turnComplete,
  bubbleCharacterLimit,
}: {
  tool: OrchestrationTool;
  turnComplete: boolean;
  bubbleCharacterLimit: number;
}) {
  const [expanded, setExpanded] = useState(false);
  const missingOutcome = turnComplete && (tool.status === 'running' || tool.status === 'pending');
  const icon = missingOutcome ? '❔' : ORCH_STATUS_ICON[tool.status] || '❓';
  const displayName = getAgentToolDisplayName(tool.name, tool.args, tool.result_preview);
  const args = tool.args ?? {};
  const argEntries = Object.entries(args);
  const formattedArgs = argEntries.length > 0 ? formatToolInput(args) : '';
  const hasDetails = Boolean(formattedArgs || tool.result_preview || tool.error);

  return (
    <div className={`border border-gray-200 dark:border-gray-700 rounded-md p-2 bg-white/50 dark:bg-gray-800/50 ${expanded ? 'w-full' : 'min-w-[140px] max-w-full'}`}>
      <button
        type="button"
        className="flex w-full items-center gap-1 cursor-pointer text-left"
        onClick={() => setExpanded(!expanded)}
        aria-expanded={expanded}
      >
        {hasDetails && (expanded
          ? <ChevronDown className="w-3 h-3 flex-shrink-0 text-gray-400" />
          : <ChevronRight className="w-3 h-3 flex-shrink-0 text-gray-400" />)}
        <span title={missingOutcome ? '未收到最终状态' : tool.status}>{icon}</span>
        {missingOutcome && <span className="text-xs text-gray-500">未收到最终状态</span>}
        <span className="font-mono text-xs text-gray-700 dark:text-gray-200 truncate" title={displayName === tool.name ? tool.name : `${tool.name} → ${displayName}`}>{displayName}</span>
        {tool.duration_ms != null && (
          <span className="text-xs text-gray-400 dark:text-gray-500 ml-auto flex-shrink-0">{(tool.duration_ms / 1000).toFixed(1)}s</span>
        )}
      </button>
      {!expanded && argEntries.length > 0 && (
        <div className="text-xs text-gray-500 truncate mt-0.5">
          {argEntries.slice(0, 2).map(([k, v]) => `${k}: ${typeof v === 'string' ? v : JSON.stringify(v)}`).join(', ')}
        </div>
      )}
      {expanded && (
        <div className="mt-2 space-y-2 border-t border-gray-200 dark:border-gray-700 pt-2">
          {formattedArgs && (
            <div>
              <div className="text-[11px] font-medium text-gray-500 dark:text-gray-400">参数</div>
              <CollapsibleBubbleContent content={formattedArgs} limit={bubbleCharacterLimit}>
                {(displayContent) => (
                  <pre className="text-xs text-gray-700 dark:text-gray-300 mt-1 whitespace-pre-wrap break-words font-mono leading-relaxed">
                    {displayContent}
                  </pre>
                )}
              </CollapsibleBubbleContent>
            </div>
          )}
          {tool.result_preview && (
            <div>
              <div className="text-[11px] font-medium text-gray-500 dark:text-gray-400">输出</div>
              <CollapsibleBubbleContent content={tool.result_preview} limit={bubbleCharacterLimit}>
                {(displayContent) => (
                  <pre className="text-xs text-gray-700 dark:text-gray-300 mt-1 whitespace-pre-wrap break-words font-mono leading-relaxed">
                    {displayContent}
                  </pre>
                )}
              </CollapsibleBubbleContent>
            </div>
          )}
          {tool.error && (
            <div>
              <div className="text-[11px] font-medium text-red-600 dark:text-red-400">错误</div>
              <CollapsibleBubbleContent content={tool.error} limit={bubbleCharacterLimit}>
                {(displayContent) => (
                  <pre className="text-xs text-red-600 dark:text-red-400 mt-1 whitespace-pre-wrap break-words font-mono leading-relaxed">
                    {displayContent}
                  </pre>
                )}
              </CollapsibleBubbleContent>
            </div>
          )}
        </div>
      )}
    </div>
  );
}

function OrchestrationView({ stages, summary, turnComplete, bubbleCharacterLimit, titleTemplate }: {
  turnComplete: boolean;
  stages: OrchestrationStage[];
  summary?: OrchestrationSummary;
  bubbleCharacterLimit: number;
  titleTemplate: string;
}) {
  const [collapsed, setCollapsed] = useState(false);
  const ordinaryStages = getOrdinaryOrchestrationStages(stages);
  const ordinaryTools = ordinaryStages.flatMap((stage) => stage.tools);
  const totalTools = ordinaryTools.length;
  const completedTools = ordinaryTools.filter((tool) => tool.status === 'completed').length;
  const failedTools = ordinaryTools.filter((tool) => tool.status === 'failed').length;
  const timeoutTools = ordinaryTools.filter((tool) => tool.status === 'timeout').length;
  const skippedTools = ordinaryTools.filter((tool) => tool.status === 'skipped').length;
  const abortedTools = ordinaryTools.filter((tool) => tool.status === 'aborted').length;
  const elapsedMs = summary?.duration_ms;
  const elapsed = typeof elapsedMs === 'number' && Number.isFinite(elapsedMs) && elapsedMs >= 0
    ? `${(elapsedMs / 1000).toFixed(1)}s`
    : undefined;

  if (ordinaryStages.length === 0) {
    return null;
  }

  const summaryParts = [
    ...(elapsed ? [`总耗时: ${elapsed}`] : []),
    `完成: ${completedTools}`,
    ...(failedTools > 0 ? [`失败: ${failedTools}`] : []),
    ...(timeoutTools > 0 ? [`超时: ${timeoutTools}`] : []),
    ...(abortedTools > 0 ? [`中止: ${abortedTools}`] : []),
    ...(skippedTools > 0 ? [`跳过: ${skippedTools}`] : []),
  ];

  const orchTitle = formatWebUIComponentTitle(titleTemplate, { count: totalTools });

  return (
    <div className="border border-indigo-200 dark:border-indigo-700/50 rounded-lg p-3 bg-indigo-50/50 dark:bg-indigo-900/20 my-2">
      {/* Header */}
      <button
        type="button"
        aria-expanded={!collapsed}
        className="flex items-center gap-2 w-full text-left"
        onClick={() => setCollapsed(!collapsed)}
      >
        {collapsed ? <ChevronRight className="w-3.5 h-3.5" /> : <ChevronDown className="w-3.5 h-3.5" />}
        {orchTitle && (
          <span className="text-sm font-medium text-indigo-700 dark:text-indigo-300">
            {orchTitle}
          </span>
        )}
        {summary && (
          <span className="text-xs text-gray-500 dark:text-gray-400 ml-auto">
            {completedTools}/{totalTools} 成功{elapsed && ` · ${elapsed}`}
          </span>
        )}
      </button>

      {!collapsed && (
        <div className="mt-2 space-y-2">
          <div className="flex flex-wrap gap-2">
            {ordinaryTools.map((tool) => (
              <OrchestrationToolCard
                key={tool.call_id}
                tool={tool}
                turnComplete={turnComplete}
                bubbleCharacterLimit={bubbleCharacterLimit}
              />
            ))}
          </div>

          {/* Summary bar */}
          {summary && (
            <div className="text-xs text-gray-500 dark:text-gray-400 pt-1 border-t border-gray-300 dark:border-gray-700">
              {summaryParts.join(' | ')}
            </div>
          )}
        </div>
      )}
    </div>
  );
}

function DispatchCard({ step }: { step: AgentStep }) {
  const isRunning = step.dispatch_status === 'running';
  const { statusText, subText } = getDispatchCardCopy(step);
  const liveText = getDispatchCardLiveText(step);
  const marqueeTrackClassName = isRunning
    ? 'dispatch-marquee-track is-running'
    : 'dispatch-marquee-track';
  const marqueeSegments = getDispatchMarqueeSegments(liveText, isRunning);

  return (
    <div className="rounded-xl border border-slate-700 bg-slate-900 text-slate-100 overflow-hidden shadow-sm">
      <div className="px-4 py-3">
        <div className="flex items-start gap-3">
          <span className="relative mt-1 inline-flex h-1.5 w-1.5 flex-shrink-0 rounded-full bg-amber-500">
            {isRunning && <span className="absolute inset-[-4px] rounded-full bg-amber-400/20 animate-ping motion-reduce:animate-none" />}
          </span>
          <div className="min-w-0 flex-1">
            <div className="text-sm font-medium text-slate-100">{statusText}</div>
            <div
              className="mt-2 overflow-hidden text-xs text-slate-300"
              role="status"
              aria-live={isRunning ? 'polite' : 'off'}
            >
              <div className="dispatch-marquee-window">
                <div className={marqueeTrackClassName}>
                  {marqueeSegments.map((segment, segmentIndex) => (
                    <span
                      key={`${segmentIndex}-${segment}`}
                      className="dispatch-marquee-segment"
                      aria-hidden={segmentIndex > 0 ? true : undefined}
                    >
                      {segment}
                    </span>
                  ))}
                </div>
                {isRunning && (
                  <span className="dispatch-scan-overlay" />
                )}
              </div>
            </div>
          </div>
        </div>
      </div>
    </div>
  );
}

/**
 * 单个步骤卡片
 */
function StepCard({
  step,
  index,
  isLatestStep,
  isLatestActiveStep,
  turnComplete,
  bubbleCharacterLimit,
  titles,
}: {
  step: AgentStep;
  index: number;
  isLatestStep: boolean;
  isLatestActiveStep: boolean;
  turnComplete: boolean;
  bubbleCharacterLimit: number;
  titles: WebUIComponentTitles;
}) {
  const colors = STEP_COLORS[step.step_type] || STEP_COLORS.thought;

  const isStreaming = step.partial === true;
  const [rawToolCallExpanded, setRawToolCallExpanded] = useState(false);

  // Handle orchestration steps
  if (step.step_type === 'orchestration' && step.orchestration_type === 'plan' && step.stages) {
    return (
      <OrchestrationView
        stages={step.stages}
        summary={step.orchestration_summary}
        turnComplete={turnComplete}
        bubbleCharacterLimit={bubbleCharacterLimit}
        titleTemplate={titles.orchestration}
      />
    );
  }
  // orchestration update/done events are handled in page state management, not rendered directly
  if (step.step_type === 'orchestration') {
    return null;
  }

  if (step.step_type === 'dispatch') {
    return <DispatchCard step={step} />;
  }

  const stepTitle = step.step_type === 'thought' || step.step_type === 'tool_call' || step.step_type === 'observation'
    ? formatWebUIComponentTitle(titles[step.step_type], { index: index + 1 })
    : `📌 #${index + 1} ${step.step_type}`;
  const fullContent = step.step_type === 'tool_call'
    ? `${step.name || ''}(${formatToolInput(step.input)})`
    : (step.content || '');
  const displayName = step.step_type === 'tool_call' || step.step_type === 'observation'
    ? getAgentToolDisplayName(step.name, step.input, step.content)
    : undefined;
  const shouldShowWaitingHourglass = step.step_type === 'tool_call'
    && Boolean(step.name && WAITING_TOOL_NAMES.has(step.name))
    && isLatestStep;
  const hasHeader = Boolean(stepTitle || displayName || shouldShowWaitingHourglass || isStreaming);

  return (
    <div className={`border rounded-lg ${colors.border} ${colors.bg} overflow-hidden`}>
      {hasHeader && (
        <div className="w-full flex items-center gap-2 px-3 py-2 text-left text-sm">
          {stepTitle && (
            <span className={`font-medium flex-shrink-0 ${colors.text}`}>
              {stepTitle}
            </span>
          )}
          {displayName && (
            <code className={`text-xs px-1.5 py-0.5 rounded break-all ${colors.text} bg-white/50 dark:bg-black/20`}
              title={step.name && displayName !== step.name ? `${step.name} → ${displayName}` : displayName}>
              {displayName}
            </code>
          )}
          <span className="flex-1 min-w-0" />
          {shouldShowWaitingHourglass && (
            <span
              className="tool-wait-hourglass text-base flex-shrink-0"
              aria-label="工具执行中，请耐心等待"
              role="status"
            >
              ⏳
            </span>
          )}
          {/* 流式输出中显示呼吸光标 */}
          {isStreaming && (
            <span className={`inline-block w-1.5 h-3.5 rounded-sm ${colors.text} opacity-80 animate-pulse flex-shrink-0`} />
          )}
        </div>
      )}

      <div className={hasHeader ? 'px-3 pb-2' : 'px-3 py-2'}>
        <CollapsibleBubbleContent content={fullContent} limit={bubbleCharacterLimit} streaming={isStreaming || isLatestActiveStep}>
          {(displayContent) => (
            <pre className="text-xs text-gray-700 dark:text-gray-300 whitespace-pre-wrap break-words font-mono leading-relaxed">
              {displayContent}
            </pre>
          )}
        </CollapsibleBubbleContent>
        {step.step_type === 'thought' && step.raw_tool_call && (
          <div className="mt-2 border-t border-blue-200/70 pt-2 dark:border-blue-800/70">
            <button
              type="button"
              className="flex items-center gap-1 text-xs text-blue-700 dark:text-blue-300"
              aria-expanded={rawToolCallExpanded}
              onClick={() => setRawToolCallExpanded((expanded) => !expanded)}
            >
              {rawToolCallExpanded ? <ChevronDown className="h-3.5 w-3.5" /> : <ChevronRight className="h-3.5 w-3.5" />}
              {step.raw_tool_call_source === 'provider_payload' ? '查看 API 工具调用' : '查看原始工具调用'}
            </button>
            {rawToolCallExpanded && (
              <pre className="mt-2 max-h-72 overflow-auto whitespace-pre-wrap break-words rounded bg-white/60 p-2 text-xs text-gray-700 dark:bg-black/20 dark:text-gray-300">
                {step.raw_tool_call}
              </pre>
            )}
          </div>
        )}
      </div>
    </div>
  );
}

type AgentStepDisplayProps = {
  steps: AgentStep[];
  renderAfterStep?: (step: AgentStep, index: number) => React.ReactNode;
  bubbleCharacterLimit?: number;
  webUIConfig?: WebUIConfig;
  turnComplete?: boolean;
  hasFinalAnswer?: boolean;
  autoFoldOnTurnComplete?: boolean;
  defaultCollapsed?: boolean;
};

/**
 * Agent 步骤展示组件
 *
 * 以可折叠的卡片列表展示 Agent 执行过程中的思考、工具调用和观察结果。
 * defaultCollapsed 控制推理开始时的默认状态；完成后仅当产生最终答案时才按配置自动折叠。
 * 用户手动展开或收起后，手动状态优先。
 */
export default function AgentStepDisplay({
  steps,
  renderAfterStep,
  bubbleCharacterLimit = 20_000,
  webUIConfig,
  turnComplete = false,
  hasFinalAnswer = true,
  autoFoldOnTurnComplete = false,
  defaultCollapsed = false,
}: AgentStepDisplayProps) {
  const shouldAutoFold = autoFoldOnTurnComplete && turnComplete && hasFinalAnswer;
  const [collapsed, setCollapsed] = useState(defaultCollapsed || shouldAutoFold);
  const [manualOverride, setManualOverride] = useState(false);

  useEffect(() => {
    if (!manualOverride) {
      setCollapsed(defaultCollapsed || shouldAutoFold);
    }
  }, [defaultCollapsed, shouldAutoFold, manualOverride]);

  if (steps.length === 0) return null;

  const titles = getWebUIComponentTitles(webUIConfig);
  const chainTitle = formatWebUIComponentTitle(titles.thinking_chain, { count: steps.length });

  return (
    <div className="mb-2">
      <button
        type="button"
        aria-expanded={!collapsed}
        onClick={() => {
          setManualOverride(true);
          setCollapsed(!collapsed);
        }}
        className="flex items-center gap-1 text-xs text-gray-500 dark:text-gray-400 hover:text-gray-700 dark:hover:text-gray-300 mb-1"
      >
        {collapsed ? <ChevronRight className="w-3 h-3" /> : <ChevronDown className="w-3 h-3" />}
        {chainTitle && <span>{chainTitle}</span>}
      </button>

      {!collapsed && (
        <div className="space-y-1.5">
          {steps.map((step, i) => (
            <React.Fragment key={step.id || `${step.step_type}-${i}`}>
              <StepCard
                step={step}
                index={i}
                isLatestStep={i === steps.length - 1}
                isLatestActiveStep={i === steps.length - 1 && !turnComplete}
                turnComplete={turnComplete}
                bubbleCharacterLimit={bubbleCharacterLimit}
                titles={titles}
              />
              {renderAfterStep?.(step, i)}
            </React.Fragment>
          ))}
        </div>
      )}
    </div>
  );
}
