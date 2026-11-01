import assert from "node:assert/strict";
import test from "node:test";
import { readFileSync } from "node:fs";

import {
  BackendProxyInvalidPathError,
  BackendProxyBodyTooLargeError,
  MAX_VISION_JSON_REQUEST_BODY_BYTES,
  canonicalizeBackendProxyPath,
  getBackendProxyBodyLimit,
  readRequestBodyWithLimit,
} from "./backend-proxy-policy.ts";

test("proxy body policy assigns bounded budgets to exactly six large business endpoints", () => {
  assert.equal(MAX_VISION_JSON_REQUEST_BODY_BYTES, 142_606_336);
  for (const path of [
    ["v1", "chat", "completions"],
    ["v1", "agent", "chat"],
    ["v1", "responses"],
    ["v1", "process-image"],
    ["v1", "process-image-binary"],
    ["v1", "compact", "run"],
  ]) {
    assert.equal(getBackendProxyBodyLimit({
      method: "POST",
      path,
      contentType: "application/json; charset=utf-8",
    }), MAX_VISION_JSON_REQUEST_BODY_BYTES);
  }
  assert.equal(getBackendProxyBodyLimit({
    method: "POST",
    path: ["v1", "agent", "stop"],
    contentType: "application/json",
  }), 1_048_576);
  for (const path of [["process-image"], ["process-image-binary"], ["unknown"], ["v1", "process-image", "extra"]]) {
    assert.equal(getBackendProxyBodyLimit({method:"POST",path,contentType:"application/json"}),1_048_576);
  }
  assert.equal(getBackendProxyBodyLimit({method:"POST",path:["auth","login"],contentType:"application/json"}),65_536);
  assert.equal(getBackendProxyBodyLimit({method:"POST",path:["auth","logout"],contentType:"application/json"}),4_096);
  for (const contentType of [null, "multipart/form-data", "text/plain"]) {
    assert.equal(getBackendProxyBodyLimit({
      method: "POST",
      path: ["v1", "agent", "chat"],
      contentType,
    }), MAX_VISION_JSON_REQUEST_BODY_BYTES, "headers cannot bypass an endpoint limit");
  }
  assert.equal(getBackendProxyBodyLimit({
    method: "GET",
    path: ["v1", "agent", "chat"],
    contentType: "application/json",
  }), null);
});

test("Next body policy and Nginx finite special endpoint policy remain consistent", () => {
  const template = readFileSync(new URL("../../../deploy/nginx/llm-access.conf.template", import.meta.url), "utf8");
  const match = template.match(/location ~ (\S+) \{\s+client_max_body_size @@BODY_MAX@@;/);
  assert.ok(match);
  const pattern = match[1];
  assert.ok(pattern.startsWith("^/api/backend/v1/("));
  assert.ok(pattern.endsWith(")$"));
  const specialPaths = pattern.slice("^/api/backend/v1/(".length, -2).split("|").map(leaf => `v1/${leaf}`);
  assert.deepEqual(specialPaths.toSorted(), ["v1/agent/chat", "v1/chat/completions", "v1/compact/run", "v1/process-image", "v1/process-image-binary", "v1/responses"]);
  const nginxPolicy = new RegExp(pattern);
  const candidates = new Set([...specialPaths, ...specialPaths.flatMap(path => [path + "/extra", path + "x", path.replace("v1/", "")]), "unknown", "v1/agent/stop"]);
  for (const path of candidates) {
    const expected = nginxPolicy.test(`/api/backend/${path}`) ? 142_606_336 : 1_048_576;
    assert.equal(getBackendProxyBodyLimit({method:"POST", path:path.split("/"), contentType:"application/json"}), expected, path);
  }
});

test("login budget accepts maximum length secrets in UTF-8 and escaped JSON and rejects overcap", async () => {
  const limit = getBackendProxyBodyLimit({method:"POST",path:["auth","login"],contentType:"application/json"})!;
  for (const secret of ["x".repeat(4096), "密".repeat(4096), "😀".repeat(4096)]) {
    const json = JSON.stringify({id:"😀".repeat(128),password:secret});
    for (const body of [json, json.replace(/[\u007f-\uffff]/g, char => `\\u${char.charCodeAt(0).toString(16).padStart(4,"0")}`)]) {
      const request = new Request("http://localhost/auth/login", {method:"POST",body});
      const chunks = await readRequestBodyWithLimit(request, limit);
      assert.equal(Buffer.concat(chunks).toString("utf8"), body);
    }
  }
  await assert.rejects(readRequestBodyWithLimit(new Request("http://localhost/auth/login", {method:"POST",body:new Uint8Array(65_537)}),limit), BackendProxyBodyTooLargeError);
});

test("limited body reader rejects oversized Content-Length before reading", async () => {
  const body = new ReadableStream<Uint8Array>({
    pull(controller) {
      controller.enqueue(new Uint8Array([1]));
      controller.close();
    },
  });
  const request = new Request("http://localhost/v1/agent/chat", {
    method: "POST",
    headers: { "content-length": "5" },
    body,
    duplex: "half",
  } as RequestInit & { duplex: "half" });
  let readerRequested = false;
  const getReader = request.body!.getReader.bind(request.body);
  request.body!.getReader = (...args) => {
    readerRequested = true;
    return getReader(...args);
  };

  await assert.rejects(
    readRequestBodyWithLimit(request, 4),
    BackendProxyBodyTooLargeError,
  );
  assert.equal(readerRequested, false);
});

test("limited body reader counts actual chunks when Content-Length is absent or forged", async () => {
  const request = new Request("http://localhost/v1/chat/completions", {
    method: "POST",
    headers: { "content-length": "1" },
    body: new ReadableStream<Uint8Array>({
      start(controller) {
        controller.enqueue(new Uint8Array([1, 2, 3]));
        controller.enqueue(new Uint8Array([4, 5]));
        controller.close();
      },
    }),
    duplex: "half",
  } as RequestInit & { duplex: "half" });

  await assert.rejects(
    readRequestBodyWithLimit(request, 4),
    BackendProxyBodyTooLargeError,
  );
});

test("limited body reader accepts an exact declared and observed byte boundary", async () => {
  const request = new Request("http://localhost/v1/responses", {
    method: "POST",
    headers: { "content-length": "4" },
    body: new Uint8Array([1, 2, 3, 4]),
  });

  assert.deepEqual(
    new Uint8Array((await readRequestBodyWithLimit(request, 4)).flatMap((chunk) => Array.from(chunk))),
    new Uint8Array([1, 2, 3, 4]),
  );
});

test("proxy path canonicalization rejects literal and encoded dot segments", () => {
  assert.deepEqual(canonicalizeBackendProxyPath(["v1", "agent", "chat"]), ["v1", "agent", "chat"]);
  for (const path of [
    ["v1", "..", "health"],
    ["v1", "%2e%2e", "health"],
    ["v1", "%252e%252e", "health"],
    ["v1", "%252525252e%252525252e", "health"],
    ["v1", "%2fhealth"],
  ]) {
    assert.throws(() => canonicalizeBackendProxyPath(path), BackendProxyInvalidPathError);
  }
});

test("limited body reader cancels and releases its reader after a read error", async () => {
  let cancelled = false;
  let released = false;
  const request = {
    headers: new Headers(),
    body: {
      getReader() {
        return {
          read: async () => { throw new Error("read failed"); },
          cancel: async () => {
            cancelled = true;
          },
          releaseLock() {
            released = true;
          },
        };
      },
    },
  } as unknown as Request;

  await assert.rejects(readRequestBodyWithLimit(request, 4), /read failed/);
  assert.equal(cancelled, true);
  assert.equal(released, true);
});

test("limited body reader releases a native stream lock after success", async () => {
  const body = new ReadableStream<Uint8Array>({
    start(controller) {
      controller.enqueue(new Uint8Array([1]));
      controller.close();
    },
  });
  const request = new Request("http://localhost/v1/chat/completions", {
    method: "POST",
    body,
    duplex: "half",
  } as RequestInit & { duplex: "half" });

  await readRequestBodyWithLimit(request, 4);
  assert.equal(request.body!.locked, false);
});
