import { ref } from "vue";
import { invoke } from "@tauri-apps/api/core";
import { listen, type UnlistenFn } from "@tauri-apps/api/event";

export interface JobOutcome {
  event: "job_complete" | "job_error";
  result?: any;
  code?: string;
  message?: string;
}

/**
 * Shared controller for engine background jobs.
 *
 * The listener and job state live at module scope, not per component, so a job
 * started in one view keeps its progress and terminal event even when that view
 * unmounts while the engine is still running. Every consumer observes the same
 * `busy`, `progress` and `streamed` refs, and the terminal event is delivered
 * exactly once per job.
 */
const busy = ref(false);
const progress = ref("");
/** Live model output, only populated when a call streams tokens. */
const streamed = ref("");

let activeJob = "";
let activeGeneration = "";
let terminal: JobOutcome | null = null;
let waiter: ((outcome: JobOutcome) => void) | null = null;
const recent: any[] = [];
const EARLY_TOKEN_LIMIT = 1024 * 1024;
let earlyTokenChars = 0;
let earlyTokensTruncated = false;
let suppressStream = false;
let unlistenPromise: Promise<UnlistenFn> | null = null;

function finish(outcome: JobOutcome) {
  if (terminal) return;
  terminal = outcome;
  busy.value = false;
  progress.value = "";
  if (waiter) {
    const resolve = waiter;
    waiter = null;
    resolve(outcome);
  }
}

function apply(payload: any) {
  if (!activeJob || terminal) return;
  if (payload.engine_generation !== activeGeneration) return;
  if (payload.event === "engine_exit") {
    finish({ event: "job_error", code: "ENGINE_EXITED", message: payload.message });
    return;
  }
  if (payload.job_id !== activeJob) return;
  if (payload.event === "progress") {
    progress.value = String(payload.total > 0
      ? payload.done + "/" + payload.total + " " + payload.status : payload.status);
    return;
  }
  if (payload.event === "token") {
    if (!suppressStream) streamed.value += String(payload.text ?? "");
    return;
  }
  if (payload.event !== "job_complete" && payload.event !== "job_error") return;
  finish({ event: payload.event, result: payload.result, code: payload.code, message: payload.message });
}

function handle(payload: any) {
  if (!busy.value) return;
  if (activeJob) {
    apply(payload);
    return;
  }
  // Before the start reply arrives, retain terminal events and coalesce
  // progress/tokens. The old 50-event FIFO could discard a fast completion.
  if (payload.event === "progress") {
    const previous = recent.findIndex(p => p.event === "progress" &&
      p.job_id === payload.job_id && p.engine_generation === payload.engine_generation);
    if (previous >= 0) recent.splice(previous, 1);
  }
  if (payload.event === "token") {
    if (suppressStream) return;
    const text = String(payload.text ?? "");
    const available = Math.max(0, EARLY_TOKEN_LIMIT - earlyTokenChars);
    if (text.length > available) earlyTokensTruncated = true;
    if (!available) return;
    const clipped = text.slice(0, available);
    earlyTokenChars += clipped.length;
    const last = recent[recent.length - 1];
    if (last?.event === "token" && last.job_id === payload.job_id &&
        last.engine_generation === payload.engine_generation) {
      last.text += clipped;
      return;
    }
    payload = { ...payload, text: clipped };
  }
  recent.push(payload);
}

function ensureListener(): Promise<UnlistenFn> {
  if (!unlistenPromise) {
    unlistenPromise = listen("engine-event", (event) => handle(event.payload)).catch((error) => {
      unlistenPromise = null;
      throw error;
    });
  }
  return unlistenPromise;
}

async function cancel() {
  if (!activeJob || !busy.value) return;
  try {
    await invoke("cancel", { jobId: activeJob });
  } catch {
    // The job may already have finished; nothing else to do.
  }
}

async function start(method: string, params: Record<string, unknown> = {}): Promise<JobOutcome> {
  if (busy.value) throw new Error("another operation is already running");
  // Set busy before awaiting the listener so a second concurrent start cannot
  // slip through the busy check while the first is still connecting.
  busy.value = true;
  activeJob = "";
  activeGeneration = "";
  terminal = null;
  recent.length = 0;
  earlyTokenChars = 0;
  earlyTokensTruncated = false;
  progress.value = "starting…";
  streamed.value = "";
  suppressStream = false;
  try {
    await ensureListener();
  } catch (e) {
    busy.value = false;
    progress.value = "";
    throw e;
  }
  let jobId: string;
  let generation: string;
  try {
    const response = (await invoke(method, params)) as { job_id: string; engine_generation: string };
    jobId = response.job_id;
    generation = response.engine_generation;
    if (typeof jobId !== "string" || !jobId || typeof generation !== "string" || !generation) {
      throw new Error("Engine did not return a job identifier and session");
    }
  } catch (e) {
    busy.value = false;
    progress.value = "";
    throw e;
  }
  activeJob = jobId;
  activeGeneration = generation;
  terminal = null;
  for (const payload of recent) apply(payload);
  recent.length = 0;
  if (earlyTokensTruncated && !suppressStream) streamed.value += "\n[Early preview truncated; the completed answer is authoritative.]";
  if (terminal) return terminal;
  return new Promise<JobOutcome>((resolve) => {
    waiter = resolve;
  });
}

function clearSensitiveState() {
  streamed.value = "";
  suppressStream = true;
  earlyTokenChars = 0;
  earlyTokensTruncated = false;
  for (let i = recent.length - 1; i >= 0; i--) {
    if (recent[i].event === "token") recent.splice(i, 1);
  }
  if (!busy.value) {
    terminal = null;
    recent.length = 0;
    activeJob = "";
    activeGeneration = "";
  }
}

export function useEngineJob() {
  return { busy, progress, streamed, start, cancel, clearSensitiveState };
}
