<script setup lang="ts">
import { computed, onMounted, ref } from "vue";
import { invoke } from "@tauri-apps/api/core";
import { open } from "@tauri-apps/plugin-dialog";
import { useEngineJob } from "../composables/useEngineJob";

const props = defineProps<{
  onError: (message: string) => void;
  onDone: () => void;
}>();

interface Check {
  key: string;
  label: string;
  status: "ok" | "warn";
  detail: string;
  hint: string;
}
interface Preflight {
  archive: string;
  archive_exists: boolean;
  capabilities: {
    encryption: boolean;
    document_extraction: boolean;
    ocr: boolean;
    pdf_page_rendering: boolean;
    os_credential_store: boolean;
    ollama: { enabled: boolean; reachable: boolean; models: string[] };
  };
  checks: Check[];
  disk: { free_bytes: number | null; total_bytes: number | null };
}

const step = ref(1);
// The current engine archive path is the source of truth; the wizard must not
// invent a different default (e.g. ~/.hb-continuum) and silently relocate the
// archive the rest of the app is pointing at.
const path = ref("");
const encrypted = ref(false);
const storageMode = ref<"Preserve" | "Reference">("Preserve");
const password = ref("");
const passwordAgain = ref("");
const preflight = ref<Preflight | null>(null);
const busy = ref(false);
const notice = ref("");
const importPaths = ref<string[]>([]);
const importSurvey = ref<any>(null);
const importResult = ref<any>(null);
const {
  busy: importBusy,
  progress: importProgress,
  start: startJob,
  cancel: cancelJob,
} = useEngineJob();

const freeSpace = computed(() => {
  const bytes = preflight.value?.disk.free_bytes;
  if (bytes === null || bytes === undefined) return "unknown";
  return `${Math.round(bytes / (1024 * 1024 * 1024))} GiB free`;
});

const warnings = computed(
  () => preflight.value?.checks.filter((check) => check.status !== "ok") ?? [],
);

async function chooseFolder() {
  try {
    const selected = await open({ directory: true, multiple: false, title: "Archive folder" });
    if (!selected || Array.isArray(selected)) return;
    path.value = selected;
  } catch (e) {
    props.onError(String(e));
  }
}

async function createOrOpen() {
  notice.value = "";
  if (!path.value.trim()) {
    notice.value = "Choose a folder first.";
    return;
  }
  if (encrypted.value) {
    if (password.value.length < 12) {
      notice.value = "Use at least 12 characters for the archive password.";
      return;
    }
    if (password.value !== passwordAgain.value) {
      notice.value = "The two passwords do not match.";
      return;
    }
  }
  busy.value = true;
  try {
    await invoke("set_archive", { path: path.value.trim() });
    const status = (await invoke("archive_status")) as { exists: boolean };
    if (!status.exists) {
      await invoke("create_archive", {
        path: path.value.trim(),
        password: encrypted.value ? password.value : null,
        storageMode: storageMode.value,
      });
      await invoke("set_archive", { path: path.value.trim() });
    }
    password.value = "";
    passwordAgain.value = "";
    await loadPreflight();
    step.value = 2;
  } catch (e) {
    props.onError(String(e));
  } finally {
    busy.value = false;
  }
}

async function loadPreflight() {
  try {
    preflight.value = (await invoke("preflight_check")) as Preflight;
  } catch (e) {
    props.onError(String(e));
  }
}

async function loadArchivePath() {
  try {
    const status = (await invoke("archive_status")) as { path?: string };
    if (status && typeof status.path === "string" && status.path) {
      path.value = status.path;
    }
  } catch (e) {
    props.onError(String(e));
  }
}

async function chooseImportFiles() {
  try {
    const selected = await open({
      multiple: true,
      title: "Choose email, documents or archives to import",
    });
    if (!selected) return;
    importPaths.value = Array.isArray(selected) ? selected : [selected];
    importSurvey.value = null;
    importResult.value = null;
  } catch (e) {
    props.onError(String(e));
  }
}

async function chooseImportFolder() {
  try {
    const selected = await open({
      directory: true,
      multiple: false,
      title: "Choose a folder to import",
    });
    if (!selected || Array.isArray(selected)) return;
    importPaths.value = [selected];
    importSurvey.value = null;
    importResult.value = null;
  } catch (e) {
    props.onError(String(e));
  }
}

async function runSurvey() {
  importSurvey.value = null;
  importResult.value = null;
  try {
    importSurvey.value = (await invoke("intake_survey", {
      paths: importPaths.value,
      mode: storageMode.value,
    })) as any;
  } catch (e) {
    props.onError(String(e));
  }
}

async function runImport() {
  if (!importPaths.value.length) return;
  importResult.value = null;
  try {
    const outcome = await startJob("intake_run", {
      paths: importPaths.value,
      mode: storageMode.value,
    });
    if (outcome.event === "job_error") {
      props.onError(String(outcome.message || "Import failed"));
      return;
    }
    importResult.value = outcome.result;
    // A cancelled run kept its partial work; do not leave the wizard until the
    // user has seen the result and either retried or chosen to move on.
    if (outcome.result?.status === "ok" && !outcome.result.cancelled) {
      props.onDone();
    }
  } catch (e) {
    props.onError(String(e));
  }
}

onMounted(() => {
  void loadArchivePath();
  void loadPreflight();
});
</script>

<template>
  <section class="wizard">
    <header>
      <h1>Set up HB Continuum</h1>
      <ol class="steps">
        <li :class="{ active: step === 1 }">1. Archive</li>
        <li :class="{ active: step === 2 }">2. Readiness</li>
        <li :class="{ active: step === 3 }">3. First import</li>
      </ol>
    </header>

    <div v-if="step === 1" class="panel">
      <h2>Where should this archive live?</h2>
      <label>
        Archive folder
        <input v-model="path" type="text" spellcheck="false" />
      </label>
      <button type="button" @click="chooseFolder">Choose folder…</button>

      <fieldset>
        <legend>Storage mode</legend>
        <label class="choice">
          <input v-model="storageMode" type="radio" value="Preserve" />
          <span>
            <strong>Preserve (recommended)</strong>
            Copies each original — email, attachments, exported files, documents,
            photos and video — into the archive. The archive keeps working when the
            original folder moves, is reorganised or is deleted, and an encrypted
            archive then protects that copy too. It needs the space: roughly the
            size of everything you import.
          </span>
        </label>
        <label class="choice">
          <input v-model="storageMode" type="radio" value="Reference" />
          <span>
            <strong>Reference</strong>
            Indexes files where they already are and records only their path.
            Nothing is copied, so nothing can be recovered if the original is
            moved, edited or deleted, and an encrypted archive does not protect
            those files.
          </span>
        </label>
      </fieldset>

      <fieldset>
        <legend>Protection</legend>
        <label class="choice">
          <input v-model="encrypted" type="radio" :value="false" />
          <span>
            <strong>Standard archive</strong>
            Plain SQLite databases in the folder. Your operating system's disk
            encryption (FileVault, BitLocker, LUKS) protects them at rest.
          </span>
        </label>
        <label class="choice">
          <input v-model="encrypted" type="radio" :value="true" />
          <span>
            <strong>Encrypted archive (SQLCipher)</strong>
            The databases, the managed object store and the preserved copy of every
            message are encrypted with a password you choose, which is required
            every time the archive is opened. Files you leave in Reference mode,
            plus preferences, exports and logs, stay outside that boundary.
          </span>
        </label>
      </fieldset>

      <div v-if="encrypted" class="password">
        <label>
          Password
          <input v-model="password" type="password" autocomplete="new-password" />
        </label>
        <label>
          Repeat password
          <input v-model="passwordAgain" type="password" autocomplete="new-password" />
        </label>
        <p class="meta">
          There is no recovery mechanism. Store the password in a password manager.
        </p>
      </div>

      <p v-if="preflight && preflight.capabilities.encryption === false" class="warning">
        This build cannot create encrypted archives (sqlcipher3 is missing). Use a
        standard archive or install the packaged release.
      </p>
      <p v-if="notice" class="notice">{{ notice }}</p>
      <button :disabled="busy" @click="createOrOpen">Create or open this archive</button>
    </div>

    <div v-else-if="step === 2" class="panel">
      <h2>System readiness</h2>
      <p class="meta">{{ preflight?.archive }} · {{ freeSpace }}</p>
      <ul class="checks">
        <li v-for="check in preflight?.checks ?? []" :key="check.key">
          <span :class="['badge', check.status]">{{ check.status === "ok" ? "OK" : "CHECK" }}</span>
          <span class="label">{{ check.label }}</span>
          <span class="meta">{{ check.detail }}</span>
          <span v-if="check.status !== 'ok'" class="hint">{{ check.hint }}</span>
        </li>
      </ul>
      <p v-if="preflight?.capabilities.ollama.reachable" class="meta">
        Local models: {{ preflight.capabilities.ollama.models.join(", ") || "none pulled yet" }}
      </p>
      <p v-if="!warnings.length" class="notice">
        Everything optional is available. Continue whenever you are ready.
      </p>
      <div class="row">
        <button :disabled="busy" @click="loadPreflight">Re-check</button>
        <button @click="step = 1">Back</button>
        <button @click="step = 3">Continue</button>
      </div>
    </div>

    <div v-else class="panel">
      <h2>Bring in your first records</h2>
      <p class="meta">
        Nothing is uploaded. Every import is local and can be repeated safely.
        Choose any mix of <code>.eml</code>, <code>.mbox</code>, Facebook exports,
        documents or structured files; the survey explains what will happen before
        anything is written.
      </p>
      <p v-if="importProgress" class="meta job-progress" aria-live="polite">
        {{ importProgress }}
      </p>
      <div class="row">
        <button :disabled="importBusy" @click="chooseImportFiles">Choose files…</button>
        <button :disabled="importBusy" @click="chooseImportFolder">Choose a folder…</button>
        <label class="mode">
          Storage mode
          <select v-model="storageMode" :disabled="importBusy">
            <option value="Preserve">Preserve — copy originals into the archive</option>
            <option value="Reference">Reference — keep only the path</option>
          </select>
        </label>
        <button :disabled="!importPaths.length || importBusy" @click="runSurvey">Survey</button>
        <button :disabled="!importPaths.length || importBusy" @click="runImport">
          {{ importBusy ? "Importing…" : "Import" }}
        </button>
        <button v-if="importBusy" @click="cancelJob">Cancel</button>
      </div>
      <p v-if="importPaths.length" class="meta">
        {{ importPaths.length === 1 ? importPaths[0] : importPaths.length + " selections" }}
      </p>

      <div v-if="importSurvey" class="survey">
        <p class="meta">
          {{ importSurvey.files_discovered.toLocaleString() }} files ·
          {{ importSurvey.storage_mode }} mode
          <span v-if="importSurvey.encrypted"> · encrypted archive</span>
        </p>
        <ul v-if="importSurvey.unsupported && importSurvey.unsupported.length" class="errors">
          <li v-for="item in importSurvey.unsupported" :key="item.path">
            <span class="meta">{{ item.path }}</span> {{ item.reason }}
          </li>
        </ul>
        <ul v-if="importSurvey.problems && importSurvey.problems.length" class="errors">
          <li v-for="(problem, i) in importSurvey.problems" :key="i">{{ problem }}</li>
        </ul>
      </div>

      <div v-if="importResult">
        <p class="meta">
          Import finished: {{ importResult.totals.preserved_objects.toLocaleString() }} objects
          preserved · {{ importResult.totals.indexed_records.toLocaleString() }} records indexed ·
          {{ importResult.totals.duplicates.toLocaleString() }} already present ·
          {{ importResult.totals.unsupported.toLocaleString() }} preserved but not indexed ·
          {{ importResult.totals.errors.length }} errors
          <span v-if="importResult.cancelled">· cancelled, completed work was kept</span>
        </p>
        <ul v-if="importResult.totals.errors.length" class="errors">
          <li v-for="(error, i) in importResult.totals.errors" :key="i">{{ error }}</li>
        </ul>
      </div>

      <div class="row">
        <button :disabled="importBusy" @click="step = 2">Back</button>
        <button :disabled="importBusy" @click="onDone">Skip for now</button>
      </div>
      <p class="meta">
        Synchronizing an IMAP account with an app password or OAuth2 is available in
        the Sync workspace at any time.
      </p>
    </div>
  </section>
</template>

<style scoped>
.wizard {
  max-width: 46rem;
  margin: 2rem auto;
  padding: 0 1.5rem;
}
.steps {
  display: flex;
  gap: 1.5rem;
  list-style: none;
  padding: 0;
  margin: 0 0 1.5rem;
  color: var(--hb-muted, #5c5c66);
}
.steps .active {
  color: var(--hb-accent, #0a58ca);
  font-weight: 600;
}
.panel label {
  display: block;
  margin-bottom: 0.75rem;
}
.panel input[type="text"],
.panel input[type="password"] {
  width: 100%;
  max-width: 32rem;
}
fieldset {
  border: 1px solid var(--hb-border, #d8d8dc);
  border-radius: 0.5rem;
  padding: 0.75rem 1rem;
  margin: 1rem 0;
}
.choice {
  display: flex;
  gap: 0.6rem;
  align-items: flex-start;
  padding: 0.4rem 0;
}
.checks {
  list-style: none;
  padding: 0;
}
.checks li {
  display: grid;
  grid-template-columns: 4.5rem 1fr;
  gap: 0.25rem 0.75rem;
  padding: 0.5rem 0;
  border-bottom: 1px solid var(--hb-border, #ececf0);
}
.badge {
  font-size: 0.7rem;
  font-weight: 700;
  letter-spacing: 0.04em;
  border-radius: 0.25rem;
  padding: 0.15rem 0.35rem;
  text-align: center;
}
.badge.ok {
  background: #e2f5e6;
  color: #1f7a3d;
}
.badge.warn {
  background: #fdf0d8;
  color: #9a5b00;
}
.hint {
  grid-column: 2;
  font-size: 0.8rem;
  color: var(--hb-muted, #5c5c66);
}
.row {
  display: flex;
  gap: 0.75rem;
  margin-top: 1rem;
  flex-wrap: wrap;
  align-items: center;
}
.mode {
  display: flex;
  align-items: center;
  gap: 0.4rem;
  font-size: 0.8rem;
  color: var(--hb-muted, #5c5c66);
}
.job-progress {
  font-variant-numeric: tabular-nums;
}
.survey {
  margin: 0.5rem 0 1rem;
}
.errors {
  color: #9a5b00;
  font-size: 0.8rem;
  margin: 0.5rem 0;
  padding-left: 1.25rem;
}
.notice {
  font-weight: 600;
}
.warning {
  color: #9a5b00;
}
</style>
