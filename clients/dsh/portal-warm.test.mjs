import test from "node:test";
import assert from "node:assert/strict";
import { apply } from "./portal-warm.mjs";

const id = "a".repeat(32);
const failure = { code: "SERVER", message: "503: " + JSON.stringify({ code: "prefix_warming", job_id: id }) };
const provider = "ds-fulander";

function harness(statuses) {
  const hooks = {}, calls = [];
  const controller = new AbortController();
  const ctx = {
    on(event, handler, options) { assert.ok(options.prepend); hooks[event] = handler; return () => {}; },
    effect() {},
    get() { return { resolve: async ref => ({ value: ref }) }; },
  };
  apply(ctx, {}, {
    request: async (url, options) => {
      calls.push({ url, options });
      const status = statuses.shift();
      if (status === "cancel") controller.abort();
      return Response.json({ job_id: id, status });
    },
    delay: async () => {},
  });
  return { hooks, calls, payload: { provider, failure, turn: 1, step: 1, agent: {}, signal: controller.signal } };
}

for (const event of ["agent/request-error", "agent/request-finish"]) {
  test(event + " waits through a 494 second prefill without replaying messages", async () => {
    const { hooks, calls, payload } = harness(["queued", ...Array(98).fill("running"), "succeeded"]);
    if (event.endsWith("finish")) {
      delete payload.provider;
      delete payload.failure;
      Object.assign(payload, { config: { provider }, reason: { kind: "error", failure } });
    }
    assert.deepEqual(await hooks[event](payload, assert.fail), { kind: "retry" });
    assert.equal(calls.length, 100);
    for (const { url, options } of calls) {
      assert.equal(url, "https://private-llm.forlander.ai:53299/v1/chat/completions");
      assert.equal(options.redirect, "error");
      assert.equal(options.headers["X-Portal-Job-Action"], "status");
      assert.equal(options.headers["X-Portal-Job-Id"], id);
      assert.equal(options.body, undefined);
    }
    assert.equal(await hooks[event](payload, assert.fail), undefined);
  });
}

test("Haitian polls only its own endpoint with its own key", async () => {
  const { hooks, calls, payload } = harness(["succeeded"]);
  await hooks["agent/request-error"]({ ...payload, provider: "ds-haitian" }, assert.fail);
  assert.equal(calls[0].url, "https://private-haitian.forlander.ai:53288/v1/chat/completions");
  assert.equal(calls[0].options.headers.Authorization, "Bearer DS_HAITIAN_API_KEY");
});

test("does not intercept other providers or failures", async () => {
  const { hooks, calls, payload } = harness([]);
  for (const change of [{ provider: "other" }, { failure: { message: "503: unavailable" } }]) {
    assert.equal(await hooks["agent/request-error"]({ ...payload, ...change }, () => "next"), "next");
  }
  assert.equal(calls.length, 0);
});

test("terminal and cancelled jobs do not resubmit", async () => {
  for (const status of ["cancel", "cancelled", "failed"]) {
    const { hooks, payload } = harness([status]);
    assert.equal(await hooks["agent/request-error"](payload, assert.fail), undefined);
  }
});
