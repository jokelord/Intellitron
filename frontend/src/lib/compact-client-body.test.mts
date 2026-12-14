import { test } from "node:test";
import assert from "node:assert/strict";
import { buildChatWireMessages } from "./message-types.ts";
import { buildCompactRequestBody } from "./compact-client.ts";

function msg(role, content, extras = {}) {
  return {
    id: `m-${role}-${Math.random()}`,
    timestamp: new Date(),
    role,
    content,
    ...extras,
  };
}

test("systemPrompt is prepended as the first message in the wire body", () => {
  const body = buildCompactRequestBody({
    agentMode: false,
    systemPrompt: "You are X",
    messages: [msg("user", "Q1")],
  });
  assert.equal(body.messages.length, 2, "system + 1 user message");
  assert.equal(body.messages[0].role, "system");
  assert.equal(body.messages[0].content, "You are X");
  assert.equal(body.messages[1].role, "user");
  assert.equal(body.messages[1].content, "Q1");
});

test("empty/null systemPrompt is treated as absent — no prepending", () => {
  for (const empty of [null, undefined, "", "  "]) {
    const body = buildCompactRequestBody({
      agentMode: false,
      systemPrompt: empty,
      messages: [msg("user", "Q1")],
    });
    assert.equal(
      body.messages.length,
      1,
      `systemPrompt=${JSON.stringify(empty)} should not prepend`
    );
    assert.equal(body.messages[0].role, "user");
    assert.equal(body.messages[0].content, "Q1");
  }
});

test("custom_instructions stays out of messages", () => {
  const body = buildCompactRequestBody({
    agentMode: true,
    systemPrompt: "You are X",
    messages: [msg("user", "Q1")],
    customInstructions: "focus on code",
  });
  assert.deepEqual(body.messages, [
    { role: "system", content: "You are X" },
    { role: "user", content: "Q1" },
  ]);
  assert.equal(body.custom_instructions, "focus on code");
});

test("agent mode: mode='agent' + session_id + systemPrompt all flow through", () => {
  const body = buildCompactRequestBody({
    agentMode: true,
    sessionId: "agent-xyz",
    systemPrompt: "You are X",
    messages: [msg("user", "Q1")],
  });
  assert.equal(body.mode, "agent");
  assert.equal(body.session_id, "agent-xyz");
  assert.equal(body.messages.length, 2);
  assert.equal(body.messages[0].role, "system");
  assert.equal(body.messages[0].content, "You are X");
  assert.equal(body.messages[1].role, "user");
  assert.equal(body.messages[1].content, "Q1");
});

test("metadata on input messages is preserved in the wire body", () => {
  const body = buildCompactRequestBody({
    agentMode: false,
    systemPrompt: "You are X",
    messages: [
      msg("user", "Q1", { metadata: { pre_compact: true } }),
      msg("assistant", "A1", { metadata: { trace_id: "t-1" } }),
    ],
  });
  // 1 system + 2 user/assistant
  assert.equal(body.messages.length, 3);
  // System message has no metadata.
  assert.equal(body.messages[0].metadata, undefined);
  // User/assistant metadata is forwarded unchanged.
  assert.deepEqual(body.messages[1].metadata, { pre_compact: true });
  assert.deepEqual(body.messages[2].metadata, { trace_id: "t-1" });
});

test("Chat and manual Compact keep the same raw history and references with local memory off", () => {
  const sessionId = "chat-1";
  const chatTurnRef = "chat:chat-1:1:user";
  const raw = "Current local time: user-authored\n\n[Turn context]\nkeep this\n[/Turn context]";
  const messages = [msg("user", raw, { chatTurnRef }), msg("assistant", "A1", { id: "chat:chat-1:1:assistant" })];
  for (const systemPrompt of ["  User date 2026-06-11\n  with tabs\t ", "   ", ""]) {
    const chat = buildChatWireMessages({
      messages, chatSessionId: sessionId, systemPrompt, maxContextLength: 32768, currentUserContent: raw,
    });
    const compact = buildCompactRequestBody({ agentMode: false, sessionId, messages, systemPrompt });
    const expected = [
      ...(systemPrompt.trim() ? [{ role: "system", content: systemPrompt }] : []),
      { role: "user", content: raw, metadata: { chat_turn_ref: chatTurnRef, chat_message_ref: chatTurnRef } },
      { role: "assistant", content: "A1", metadata: { chat_message_ref: "chat:chat-1:1:assistant" } },
    ];
    assert.deepEqual(compact.messages, expected);
    assert.deepEqual(chat, [...expected, { role: "user", content: raw }]);
    assert.equal(compact.chat_history_start_ref, chatTurnRef);
  }
});
