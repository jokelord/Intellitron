import {withAuthenticatedAccess} from "./access-security-test-helpers.mts";
withAuthenticatedAccess();
/** Regression: compact requests use the shared gateway, preserving SSE events. */
import { test } from "node:test";
import assert from "node:assert/strict";

test("regression: LLMClient.runCompact posts to the same-origin gateway", async () => {
  const orig = globalThis.fetch;
  let observedUrl: string | undefined;
  let observedMethod: string | undefined;
  (globalThis as { fetch: typeof fetch }).fetch = (async (
    input: RequestInfo | URL,
    init?: RequestInit,
  ) => {
    observedUrl = typeof input === "string" ? input : input.toString();
    observedMethod = init?.method;
    return new Response("data: [DONE]\n\n", {
      status: 200,
      headers: { "content-type": "text/event-stream" },
    });
  }) as typeof fetch;
  try {
    const { LLMClient } = await import("./api.ts");
    const client = new LLMClient("/api/backend");
    await client.runCompact(
      {
        mode: "chat",
        session_id: null,
        messages: [{ role: "user", content: "hi" }],
        custom_instructions: null,
      },
      () => {}
    );
    assert.equal(observedMethod, "POST");
    assert.equal(
      observedUrl,
      "/api/backend/v1/compact/run",
      "runCompact must use the gateway prefix"
    );
  } finally {
    (globalThis as { fetch: typeof fetch }).fetch = orig;
  }
});
