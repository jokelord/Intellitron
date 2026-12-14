import {authenticatedFetch} from './access-security.ts';
/**
 * SSE event parser for /v1/compact/run.
 *
 * Used by both pages' timeline event handlers to interpret compact_* events
 * arriving on the manual /compact endpoint or auto-compact streams.
 */

import { getChatRequestHistoryStartRef } from './local-memory.ts';
import { buildCompactMetadata, configuredSystemPrompt, projectChatMessagesWithTransportRefs, type Message } from "./message-types.ts";

export type CompactClientEvent =
  | {
      kind: "compact_started";
      summary_message_id: string;
      text?: string;
      partial?: boolean;
      metadata?: Record<string, unknown>;
    }
  | {
      kind: "compact_delta";
      summary_message_id: string;
      text: string;
      partial: boolean;
      metadata?: Record<string, unknown>;
    }
  | {
      kind: "compact_completed";
      summary_message_id: string;
      text: string;
      partial: false;
      metadata?: Record<string, unknown>;
    }
  | {
      kind: "compact_failed";
      summary_message_id: string;
      text?: string;
      partial?: boolean;
      metadata?: Record<string, unknown>;
    };

function parseCompactSseFrame(frame: string): unknown | null {
  const dataLines: string[] = [];
  for (const rawLine of frame.split(/\r?\n/)) {
    if (rawLine.startsWith(":")) continue;
    if (rawLine === "data") dataLines.push("");
    else if (rawLine.startsWith("data:")) dataLines.push(rawLine.slice(5).replace(/^ /, ""));
  }
  if (dataLines.length === 0) return null;
  const payload = dataLines.join("\n").trim();
  if (payload === "" || payload === "[DONE]") return null;
  try {
    return JSON.parse(payload);
  } catch {
    return null;
  }
}

export function parseCompactSSEEvents(raw: string): CompactClientEvent[] {
  const events: CompactClientEvent[] = [];
  for (const frame of raw.split(/\r?\n\r?\n/)) {
    const parsed = parseCompactSseFrame(frame);
    if (parsed !== null) events.push(parsed as CompactClientEvent);
  }
  return events;
}

export type RunCompactSSEOptions = {
  url: string;
  body: unknown;
  signal?: AbortSignal;
  onEvent: (ev: unknown) => void;
};

/**
 * Build the wire request body for POST /v1/compact/run.
 *
 * CRITICAL: the `mode` field must reflect the runtime context that
 * actually drives the next LLM call.
 *
 *   - `mode='chat'`  → the request lands on the CHAT compact orchestrator,
 *     which resolves accepted user tails through the Chat session and
 *     opaque metadata.chat_turn_ref references. UI memory showcases are
 *     excluded from the request; the server owns canonical model text.
 *
 *   - `mode='agent'` → the request lands on
 *     AgentRunner.run_compact_for_session, which REPLACES
 *     `session.agent.memory.steps` with the envelope step. This is
 *     the source of truth for the next /v1/agent/chat request, NOT
 *     the React `messages` state.
 *
 * Hard-coding mode='chat' in agent mode was the bug that produced
 * SGLang's "compact 3k → next chat 40k" pattern (the React state
 * showed a compact_summary bubble, the user thought it worked, but
 * the next /v1/agent/chat still saw the uncompacted memory.steps).
 *
 * The session_id is forwarded in BOTH modes so the backend can route
 * / correlate correctly. Chat resolves frozen canonical user tails;
 * Agent looks up its memory session.
 */
export interface BuildCompactRequestBodyArgs {
  agentMode: boolean;
  sessionId?: string | null;
  chatHistoryStartRef?: string;
  messages: Message[];
  customInstructions?: string | null;
  /** Same optional prefix as an ordinary Chat send. */
  systemPrompt?: string | null;
}

export interface CompactRequestBody {
  mode: "chat" | "agent";
  session_id: string | null;
  chat_history_start_ref?: string;
  messages: Array<{
    role: "system" | "user" | "assistant";
    content: unknown;
    metadata?: Record<string, unknown>;
  }>;
  custom_instructions: string | null;
}

export function buildCompactRequestBody(
  args: BuildCompactRequestBodyArgs
): CompactRequestBody {
  const sourceMessages = !args.agentMode && args.sessionId
    ? projectChatMessagesWithTransportRefs(args.messages, args.sessionId) : args.messages;
  const userMessages = sourceMessages.map((m) => {
    const metadata = buildCompactMetadata(m);
    return {
      role: m.role,
      content: m.content,
      ...(metadata ? { metadata } : {}),
    };
  }) as CompactRequestBody["messages"];

  const systemContent = configuredSystemPrompt(args.systemPrompt);
  const prependedSystem: CompactRequestBody["messages"] = systemContent
    ? [{ role: "system", content: systemContent }]
    : [];

  return {
    mode: args.agentMode ? "agent" : "chat",
    session_id: args.sessionId ?? null,
    ...(!args.agentMode && args.sessionId ? {
      chat_history_start_ref: args.chatHistoryStartRef ?? getChatRequestHistoryStartRef(userMessages as import('./api.ts').ChatMessage[], args.sessionId, false),
    } : {}),
    messages: [...prependedSystem, ...userMessages],
    custom_instructions: args.customInstructions ?? null,
  };
}

/**
 * POSTs to the manual /v1/compact/run endpoint and streams compact_* SSE
 * events back. Each parsed JSON event (one per `data: ` line) is delivered
 * to `onEvent`. The promise resolves when the server emits `data: [DONE]`
 * (or the stream ends).
 *
 * IMPORTANT: `url` must be an ABSOLUTE URL. The frontend dev server runs
 * on a different origin (port 3000) from the backend (port 8090), so a
 * relative URL like '/v1/compact/run' would hit the dev server and 404.
 * Use `${llmClient.baseUrl}/v1/compact/run`.
 *
 * Critically, this actually reads `response.body` — the previous
 * `fetch(...).catch(() => {})` swallowed the response and the projection
 * never ran, which is why clicking /compact or pressing Enter on a fully
 * typed `/compact` looked like a no-op.
 */
export async function runCompactSSE(
  opts: RunCompactSSEOptions
): Promise<void> {
  const res = await authenticatedFetch(opts.url, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(opts.body),
    signal: opts.signal,
  });
  if (!res.ok) {
    throw new Error(`compact SSE failed: status=${res.status}`);
  }
  if (!res.body) {
    throw new Error("compact SSE: empty response body");
  }
  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  const emitFrame = (frame: string) => {
    const parsed = parseCompactSseFrame(frame);
    if (parsed !== null) opts.onEvent(parsed);
  };
  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      while (true) {
        const boundary = buffer.search(/\r?\n\r?\n/);
        if (boundary < 0) break;
        const match = buffer.slice(boundary).match(/^(?:\r?\n){2}/)?.[0] ?? "\n\n";
        const frame = buffer.slice(0, boundary);
        buffer = buffer.slice(boundary + match.length);
        emitFrame(frame);
      }
    }
    buffer += decoder.decode();
    if (buffer.trim()) emitFrame(buffer);
  } finally {
    try {
      reader.releaseLock();
    } catch {
      // already released
    }
  }
}
