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
let terminal: JobOutcome | null = null;
let waiter: ((outcome: JobOutcome) => void) | null = null;
const recent: any[] = [];
let unlistenPromise: Promise<UnlistenFn> | null = null;

function apply(payload: any) {
  if (!activeJob || payload.job_id !== activeJob) return;
  if (payload.event === "progress") {
    progress.value = `${payload.done}/${payload.total} ${payload.status}`;
    return;
  }
  if (payload.event === "token") {
    streamed.value += String(payload.text ?? "");
    return;
  }
  if (payload.event !== "job_complete" && payload.event !== "job_error") return;
  if (terminal) return;
  terminal = {
    event: payload.event,
    result: payload.result,
    code: payload.code,
    message: payload.message,
  };
  busy.value = false;
  if (waiter) {
    const resolve = waiter;
    waiter = null;
    resolve(terminal);
  }
}

function handle(payload: any) {
  recent.push(payload);
  if (recent.length > 50) recent.shift();
  apply(payload);
}

function ensureListener(): Promise<UnlistenFn> {
  if (!unlistenPromise) {
    unlistenPromise = listen("engine-event", (event) => handle(event.payload));
  }
  return unlistenPromise;
}

async function cancel() {
  if (!activeJob) return;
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
  progress.value = "starting…";
  streamed.value = "";
  try {
    await ensureListener();
  } catch (e) {
    busy.value = false;
    progress.value = "";
    throw e;
  }
  let jobId: string;
  try {
    const response = (await invoke(method, params)) as { job_id: string };
    jobId = response.job_id;
  } catch (e) {
    busy.value = false;
    progress.value = "";
    throw e;
  }
  activeJob = jobId;
  terminal = null;
  for (const payload of recent) apply(payload);
  if (terminal) return terminal;
  return new Promise<JobOutcome>((resolve) => {
    waiter = resolve;
  });
}

export function useEngineJob() {
  return { busy, progress, streamed, start, cancel };
}
