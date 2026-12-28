'use client';

import React, { useEffect, useState } from 'react';
import AgentStepDisplay from '@/components/AgentStepDisplay';
import CollapsibleBubbleContent from '@/components/CollapsibleBubbleContent';
import MarkdownRenderer from '@/components/MarkdownRenderer';
import {
  ChildAgentStreamEvent,
  llmClient,
} from '@/lib/api';
import {
  applyChildTranscriptEvent,
  markChildTranscriptDisconnected,
  markChildTranscriptFailed,
  ChildTranscriptState,
} from '@/lib/child-agent-transcript';
import type { AgentMessageView } from '@/lib/message-types';
import {
  getWebUIBubbleCharacterLimit,
  type WebUIConfig,
} from '@/lib/web-ui-config';

const DELIVERY_STATE_LABELS: Record<AgentMessageView['deliveryState'], string> = {
  queued: '已发送',
  delivered: 'delivered',
  delivery_failed: 'delivery_failed',
};

const DELIVERY_STATE_STYLES: Record<AgentMessageView['deliveryState'], string> = {
  queued: 'bg-slate-800 text-slate-300',
  delivered: 'bg-emerald-950/80 text-emerald-200',
  delivery_failed: 'bg-red-950/80 text-red-200',
};

interface ChildAgentPageProps {
  params: {
    childRunId: string;
  };
}

function createInitialTranscriptState(): ChildTranscriptState {
  return {
    childName: 'Child agent',
    turns: [],
    truncationNotice: null,
    status: 'connecting',
    error: null,
  };
}

export default function ChildAgentTranscriptPage({ params }: ChildAgentPageProps) {
  const [transcript, setTranscript] = useState<ChildTranscriptState>(() => createInitialTranscriptState());
  const [streamEpoch, setStreamEpoch] = useState(0);
  const [isAborting, setIsAborting] = useState(false);
  const [abortError, setAbortError] = useState<string | null>(null);
  const [webUIConfig, setWebUIConfig] = useState<WebUIConfig | undefined>(undefined);
  const bubbleCharacterLimit = getWebUIBubbleCharacterLimit(webUIConfig);

  const reconnectStream = () => {
    setAbortError(null);
    setStreamEpoch((epoch) => epoch + 1);
  };

  const abortChild = async () => {
    const runningTurn = [...transcript.turns].reverse().find((turn) => turn.status === 'running');
    const abortOptions = runningTurn && (runningTurn.dispatchId || runningTurn.callId)
      ? {
          expectedDispatchId: runningTurn.dispatchId,
          expectedCallId: runningTurn.callId,
        }
      : undefined;
    if (!window.confirm('Abort this child agent run and discard its context?')) return;
    setIsAborting(true);
    setAbortError(null);
    try {
      await llmClient.abortChildAgentRun(params.childRunId, abortOptions);
    } catch (error) {
      setAbortError(error instanceof Error ? error.message : 'Failed to abort child agent.');
    } finally {
      setIsAborting(false);
    }
  };

  useEffect(() => {
    let cancelled = false;
    void llmClient.getConfig().then((config) => {
      if (!cancelled) setWebUIConfig(config.webUI);
    }).catch(() => {
      // The default display limit remains available when config cannot be fetched.
    });
    return () => { cancelled = true; };
  }, []);

  useEffect(() => {
    let cancelled = false;
    const controller = new AbortController();
    setTranscript(createInitialTranscriptState());

    const handleEvent = (event: ChildAgentStreamEvent) => {
      if (cancelled) return;
      setTranscript((prev) => applyChildTranscriptEvent(prev, event));
    };

    void llmClient.agentSessionEvents(
      params.childRunId,
      0,
      {
        onEvent: handleEvent,
        onError: (streamError) => {
          if (cancelled) return;
          setTranscript((prev) => markChildTranscriptFailed(prev, streamError.message));
        },
        onDetached: () => {
          if (cancelled) return;
          setTranscript((prev) => markChildTranscriptDisconnected(prev));
        },
        onComplete: () => {
          if (cancelled) return;
          setTranscript((prev) => ({
            ...prev,
            status: prev.status === 'connecting' || prev.status === 'running' ? 'completed' : prev.status,
          }));
        },
      },
      controller,
    );

    return () => {
      cancelled = true;
      controller.abort();
    };
  }, [params.childRunId, streamEpoch]);

  return (
    <main className="h-screen overflow-y-auto bg-slate-950 px-4 py-6 text-slate-100">
      <div className="mx-auto max-w-4xl space-y-5">
        <header className="rounded-2xl border border-slate-800 bg-slate-900/80 px-5 py-4 shadow-lg">
          <div className="text-xs uppercase tracking-[0.24em] text-slate-400">Replay/live child transcript</div>
          <h1 className="mt-2 text-2xl font-semibold">{transcript.childName}</h1>
          <div className="mt-2 flex flex-wrap items-center gap-2 text-xs text-slate-400">
            <span className="rounded-full bg-slate-800 px-2.5 py-1">{params.childRunId}</span>
            <span className="rounded-full bg-slate-800 px-2.5 py-1">{transcript.status}</span>
            {transcript.status === 'running' && (
              <button
                type="button"
                onClick={() => { void abortChild(); }}
                disabled={isAborting}
                className="rounded-full border border-red-700 px-3 py-1 font-medium text-red-200 disabled:cursor-not-allowed disabled:opacity-50"
              >
                {isAborting ? 'Aborting...' : 'Abort child'}
              </button>
            )}
            {(transcript.status === 'disconnected' || transcript.status === 'failed') && (
              <button
                type="button"
                onClick={reconnectStream}
                className="rounded-full border border-amber-700 px-3 py-1 font-medium text-amber-200 hover:bg-amber-950/50"
              >
                Reconnect
              </button>
            )}
            {(transcript.status === 'completed' || transcript.status === 'aborted' || transcript.status === 'timeout') && (
              <button
                type="button"
                onClick={reconnectStream}
                className="rounded-full border border-slate-700 px-3 py-1 font-medium text-slate-200 hover:bg-slate-800"
              >
                Refresh / Follow
              </button>
            )}
          </div>
        </header>

        {transcript.truncationNotice && (
          <section className="rounded-2xl border border-amber-800/60 bg-amber-950/30 px-5 py-4 text-sm text-amber-100">
            <CollapsibleBubbleContent content={transcript.truncationNotice} limit={bubbleCharacterLimit}>
              {(displayContent) => <>{displayContent}</>}
            </CollapsibleBubbleContent>
          </section>
        )}

        {transcript.turns.length === 0 ? (
          <section className="rounded-2xl border border-blue-900/60 bg-blue-950/30 px-5 py-4">
            <div className="text-sm font-semibold text-blue-200">Manager assigned task</div>
            <p className="mt-2 whitespace-pre-wrap text-sm leading-relaxed text-blue-50">
              Waiting for manager_assigned_task event...
            </p>
          </section>
        ) : transcript.turns.map((turn, index) => (
          <section key={turn.id} className="space-y-4 rounded-2xl border border-slate-800 bg-slate-900/70 px-5 py-4">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="text-sm font-semibold text-slate-200">Turn {index + 1}</div>
              <span className="rounded-full bg-slate-800 px-2.5 py-1 text-xs text-slate-400">{turn.status}</span>
            </div>

            <div className="rounded-xl border border-blue-900/60 bg-blue-950/30 px-4 py-3">
              <div className="text-sm font-semibold text-blue-200">Manager assigned task</div>
              <div className="mt-1 text-xs text-blue-300/80">
                {turn.reusedContext ? `Reused context (${turn.priorStepCount ?? 0} prior steps)` : 'Fresh context'}
              </div>
              <CollapsibleBubbleContent
                content={turn.assignedTask || 'No assigned task text was emitted.'}
                limit={bubbleCharacterLimit}
              >
                {(displayContent) => (
                  <p className="mt-2 whitespace-pre-wrap text-sm leading-relaxed text-blue-50">{displayContent}</p>
                )}
              </CollapsibleBubbleContent>
            </div>

            {turn.messages && turn.messages.length > 0 && (
              <details className="rounded-xl border border-slate-800 bg-slate-950/60 px-4 py-3">
                <summary className="cursor-pointer select-none text-sm font-semibold text-slate-200">
                  Messages ({turn.messages.length})
                </summary>
                <div className="mt-3 space-y-2">
                  {turn.messages.map((msg) => (
                    <div
                      key={msg.messageId}
                      className="rounded-lg border border-slate-800 bg-slate-900/80 px-3 py-2 text-xs"
                    >
                      <div className="flex flex-wrap items-center gap-1.5">
                        <span className="font-medium text-slate-200">
                          {msg.direction === 'manager_to_child'
                            ? `Manager → ${msg.childName || turn.childName}`
                            : `${msg.childName || turn.childName} → Manager`}
                        </span>
                        <span className="rounded-full bg-indigo-950/80 px-2 py-0.5 text-[11px] font-medium text-indigo-200">
                          {msg.messageKind}
                        </span>
                        <span
                          data-delivery-state={msg.deliveryState}
                          title={msg.deliveryState}
                          className={`rounded-full px-2 py-0.5 text-[11px] font-medium ${DELIVERY_STATE_STYLES[msg.deliveryState]}`}
                        >
                          {DELIVERY_STATE_LABELS[msg.deliveryState]}
                        </span>
                        {msg.replyTo && (
                          <span className="text-[11px] text-slate-400">
                            reply to {msg.replyTo}
                          </span>
                        )}
                      </div>
                      {msg.text && (
                        <p className="mt-1.5 whitespace-pre-wrap break-words text-xs leading-relaxed text-slate-100">
                          {msg.text}
                        </p>
                      )}
                      {msg.failureReason && (
                        <p className="mt-1 text-[11px] text-red-300">
                          {msg.failureReason}
                        </p>
                      )}
                    </div>
                  ))}
                </div>
              </details>
            )}

            {turn.steps.length > 0 && (
              <div>
                <div className="mb-3 text-sm font-semibold text-slate-200">Agent activity</div>
                <AgentStepDisplay
                  steps={turn.steps}
                  bubbleCharacterLimit={bubbleCharacterLimit}
                  webUIConfig={webUIConfig}
                  turnComplete={turn.status !== 'running'}
                />
              </div>
            )}

            <div>
              <div className="text-sm font-semibold text-slate-200">Final answer stream</div>
              <MarkdownRenderer className="markdown-content mt-3 text-sm leading-relaxed text-slate-100">
                {turn.content || (turn.status === 'running' ? 'Waiting for content...' : 'No final report was received.')}
              </MarkdownRenderer>
            </div>

            {turn.error && (
              <div className="rounded-xl border border-red-900/60 bg-red-950/30 px-4 py-3 text-sm text-red-100">
                <CollapsibleBubbleContent content={turn.error} limit={bubbleCharacterLimit}>
                  {(displayContent) => <>{displayContent}</>}
                </CollapsibleBubbleContent>
              </div>
            )}
          </section>
        ))}

        {transcript.error && (
          <section className="rounded-2xl border border-red-900/60 bg-red-950/30 px-5 py-4 text-sm text-red-100">
            <CollapsibleBubbleContent content={transcript.error} limit={bubbleCharacterLimit}>
              {(displayContent) => <>{displayContent}</>}
            </CollapsibleBubbleContent>
          </section>
        )}
        {abortError && (
          <section className="rounded-2xl border border-red-900/60 bg-red-950/30 px-5 py-4 text-sm text-red-100">
            <CollapsibleBubbleContent content={abortError} limit={bubbleCharacterLimit}>
              {(displayContent) => <>{displayContent}</>}
            </CollapsibleBubbleContent>
          </section>
        )}
      </div>
    </main>
  );
}
