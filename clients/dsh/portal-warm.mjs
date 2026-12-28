import { setTimeout as sleep } from "node:timers/promises";

export const name = "portal-warm";
export const inject = ["agents", "credentials"];

// Never take the destination or credential reference from the error body.
const routes = new Map([
  ["ds-fulander", ["https://private-llm.forlander.ai:53299/v1/chat/completions", "DS_FULANDER_API_KEY"]],
  ["ds-haitian", ["https://private-haitian.forlander.ai:53288/v1/chat/completions", "DS_HAITIAN_API_KEY"]],
]);

function warmJob(failure) {
  if (!failure || typeof failure.message !== "string" || failure.message.length > 2048) return;
  try {
    const error = JSON.parse(failure.message.replace(/^503:\s*/, ""));
    if (error.code === "prefix_warming" && typeof error.job_id === "string" &&
        /^[a-zA-Z0-9_-]{32}$/.test(error.job_id)) return error.job_id;
  } catch { /* Ordinary provider error, handled by the next listener. */ }
}

export function apply(ctx, _config, { request = fetch, delay = sleep } = {}) {
  const lifetime = new AbortController();
  const steps = new WeakMap();
  async function recover(payload, next) {
    const { agent, turn, step, reason } = payload;
    const provider = payload.provider ?? payload.config?.provider;
    const id = warmJob(payload.failure ?? reason?.failure);
    if (!routes.has(provider) || !id || (reason && reason.kind !== "error")) return next();
    const [endpoint, credential] = routes.get(provider);

    const signal = AbortSignal.any([payload.signal, lifetime.signal]);
    let state = steps.get(agent);
    if (!state || state.turn !== turn || state.step !== step) {
      state = { turn, step, jobs: new Set(), deadline: performance.now() + 2150000 };
      steps.set(agent, state);
    }
    // A changed history may need another job. Never loop on a stale success.
    if (state.jobs.has(id) || state.jobs.size >= 3) return;
    state.jobs.add(id);
    let failures = 0;
    while (!signal.aborted && performance.now() < state.deadline) {
      try {
        const key = (await ctx.get("credentials").resolve(credential))?.value;
        if (!key || signal.aborted) return;
        const response = await request(endpoint, {
          method: "POST", redirect: "error",
          signal: AbortSignal.any([signal, AbortSignal.timeout(10000)]),
          headers: { Authorization: "Bearer " + key, "X-Portal-Job-Action": "status", "X-Portal-Job-Id": id },
        });
        if (!response.ok) {
          await response.body?.cancel();
          if (response.status < 500 && response.status !== 429) return;
          throw new Error("status unavailable");
        }
        const job = await response.json();
        if (signal.aborted || job.job_id !== id) return;
        if (job.status === "succeeded") return { kind: "retry" };
        if (!["queued", "running"].includes(job.status)) return;
        failures = 0;
      } catch {
        if (signal.aborted || ++failures >= 4) return;
      }
      try { await delay(5000, undefined, { signal }); } catch { return; }
    }
  }
  // Harness renamed the recovery hook in 0.4.
  const off = ["agent/request-error", "agent/request-finish"].map(event =>
    ctx.on(event, recover, { prepend: true }));
  ctx.effect(() => () => {
    lifetime.abort();
    for (const dispose of off) dispose();
  }, "portal-warm: detach status polling");
}
