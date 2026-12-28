import assert from 'node:assert/strict';
import test from 'node:test';

import {
  applyChildTranscriptEvent,
  type ChildTranscriptState,
} from './child-agent-transcript.ts';

function initialState(): ChildTranscriptState {
  return {
    childName: 'Child agent',
    turns: [],
    truncationNotice: null,
    status: 'connecting',
    error: null,
  };
}

test('child replay keeps turns isolated', () => {
  let state = initialState();

  state = applyChildTranscriptEvent(state, {
    type: 'manager_assigned_task',
    dispatch_id: 'd1',
    call_id: 'c1',
    assignment_id: 'job-1',
    orchestration_id: 'o1',
    child_run_id: 'child-session-id',
    child_name: 'reader-b',
    task: 'First assignment task',
    seq: 1,
  });

  state = applyChildTranscriptEvent(state, {
    type: 'timeline_event',
    event: {
      kind: 'agent_message',
      source: 'basic_agent',
      message_id: 'm8',
      mailbox_seq: 8,
      assignment_id: 'job-1',
      dispatch_id: 'd1',
      call_id: 'c1',
      orchestration_id: 'o1',
      child_run_id: 'child-session-id',
      child_name: 'reader-b',
      direction: 'child_to_manager',
      message_kind: 'question',
      delivery_state: 'queued',
      text: 'Should I verify the legacy protocol too?',
    },
  });

  // Duplicate event with same message_id must deduplicate and advance state without duplicating.
  state = applyChildTranscriptEvent(state, {
    type: 'timeline_event',
    event: {
      kind: 'agent_message',
      source: 'basic_agent',
      message_id: 'm8',
      mailbox_seq: 8,
      assignment_id: 'job-1',
      dispatch_id: 'd1',
      call_id: 'c1',
      orchestration_id: 'o1',
      child_run_id: 'child-session-id',
      child_name: 'reader-b',
      direction: 'child_to_manager',
      message_kind: 'question',
      delivery_state: 'delivered',
      text: 'Should I verify the legacy protocol too?',
    },
  });

  // Stale lower-state update cannot regress deliveryState back to queued.
  state = applyChildTranscriptEvent(state, {
    type: 'timeline_event',
    event: {
      kind: 'agent_message',
      source: 'basic_agent',
      message_id: 'm8',
      mailbox_seq: 8,
      assignment_id: 'job-1',
      dispatch_id: 'd1',
      call_id: 'c1',
      orchestration_id: 'o1',
      child_run_id: 'child-session-id',
      child_name: 'reader-b',
      direction: 'child_to_manager',
      message_kind: 'question',
      delivery_state: 'queued',
      text: 'Should I verify the legacy protocol too?',
    },
  });

  state = applyChildTranscriptEvent(state, {
    type: 'done',
    assignment_id: 'job-1',
    dispatch_id: 'd1',
    call_id: 'c1',
    final_report: 'First report complete',
  });

  // Second assignment reuses same child session and same call_id "c1".
  state = applyChildTranscriptEvent(state, {
    type: 'manager_assigned_task',
    dispatch_id: 'd2',
    call_id: 'c1',
    assignment_id: 'job-2',
    orchestration_id: 'o2',
    child_run_id: 'child-session-id',
    child_name: 'reader-b',
    task: 'Second assignment task',
    reused_context: true,
    prior_step_count: 3,
    seq: 2,
  });

  // Late or stale event targeting job-1 must NOT hijack job-2, nor regress job-1's completed status.
  state = applyChildTranscriptEvent(state, {
    type: 'timeline_event',
    event: {
      kind: 'agent_message',
      source: 'manager_agent',
      message_id: 'm9',
      mailbox_seq: 9,
      assignment_id: 'job-1',
      dispatch_id: 'd1',
      call_id: 'c1',
      orchestration_id: 'o1',
      child_run_id: 'child-session-id',
      child_name: 'reader-b',
      direction: 'manager_to_child',
      message_kind: 'reply',
      delivery_state: 'delivered',
      reply_to: 'm8',
      text: 'Yes verify legacy too.',
    },
  });

  // Foreign unknown assignment_id event must be ignored rather than corrupting latest turn.
  state = applyChildTranscriptEvent(state, {
    type: 'timeline_event',
    event: {
      kind: 'agent_message',
      source: 'manager_agent',
      message_id: 'm-foreign',
      mailbox_seq: 99,
      assignment_id: 'job-unknown',
      dispatch_id: 'd-other',
      call_id: 'c-other',
      orchestration_id: 'o-other',
      child_run_id: 'child-session-id',
      child_name: 'reader-b',
      direction: 'manager_to_child',
      message_kind: 'instruction',
      delivery_state: 'delivered',
      text: 'Foreign message',
    },
  });

  assert.equal(state.turns.length, 2);
  const [first, second] = state.turns;
  assert.equal(first.assignmentId, 'job-1');
  assert.equal(first.status, 'completed');
  assert.deepEqual(first.messages?.map((m) => m.messageId), ['m8', 'm9']);
  assert.equal(first.messages?.[0].deliveryState, 'delivered');
  assert.equal(second.assignmentId, 'job-2');
  assert.equal(second.messages?.length ?? 0, 0);
});
