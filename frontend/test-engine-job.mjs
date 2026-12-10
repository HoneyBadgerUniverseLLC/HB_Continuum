import assert from "node:assert/strict";
import fs from "node:fs";
import vm from "node:vm";
import test from "node:test";
import ts from "typescript";

const source = fs.readFileSync(new URL("./src/composables/useEngineJob.ts", import.meta.url), "utf8");
const compiled = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
}).outputText;
function harness({ failFirstListen = false } = {}) {
  const exports = {};
  let listener;
  let attempt = 0;
  let onInvoke = async () => ({ job_id: "job", engine_generation: "engine" });
  vm.runInNewContext(compiled, {
    exports,
    require(name) {
      if (name === "vue") return { ref: value => ({ value }) };
      if (name === "@tauri-apps/api/core") return { invoke: (...args) => onInvoke(...args) };
      if (name === "@tauri-apps/api/event") return {
        listen: async (_event, callback) => {
          if (++attempt === 1 && failFirstListen) throw new Error("listener unavailable");
          listener = callback;
          return () => {};
        },
      };
      throw new Error("Unexpected import: " + name);
    },
  });
  return {
    job: exports.useEngineJob(),
    emit: payload => listener({ payload }),
    setInvoke: fn => { onInvoke = fn; },
  };
}
test("listener initialization can be retried after rejection", async () => {
  const h = harness({ failFirstListen: true });
  await assert.rejects(h.job.start("verify_job"), /listener unavailable/);
  assert.equal(h.job.busy.value, false);
  h.setInvoke(async () => {
    h.emit({ event: "job_complete", job_id: "job", engine_generation: "engine", result: 42 });
    return { job_id: "job", engine_generation: "engine" };
  });
  assert.equal((await h.job.start("verify_job")).result, 42);
  assert.equal(h.job.busy.value, false);
});
test("a disconnected engine releases the active job, but an old engine cannot", async () => {
  const h = harness();
  const result = h.job.start("verify_job");
  await new Promise(resolve => setImmediate(resolve));
  h.emit({ event: "engine_exit", engine_generation: "old", message: "old" });
  assert.equal(h.job.busy.value, true);
  h.emit({ event: "engine_exit", engine_generation: "engine", message: "disconnected" });
  assert.equal((await result).code, "ENGINE_EXITED");
  assert.equal(h.job.busy.value, false);
  assert.equal(h.job.progress.value, "");
});
test("an early engine exit is replayed even if the start response arrives later", async () => {
  const h = harness();
  h.setInvoke(async () => {
    h.emit({ event: "engine_exit", engine_generation: "engine", message: "disconnected" });
    return { job_id: "job", engine_generation: "engine" };
  });
  assert.equal((await h.job.start("verify_job")).code, "ENGINE_EXITED");
  assert.equal(h.job.busy.value, false);
});
test("malformed job responses never leave the UI busy", async () => {
  const h = harness();
  h.setInvoke(async () => ({}));
  await assert.rejects(h.job.start("verify_job"), /job identifier and session/);
  assert.equal(h.job.busy.value, false);
});

test("more than fifty early tokens are retained before the start response", async () => {
  const h = harness();
  h.setInvoke(async () => {
    for (let i = 0; i < 200; i++) {
      h.emit({ event: "token", job_id: "job", engine_generation: "engine", text: "x" });
    }
    h.emit({ event: "job_complete", job_id: "job", engine_generation: "engine", result: 42 });
    return { job_id: "job", engine_generation: "engine" };
  });
  assert.equal((await h.job.start("verify_job")).result, 42);
  assert.equal(h.job.streamed.value, "x".repeat(200));
});


test("closing a workspace clears streamed plaintext and suppresses late tokens", async () => {
  const h = harness();
  const result = h.job.start("verify_job");
  await new Promise(resolve => setImmediate(resolve));
  h.emit({ event: "token", job_id: "job", engine_generation: "engine", text: "secret" });
  assert.equal(h.job.streamed.value, "secret");
  h.job.clearSensitiveState();
  h.emit({ event: "token", job_id: "job", engine_generation: "engine", text: "late secret" });
  assert.equal(h.job.streamed.value, "");
  h.emit({ event: "job_complete", job_id: "job", engine_generation: "engine", result: 42 });
  await result;
  h.job.clearSensitiveState();
  assert.equal(h.job.streamed.value, "");
});
test("locking before a start reply also discards buffered plaintext", async () => {
  const h = harness();
  h.setInvoke(async () => {
    h.emit({ event: "token", job_id: "job", engine_generation: "engine", text: "secret" });
    h.job.clearSensitiveState();
    h.emit({ event: "token", job_id: "job", engine_generation: "engine", text: "late secret" });
    h.emit({ event: "job_complete", job_id: "job", engine_generation: "engine", result: 42 });
    return { job_id: "job", engine_generation: "engine" };
  });
  assert.equal((await h.job.start("verify_job")).result, 42);
  assert.equal(h.job.streamed.value, "");
});
