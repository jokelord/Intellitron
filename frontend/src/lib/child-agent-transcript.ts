import { mergeOrchestrationProgress } from './orchestration-progress.ts';
import { createClientStepId, type AgentStep, type ChildAgentStreamEvent } from './api.ts';
import {
  mergeAgentMessageIntoList,
  type AgentMessageView,
} from './message-types.ts';
import { projectTimelineEvent, type TimelineEvent } from './timeline-projection.ts';

export type ChildTranscriptStatus = 'connecting' | 'running' | 'completed' | 'failed' | 'aborted' | 'timeout' | 'disconnected';

export interface ChildTranscriptTurn {
  id: string;
  childName: string;
  assignedTask: string;
  dispatchId?: string;
  callId?: string;
  assignmentId?: string;
  orchestrationId?: string;
  steps: AgentStep[];
  content: string;
  status: ChildTranscriptStatus;
  error: string | null;
  reusedContext?: boolean;
  priorStepCount?: number;
  messages?: AgentMessageView[];
}

export interface ChildTranscriptState {
  childName: string;
  turns: ChildTranscriptTurn[];
  truncationNotice: string | null;
  status: ChildTranscriptStatus;
  error: string | null;
}

function stringValue(value: unknown): string | undefined {
  return typeof value === 'string' ? value : undefined;
}

function nonEmptyString(value: unknown): string | undefined {
  return typeof value === 'string' && value.trim().length > 0 ? value : undefined;
}

function isTerminalTurnStatus(status: ChildTranscriptStatus): boolean {
  return status === 'completed' || status === 'failed' || status === 'aborted' || status === 'timeout';
}

function numberValue(value: unknown): number | undefined {
  return typeof value === 'number' ? value : undefined;
}

function recordValue(value: unknown): Record<string, unknown> | undefined {
  return value && typeof value === 'object' && !Array.isArray(value)
    ? value as Record<string, unknown>
    : undefined;
}

export function childAgentStreamEventToStep(event: ChildAgentStreamEvent): AgentStep | null {
  if (event.type === 'agent_step') {
    return {
      id: stringValue(event.step_id) ?? createClientStepId(stringValue(event.step_type) ?? 'step'),
      step_type: stringValue(event.step_type) as AgentStep['step_type'],
      content: stringValue(event.content),
      raw_tool_call: stringValue(event.raw_tool_call),
      ...(event.raw_tool_call_source === 'model_text' || event.raw_tool_call_source === 'provider_payload'
        ? { raw_tool_call_source: event.raw_tool_call_source } : {}),
      name: stringValue(event.name),
      input: recordValue(event.input) ?? stringValue(event.input),
      partial: typeof event.partial === 'boolean' ? event.partial : undefined,
      dispatch_status: stringValue(event.dispatch_status) as AgentStep['dispatch_status'],
      dispatch_stage: stringValue(event.dispatch_stage) as AgentStep['dispatch_stage'],
      dispatch_kind: stringValue(event.dispatch_kind) as AgentStep['dispatch_kind'],
      dispatch_target_agent: stringValue(event.dispatch_target_agent),
      dispatch_message: stringValue(event.dispatch_message),
      dispatch_id: stringValue(event.dispatch_id),
      display_slot: stringValue(event.display_slot) as AgentStep['display_slot'],
    };
  }

  if (event.type === 'orchestration_plan') {
    return {
      id: stringValue(event.step_id) ?? createClientStepId('orchestration'),
      step_type: 'orchestration',
      ...(typeof event.orchestration_id === 'string' && { orchestration_id: event.orchestration_id }),
      orchestration_type: 'plan',
      stages: Array.isArray(event.stages) ? event.stages as AgentStep['stages'] : undefined,
    };
  }

  if (event.type === 'orchestration_update') {
    return {
      id: stringValue(event.step_id) ?? createClientStepId('orchestration'),
      step_type: 'orchestration',
      ...(typeof event.orchestration_id === 'string' && { orchestration_id: event.orchestration_id }),
      orchestration_type: 'update',
      orchestration_update: {
        call_id: stringValue(event.call_id) ?? '',
        status: stringValue(event.status) as NonNullable<AgentStep['orchestration_update']>['status'],
        error: stringValue(event.error),
        result_preview: stringValue(event.result_preview),
        duration_ms: numberValue(event.duration_ms),
      },
    };
  }

  if (event.type === 'orchestration_done') {
    return {
      id: stringValue(event.step_id) ?? createClientStepId('orchestration'),
      step_type: 'orchestration',
      ...(typeof event.orchestration_id === 'string' && { orchestration_id: event.orchestration_id }),
      orchestration_type: 'done',
      orchestration_summary: {
        total: numberValue(event.total_tools) ?? numberValue(event.total) ?? 0,
        completed: numberValue(event.completed) ?? 0,
        failed: numberValue(event.failed) ?? 0,
        skipped: numberValue(event.skipped) ?? 0,
        timeout: numberValue(event.timeout) ?? 0,
        ...(typeof event.aborted === 'number' && { aborted: event.aborted }),
        duration_ms: numberValue(event.duration_ms) ?? 0,
      },
    };
  }

  return null;
}

function makeTurn(event: ChildAgentStreamEvent, fallbackIndex: number): ChildTranscriptTurn {
  const childName = stringValue(event.child_name) ?? 'Child agent';
  const assignmentId = nonEmptyString(event.assignment_id);
  const orchestrationId = nonEmptyString(event.orchestration_id);
  return {
    id: stringValue(event.turn_id) ?? stringValue(event.seq) ?? `turn-${fallbackIndex}`,
    childName,
    assignedTask: stringValue(event.task) ?? stringValue(event.assigned_task) ?? '',
    dispatchId: stringValue(event.dispatch_id),
    callId: stringValue(event.call_id),
    ...(assignmentId ? { assignmentId } : {}),
    ...(orchestrationId ? { orchestrationId } : {}),
    steps: [],
    content: '',
    status: 'running',
    error: null,
    reusedContext: typeof event.reused_context === 'boolean' ? event.reused_context : undefined,
    priorStepCount: numberValue(event.prior_step_count),
  };
}

function finalizeTurnSteps(steps: AgentStep[]): AgentStep[] {
  let changed = false;
  const next = steps.map((step) => {
    if (step.step_type === 'thought' && step.partial) {
      changed = true;
      return { ...step, partial: false };
    }
    return step;
  });
  return changed ? next : steps;
}

export function markChildTranscriptDisconnected(state: ChildTranscriptState): ChildTranscriptState {
  if (state.status !== 'connecting' && state.status !== 'running') {
    return state;
  }
  return {
    ...state,
    turns: state.turns.map((turn) => (
      turn.status === 'running'
        ? { ...turn, steps: finalizeTurnSteps(turn.steps), status: 'disconnected' }
        : turn
    )),
    status: 'disconnected',
    error: state.error ?? 'Stream disconnected before the child agent finished.',
  };
}

export function markChildTranscriptFailed(
  state: ChildTranscriptState,
  message: string,
): ChildTranscriptState {
  return {
    ...state,
    turns: state.turns.map((turn) => (
      turn.status === 'running'
        ? {
            ...turn,
            steps: finalizeTurnSteps(turn.steps),
            status: 'failed',
            error: turn.error ?? message,
          }
        : turn
    )),
    status: 'failed',
    error: message,
  };
}

function findTargetTurnIndex(
  turns: ChildTranscriptTurn[],
  event: ChildAgentStreamEvent,
): number {
  const nestedEvent = recordValue(event.event);
  const assignmentId = nonEmptyString(event.assignment_id) ?? nonEmptyString(nestedEvent?.assignment_id);
  if (assignmentId) {
    return turns.findLastIndex((turn) => turn.assignmentId === assignmentId);
  }

  const dispatchId = nonEmptyString(event.dispatch_id) ?? nonEmptyString(nestedEvent?.dispatch_id);
  const callId = nonEmptyString(event.call_id) ?? nonEmptyString(nestedEvent?.call_id);
  if (dispatchId && callId) {
    const matchedIndex = turns.findLastIndex(
      (turn) => turn.dispatchId === dispatchId && turn.callId === callId,
    );
    if (matchedIndex !== -1) {
      return matchedIndex;
    }
    if (turns.length > 0 && turns.every((turn) => !turn.dispatchId && !turn.callId)) {
      return turns.length - 1;
    }
    return -1;
  }

  return turns.length - 1;
}

function hasExplicitTurnRoutingMetadata(event: ChildAgentStreamEvent): boolean {
  const nestedEvent = recordValue(event.event);
  const assignmentId = nonEmptyString(event.assignment_id) ?? nonEmptyString(nestedEvent?.assignment_id);
  if (assignmentId) {
    return true;
  }
  const dispatchId = nonEmptyString(event.dispatch_id) ?? nonEmptyString(nestedEvent?.dispatch_id);
  const callId = nonEmptyString(event.call_id) ?? nonEmptyString(nestedEvent?.call_id);
  return Boolean(dispatchId && callId);
}

function updateTurnForEvent(
  state: ChildTranscriptState,
  event: ChildAgentStreamEvent,
  updater: (turn: ChildTranscriptTurn) => ChildTranscriptTurn | null,
): { state: ChildTranscriptState; updatedIndex: number; updatedTurn: ChildTranscriptTurn | null } {
  let turns = state.turns;
  let targetIndex = findTargetTurnIndex(turns, event);

  if (targetIndex < 0) {
    if (turns.length === 0 && !hasExplicitTurnRoutingMetadata(event)) {
      turns = [makeTurn({ type: 'manager_assigned_task' }, 0)];
      targetIndex = 0;
    } else {
      return { state, updatedIndex: -1, updatedTurn: null };
    }
  }

  const currentTurn = turns[targetIndex];
  const nextTurn = updater(currentTurn);
  if (!nextTurn || nextTurn === currentTurn) {
    return { state, updatedIndex: -1, updatedTurn: null };
  }

  const nextTurns = turns.map((turn, index) => (index === targetIndex ? nextTurn : turn));
  return {
    state: {
      ...state,
      turns: nextTurns,
    },
    updatedIndex: targetIndex,
    updatedTurn: nextTurn,
  };
}

export function applyChildTranscriptEvent(
  state: ChildTranscriptState,
  event: ChildAgentStreamEvent,
): ChildTranscriptState {
  if (event.type === 'manager_assigned_task') {
    const turn = makeTurn(event, state.turns.length);
    return {
      ...state,
      childName: turn.childName,
      turns: [...state.turns, turn],
      status: 'running',
      error: null,
    };
  }

  if (event.type === 'truncated') {
    const dropped = typeof event.dropped_events === 'number' ? event.dropped_events : undefined;
    return {
      ...state,
      truncationNotice: stringValue(event.message)
        ?? `Earlier child agent events were truncated${dropped ? ` (${dropped} events)` : ''}.`,
    };
  }

  if (event.type === 'timeline_event') {
    const nested = recordValue(event.event);
    if (!nested || typeof nested.kind !== 'string') {
      return state;
    }
    const projection = projectTimelineEvent(nested as unknown as TimelineEvent);
    if (projection.kind !== 'agent_message') {
      return state;
    }
    const targetIndex = state.turns.findLastIndex(
      (turn) => turn.assignmentId === projection.assignmentId,
    );
    if (targetIndex < 0) {
      return state;
    }
    const targetTurn = state.turns[targetIndex];
    const nextMessages = mergeAgentMessageIntoList(targetTurn.messages ?? [], projection);
    if (nextMessages === targetTurn.messages) {
      return state;
    }
    return {
      ...state,
      turns: state.turns.map((turn, index) => (
        index === targetIndex
          ? { ...turn, messages: nextMessages }
          : turn
      )),
    };
  }

  if (event.type === 'content') {
    const content = stringValue(event.content) ?? '';
    const result = updateTurnForEvent(state, event, (turn) => {
      if (isTerminalTurnStatus(turn.status)) {
        return null;
      }
      return {
        ...turn,
        content: `${turn.content}${content}`,
        status: 'running',
      };
    });
    if (!result.updatedTurn) {
      return state;
    }
    const isLatestTurn = result.updatedIndex === result.state.turns.length - 1;
    return isLatestTurn
      ? { ...result.state, status: 'running' }
      : result.state;
  }

  if (event.type === 'done') {
    const finalReport = stringValue(event.final_report);
    const result = updateTurnForEvent(state, event, (turn) => {
      if (isTerminalTurnStatus(turn.status)) {
        return null;
      }
      return {
        ...turn,
        steps: finalizeTurnSteps(turn.steps),
        content: finalReport || turn.content,
        status: 'completed',
      };
    });
    if (!result.updatedTurn) {
      return state;
    }
    const isLatestTurn = result.updatedIndex === result.state.turns.length - 1;
    return isLatestTurn
      ? { ...result.state, status: 'completed' }
      : result.state;
  }

  if (event.type === 'error') {
    const error = stringValue(event.error) ?? stringValue(event.content) ?? 'Child agent failed';
    const status = event.status === 'timeout' ? 'timeout' : 'failed';
    const result = updateTurnForEvent(state, event, (turn) => {
      if (isTerminalTurnStatus(turn.status)) {
        return null;
      }
      return {
        ...turn,
        steps: finalizeTurnSteps(turn.steps),
        error,
        status,
      };
    });
    if (!result.updatedTurn) {
      return state;
    }
    const isLatestTurn = result.updatedIndex === result.state.turns.length - 1;
    return isLatestTurn
      ? { ...result.state, status, error }
      : result.state;
  }

  if (event.type === 'aborted') {
    const error = stringValue(event.error) ?? stringValue(event.content) ?? null;
    const result = updateTurnForEvent(state, event, (turn) => {
      if (isTerminalTurnStatus(turn.status)) {
        return null;
      }
      return {
        ...turn,
        steps: finalizeTurnSteps(turn.steps),
        error,
        status: 'aborted',
      };
    });
    if (!result.updatedTurn) {
      return state;
    }
    const isLatestTurn = result.updatedIndex === result.state.turns.length - 1;
    return isLatestTurn
      ? { ...result.state, status: 'aborted', error }
      : result.state;
  }

  const step = childAgentStreamEventToStep(event);
  if (!step) {
    return state;
  }

  const result = updateTurnForEvent(state, event, (turn) => {
    if (isTerminalTurnStatus(turn.status)) {
      return null;
    }
    return {
      ...turn,
      steps: mergeChildTranscriptStep(turn.steps, step),
      status: 'running',
    };
  });
  if (!result.updatedTurn) {
    return state;
  }
  const isLatestTurn = result.updatedIndex === result.state.turns.length - 1;
  return isLatestTurn
    ? { ...result.state, status: 'running' }
    : result.state;
}

export function mergeChildTranscriptStep(steps: AgentStep[], step: AgentStep): AgentStep[] {
  const lastStep = steps.length > 0 ? steps[steps.length - 1] : null;
  if (step.step_type === 'thought' && step.raw_tool_call && !step.content && lastStep?.step_type === 'thought') {
    return [
      ...steps.slice(0, -1),
      {
        ...lastStep,
        raw_tool_call: step.raw_tool_call,
        raw_tool_call_source: step.raw_tool_call_source,
        partial: step.partial ?? lastStep.partial,
      },
    ];
  }
  if (step.step_type === 'thought' && lastStep?.step_type === 'thought' && lastStep.partial) {
    return [
      ...steps.slice(0, -1),
      {
        ...lastStep,
        content: `${lastStep.content ?? ''}${step.content ?? ''}`,
        raw_tool_call: step.raw_tool_call ?? lastStep.raw_tool_call,
        raw_tool_call_source: step.raw_tool_call ? step.raw_tool_call_source : lastStep.raw_tool_call_source,
        partial: step.partial ?? false,
      },
    ];
  }

  if (step.step_type !== 'orchestration') {
    return [...steps, step];
  }

  if (step.orchestration_type === 'plan') {
    return [...steps, step];
  }

  return mergeOrchestrationProgress(steps, step);
}
