<script setup lang="ts">
import { computed, onMounted, ref } from "vue";
import { invoke } from "@tauri-apps/api/core";
import { open } from "@tauri-apps/plugin-dialog";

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
const path = ref("~/.hb-continuum");
const encrypted = ref(false);
const storageMode = ref<"Preserve" | "Reference">("Preserve");
const password = ref("");
const passwordAgain = ref("");
const preflight = ref<Preflight | null>(null);
const busy = ref(false);
const notice = ref("");
const importing = ref<{ kind: string; path: string } | null>(null);
const importResult = ref("");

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

async function pickImport(kind: "mbox" | "facebook" | "documents") {
  try {
    const selected = await open({
      multiple: kind !== "mbox",
      title:
        kind === "mbox"
          ? "Choose a Google Takeout .mbox file"
          : kind === "facebook"
            ? "Choose your Facebook export folder"
            : "Choose documents or .eml files",
    });
    if (!selected) return;
    importing.value = {
      kind,
      path: Array.isArray(selected) ? selected.join(",") : String(selected),
    };
  } catch (e) {
    props.onError(String(e));
  }
}

async function runImport() {
  if (!importing.value) return;
  busy.value = true;
  importResult.value = "";
  try {
    const paths = importing.value.path.split(",");
    if (importing.value.kind === "facebook") {
      await invoke("facebook_import", { paths });
      importResult.value = "Facebook export imported.";
    } else if (importing.value.kind === "documents") {
      await invoke("document_import", { paths });
      importResult.value = "Documents imported.";
    } else {
      await invoke("import_eml", { paths });
      importResult.value = "Mail archive imported.";
    }
    props.onDone();
  } catch (e) {
    props.onError(String(e));
  } finally {
    busy.value = false;
  }
}

onMounted(() => {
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
      </p>
      <div class="cards">
        <button class="card" @click="pickImport('mbox')">
          <strong>Google Takeout mail</strong>
          <span class="meta">Choose the .mbox file from a Takeout archive</span>
        </button>
        <button class="card" @click="pickImport('facebook')">
          <strong>Facebook export folder</strong>
          <span class="meta">Folder containing your JSON download</span>
        </button>
        <button class="card" @click="pickImport('documents')">
          <strong>Documents and .eml files</strong>
          <span class="meta">PDF, DOCX, text, Markdown or saved mail</span>
        </button>
      </div>
      <p v-if="importing" class="meta">Selected: {{ importing.path }}</p>
      <div class="row">
        <button :disabled="busy || !importing" @click="runImport">Import</button>
        <button @click="step = 2">Back</button>
        <button @click="onDone">Skip for now</button>
      </div>
      <p v-if="importResult" class="notice">{{ importResult }}</p>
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
.cards {
  display: grid;
  gap: 0.75rem;
  margin: 1rem 0;
}
.card {
  text-align: left;
  padding: 0.9rem 1rem;
  border: 1px solid var(--hb-border, #d8d8dc);
  border-radius: 0.5rem;
  background: transparent;
  cursor: pointer;
  display: grid;
  gap: 0.25rem;
}
.row {
  display: flex;
  gap: 0.75rem;
  margin-top: 1rem;
}
.notice {
  font-weight: 600;
}
.warning {
  color: #9a5b00;
}
</style>
