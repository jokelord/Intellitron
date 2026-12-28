import { isChatHistoryStartRef } from './local-memory.ts';
import type { OrchestrationStage } from './api';

export type ManagerChildStatus = 'pending' | 'running' | 'completed' | 'failed' | 'aborted' | 'timeout';
export type AgentMessageDirection = 'manager_to_child' | 'child_to_manager';
export type AgentMessageDeliveryState = 'queued' | 'delivered' | 'delivery_failed';
export type AgentMessageKind = 'instruction' | 'reply' | 'progress' | 'question' | 'delivery_failed' | 'result';

export interface TimelineEvent {
  kind: string;
  session_id?: string;
  turn_index?: number;
  chunks?: unknown;
  history_start_ref?: unknown;
  source?: string;
  message_id?: string;
  text?: string;
  partial?: boolean;
  display?: string;
  reasoning?: boolean;
  dispatch_id?: string;
  call_id?: string;
  assignment_id?: string;
  orchestration_id?: string;
  mailbox_seq?: number;
  direction?: AgentMessageDirection | (string & {});
  message_kind?: string;
  delivery_state?: AgentMessageDeliveryState | (string & {});
  reply_to?: string;
  failed_message_ids?: string[];
  failure_reason?: string;
  dispatch_kind?: 'routing' | 'secondary_handoff';
  display_slot?: 'before_body' | 'after_body';
  child_run_id?: string;
  child_name?: string;
  status?: ManagerChildStatus;
  assigned_task?: string;
  href?: string;
  final_preview?: string;
  error?: string;
  // Compact-related fields
  summary_message_id?: string;
  trigger?: 'auto' | 'manual';
  mode?: 'agent' | 'chat' | 'cycle';
  original_tokens?: number;
  threshold?: number;
  strategy?: 'performance' | 'utilization';
  metadata?: Record<string, unknown>;
}

export type TimelineProjection =
  | {
      kind: 'local_memory_retrieved';
      sessionId: string;
      turnIndex: number;
      chunks: { text: string }[];
      historyStartRef?: string;
    }
  | {
      kind: 'chat_chunk';
      messageId?: string;
      text: string;
      partial: boolean;
      reasoning?: boolean;
    }
  | {
      kind: 'dispatch_update';
      messageId?: string;
      dispatchId?: string;
      dispatchKind: 'routing' | 'secondary_handoff';
      displaySlot: 'before_body' | 'after_body';
      text: string;
      partial: boolean;
    }
  | {
      kind: 'manager_child_agent_update';
      dispatchId: string;
      callId: string;
      childRunId: string;
      childName: string;
      status: ManagerChildStatus;
      assignmentId?: string;
      orchestrationId?: string;
      assignedTask?: string;
      href?: string;
      finalPreview?: string;
      error?: string;
    }
  | {
      kind: 'agent_message';
      source: 'manager_agent' | 'basic_agent';
      messageId: string;
      mailboxSeq: number;
      assignmentId: string;
      dispatchId: string;
      callId: string;
      childRunId: string;
      childName: string;
      orchestrationId: string;
      direction: AgentMessageDirection;
      messageKind: AgentMessageKind;
      deliveryState: AgentMessageDeliveryState;
      text: string;
      replyTo?: string;
      failedMessageIds?: string[];
      failureReason?: string;
    }
  | {
      kind: 'compact_started';
      summaryMessageId: string;
      trigger: 'auto' | 'manual';
      mode: 'agent' | 'chat' | 'cycle';
      originalTokens?: number;
      threshold?: number;
      strategy?: 'performance' | 'utilization';
    }
  | {
      kind: 'compact_delta';
      summaryMessageId: string;
      text: string;
      partial: boolean;
    }
  | {
      kind: 'compact_completed';
      summaryMessageId: string;
      text: string;
      metadata?: Record<string, unknown>;
    }
  | {
      kind: 'compact_failed';
      summaryMessageId: string;
      reason: string;
      error?: string;
    }
  | {
      kind: 'noop';
    };

function isAgentMessageSource(value: unknown): value is 'manager_agent' | 'basic_agent' {
  return value === 'manager_agent' || value === 'basic_agent';
}

function isAgentMessageDirection(value: unknown): value is AgentMessageDirection {
  return value === 'manager_to_child' || value === 'child_to_manager';
}

function isAgentMessageDeliveryState(value: unknown): value is AgentMessageDeliveryState {
  return value === 'queued' || value === 'delivered' || value === 'delivery_failed';
}

function isAgentMessageTimelineKind(
  value: unknown,
): value is Exclude<AgentMessageKind, 'result'> {
  return (
    value === 'instruction'
    || value === 'reply'
    || value === 'progress'
    || value === 'question'
    || value === 'delivery_failed'
  );
}

function isNonEmptyString(value: unknown): value is string {
  return typeof value === 'string' && value.trim().length > 0;
}

export function projectTimelineEvent(event: TimelineEvent): TimelineProjection {
  if (event.kind === 'local_memory_retrieved') {
    if (typeof event.session_id !== 'string' || !event.session_id.trim()
      || !Number.isSafeInteger(event.turn_index) || (event.turn_index ?? -1) < 0
      || (event.history_start_ref !== undefined && !isChatHistoryStartRef(event.history_start_ref, event.session_id))
      || !Array.isArray(event.chunks)
      || !event.chunks.every((chunk: unknown) => typeof chunk === 'object' && chunk !== null
        && !Array.isArray(chunk) && typeof (chunk as { text?: unknown }).text === 'string')) {
      return { kind: 'noop' };
    }
    return {
      kind: 'local_memory_retrieved', sessionId: event.session_id, turnIndex: event.turn_index!,
      chunks: event.chunks.map((chunk: { text: string }) => ({ text: chunk.text })),
      ...(event.history_start_ref === undefined ? {} : { historyStartRef: event.history_start_ref as string }),
    };
  }

  if (
    event.kind === 'message_delta'
    && (event.source === 'coordinator_2' || event.source === 'chat')
    && event.display === 'chat_bubble'
  ) {
    return {
      kind: 'chat_chunk',
      messageId: event.message_id,
      text: event.text || '',
      partial: event.partial ?? false,
      reasoning: event.reasoning,
    };
  }

  if (event.kind === 'routing_delta') {
    return { kind: 'noop' };
  }

  if (event.kind === 'dispatch_delta' && event.display === 'dispatch_card') {
    return {
      kind: 'dispatch_update',
      messageId: event.message_id,
      dispatchId: event.dispatch_id,
      dispatchKind: event.dispatch_kind === 'secondary_handoff' ? 'secondary_handoff' : 'routing',
      displaySlot: event.display_slot === 'before_body' ? 'before_body' : 'after_body',
      text: event.text || '',
      partial: event.partial ?? false,
    };
  }

  if (event.kind === 'manager_child_agent_update') {
    return {
      kind: 'manager_child_agent_update',
      dispatchId: event.dispatch_id || '',
      callId: event.call_id || '',
      childRunId: event.child_run_id || '',
      childName: event.child_name || '',
      status: event.status ?? 'pending',
      ...(isNonEmptyString(event.assignment_id) ? { assignmentId: event.assignment_id } : {}),
      ...(isNonEmptyString(event.orchestration_id) ? { orchestrationId: event.orchestration_id } : {}),
      assignedTask: event.assigned_task,
      href: event.href,
      finalPreview: event.final_preview,
      error: event.error,
    };
  }

  if (event.kind === 'agent_message') {
    if (
      !isAgentMessageSource(event.source)
      || !isNonEmptyString(event.message_id)
      || !isNonEmptyString(event.assignment_id)
      || !isNonEmptyString(event.child_run_id)
      || typeof event.text !== 'string'
      || !isAgentMessageDirection(event.direction)
      || !isAgentMessageDeliveryState(event.delivery_state)
      || !isAgentMessageTimelineKind(event.message_kind)
      || typeof event.mailbox_seq !== 'number'
      || !Number.isSafeInteger(event.mailbox_seq)
      || event.mailbox_seq < 0
      || (event.dispatch_id !== undefined && typeof event.dispatch_id !== 'string')
      || (event.call_id !== undefined && typeof event.call_id !== 'string')
      || (event.orchestration_id !== undefined && typeof event.orchestration_id !== 'string')
      || (event.child_name !== undefined && typeof event.child_name !== 'string')
      || (event.reply_to !== undefined && typeof event.reply_to !== 'string')
      || (event.failure_reason !== undefined && typeof event.failure_reason !== 'string')
      || (
        event.failed_message_ids !== undefined
        && (
          !Array.isArray(event.failed_message_ids)
          || !event.failed_message_ids.every((id) => isNonEmptyString(id))
        )
      )
    ) {
      return { kind: 'noop' };
    }

    return {
      kind: 'agent_message',
      source: event.source,
      messageId: event.message_id,
      mailboxSeq: event.mailbox_seq,
      assignmentId: event.assignment_id,
      dispatchId: event.dispatch_id ?? '',
      callId: event.call_id ?? '',
      childRunId: event.child_run_id,
      childName: event.child_name ?? '',
      orchestrationId: event.orchestration_id ?? '',
      direction: event.direction,
      messageKind: event.message_kind,
      deliveryState: event.delivery_state,
      text: event.text,
      ...(isNonEmptyString(event.reply_to) ? { replyTo: event.reply_to } : {}),
      ...(event.failed_message_ids && event.failed_message_ids.length > 0
        ? { failedMessageIds: [...event.failed_message_ids] }
        : {}),
      ...(isNonEmptyString(event.failure_reason) ? { failureReason: event.failure_reason } : {}),
    };
  }

  if (event.kind === 'compact_started') {
    return {
      kind: 'compact_started',
      summaryMessageId: event.summary_message_id || '',
      trigger: event.trigger ?? 'manual',
      mode: event.mode ?? 'chat',
      originalTokens: event.original_tokens,
      threshold: event.threshold,
      strategy: event.strategy,
    };
  }

  if (event.kind === 'compact_delta') {
    return {
      kind: 'compact_delta',
      summaryMessageId: event.summary_message_id || '',
      text: event.text || '',
      partial: event.partial ?? true,
    };
  }

  if (event.kind === 'compact_completed') {
    return {
      kind: 'compact_completed',
      summaryMessageId: event.summary_message_id || '',
      text: event.text || '',
      metadata: event.metadata,
    };
  }

  if (event.kind === 'compact_failed') {
    const meta = (event.metadata as { reason?: string; error?: string } | undefined) || {};
    const reason = meta.reason || 'unknown';
    return {
      kind: 'compact_failed',
      summaryMessageId: event.summary_message_id || '',
      reason,
      error: meta.error,
    };
  }

  return { kind: 'noop' };
}

export function getOrdinaryOrchestrationStages(
  stages: OrchestrationStage[],
): OrchestrationStage[] {
  return stages
    .map((stage) => ({
      ...stage,
      tools: stage.tools.filter((tool) => tool.name !== 'dispatching_parallel_agent'),
    }))
    .filter((stage) => stage.tools.length > 0);
}
