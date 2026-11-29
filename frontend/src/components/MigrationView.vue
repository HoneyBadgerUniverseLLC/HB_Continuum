<script setup lang="ts">
import { ref } from "vue";
import { invoke } from "@tauri-apps/api/core";
import { open } from "@tauri-apps/plugin-dialog";
import { useEngineJob } from "../composables/useEngineJob";

const props = defineProps<{
  onError: (message: string) => void;
  onChanged: () => void;
}>();

interface SourceReport {
  path: string;
  readable: boolean;
  encrypted: boolean;
  locked: boolean;
  messages: number;
  records: number;
  objects: number;
  object_bytes: number;
  dossiers: number;
  problems: string[];
}

interface Preview {
  destination: string | null;
  messages: { copied: number; unique: number; duplicates: number };
  objects: { copied: number; unique: number; duplicates: number; unique_bytes: number };
  estimated_bytes: number;
  collisions: Record<string, unknown[]>;
  problems: { path: string; problem: string }[];
  destructive: boolean;
  next_step: string;
}

const sources = ref<string[]>([]);
const destination = ref("");
const inspect = ref<{ sources: SourceReport[]; totals: Record<string, number> } | null>(null);
const preview = ref<Preview | null>(null);
const approved = ref(false);
const encryptDestination = ref(false);
const destinationPassword = ref("");
const notice = ref("");
const result = ref<any>(null);
const { busy, progress, start, cancel } = useEngineJob();

async function chooseSources() {
  try {
    const selected = await open({ directory: true, multiple: true });
    if (!selected) return;
    sources.value = Array.isArray(selected) ? selected : [selected];
    inspect.value = null;
    preview.value = null;
    result.value = null;
    approved.value = false;
  } catch (e) {
    props.onError(String(e));
  }
}

async function chooseDestination() {
  try {
    const selected = await open({ directory: true, multiple: false });
    if (!selected || Array.isArray(selected)) return;
    destination.value = selected;
  } catch (e) {
    props.onError(String(e));
  }
}

function bytes(value: number): string {
  if (!value) return "0 B";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let size = value;
  let unit = 0;
  while (size >= 1024 && unit < units.length - 1) {
    size /= 1024;
    unit += 1;
  }
  return `${size >= 10 || unit === 0 ? Math.round(size) : size.toFixed(1)} ${units[unit]}`;
}

async function runInspect() {
  inspect.value = null;
  preview.value = null;
  result.value = null;
  notice.value = "";
  try {
    inspect.value = (await invoke("consolidate_inspect", {
      sources: sources.value,
    })) as any;
    if (inspect.value && inspect.value.sources.some((s: SourceReport) => s.encrypted)) {
      notice.value =
        "One or more sources are encrypted. The migration will ask for each password as it goes; " +
        "an encrypted source without a password is reported locked, never skipped.";
    }
  } catch (e) {
    props.onError(String(e));
  }
}

async function runPreview() {
  preview.value = null;
  result.value = null;
  approved.value = false;
  try {
    preview.value = (await invoke("consolidate_preview", {
      sources: sources.value,
      destination: destination.value || null,
    })) as Preview;
  } catch (e) {
    props.onError(String(e));
  }
}

async function runMigration() {
  if (!approved.value) {
    props.onError("Read the preview above and tick the approval box first.");
    return;
  }
  if (encryptDestination.value && destinationPassword.value.length < 12) {
    props.onError("Use at least 12 characters for the destination password.");
    return;
  }
  result.value = null;
  try {
    const outcome = await start("consolidate_execute", {
      sources: sources.value,
      destination: destination.value,
      consent: true,
      encrypt: encryptDestination.value,
      password: encryptDestination.value ? destinationPassword.value : null,
    });
    if (outcome.event === "job_error") {
      props.onError(String(outcome.message || "migration failed"));
      return;
    }
    result.value = outcome.result;
    destinationPassword.value = "";
    approved.value = false;
    props.onChanged();
  } catch (e) {
    props.onError(String(e));
  }
}
</script>

<template>
  <section class="view">
    <div class="row">
      <button :disabled="busy" @click="chooseSources">Choose source archives…</button>
      <button :disabled="!sources.length || busy" @click="runInspect">Inspect</button>
      <button :disabled="!sources.length || busy" @click="chooseDestination">Choose destination…</button>
      <button :disabled="!sources.length || busy" @click="runPreview">Preview</button>
    </div>
    <p v-if="sources.length" class="meta">
      {{ sources.length === 1 ? sources[0] : sources.length + " source archives" }}
      <span v-if="destination"> → {{ destination }}</span>
    </p>
    <p v-if="notice" class="notice">{{ notice }}</p>
    <p v-if="progress" class="meta job-progress" aria-live="polite">{{ progress }}</p>

    <div v-if="inspect" class="panel">
      <p class="section-title">
        {{ inspect.totals.sources }} source archives · {{ inspect.totals.messages }} messages ·
        {{ inspect.totals.objects }} preserved objects
      </p>
      <ul class="counts">
        <li v-for="source in inspect.sources" :key="source.path">
          <strong>{{ source.path }}</strong>
          <span v-if="source.locked" class="warn">— locked, needs its password</span>
          <span v-else-if="!source.readable" class="warn">— not an HB Continuum archive</span>
          <span v-else>
            · {{ source.messages }} messages · {{ source.objects }} objects ·
            {{ source.records }} records · {{ source.dossiers }} dossiers
          </span>
          <span v-if="source.problems.length" class="warn">
            ({{ source.problems.length }} problem{{ source.problems.length === 1 ? "" : "s" }})
          </span>
        </li>
      </ul>
    </div>

    <div v-if="preview" class="panel">
      <p class="section-title">Migration preview</p>
      <ul class="counts">
        <li>
          Messages: {{ preview.messages.copied }} total → {{ preview.messages.unique }} unique,
          {{ preview.messages.duplicates }} duplicates
        </li>
        <li>
          Preserved objects: {{ preview.objects.copied }} total →
          {{ preview.objects.unique }} unique, {{ preview.objects.duplicates }} duplicates
        </li>
        <li>Destination needs about {{ bytes(preview.estimated_bytes) }}</li>
        <li v-for="(clashes, table) in preview.collisions" :key="table" class="warn">
          {{ table }} have the same name in two sources — they will be kept apart, never merged.
        </li>
        <li v-for="problem in preview.problems" :key="problem.path + problem.problem" class="warn">
          {{ problem.path }}: {{ problem.problem }}
        </li>
      </ul>
      <p class="meta">
        Consolidation always writes to a <strong>new</strong> archive and never modifies a source.
        {{ preview.next_step }}
      </p>

      <label class="choice">
        <input v-model="approved" type="checkbox" />
        I have reviewed the preview and want to build the consolidated archive.
      </label>
      <label class="choice">
        <input v-model="encryptDestination" type="checkbox" />
        Encrypt the destination archive
      </label>
      <label v-if="encryptDestination" class="choice">
        Destination password
        <input v-model="destinationPassword" type="password" autocomplete="new-password" />
      </label>
      <div class="row">
        <button :disabled="busy || !approved" @click="runMigration">
          {{ busy ? "Migrating…" : "Build the consolidated archive" }}
        </button>
        <button v-if="busy" @click="cancel">Cancel</button>
      </div>
    </div>

    <div v-if="result">
      <p :class="['headline', { bad: !result.ok }]">
        {{ result.status === "complete" ? "Consolidation complete and verified" : result.status }}
      </p>
      <ul class="counts">
        <li>Messages indexed: {{ result.coverage.messages }}</li>
        <li>Records indexed: {{ result.coverage.records }}</li>
        <li>
          Managed objects: {{ result.objects.objects }} ·
          missing {{ result.objects.missing }} · damaged {{ result.objects.corrupt }}
        </li>
        <li v-for="problem in result.problems" :key="problem" class="warn">{{ problem }}</li>
      </ul>
      <p class="meta">
        {{ result.next_step }} Open it with the Archive field in the header once you are satisfied.
      </p>
    </div>
  </section>
</template>

<style scoped>
.row {
  display: flex;
  gap: 8px;
  margin-bottom: 12px;
  align-items: center;
}
button {
  padding: 8px 16px;
}
.meta {
  color: var(--hb-text-secondary);
  font-size: 13px;
  line-height: 1.5;
}
.notice {
  color: var(--hb-info-text);
  font-size: 13px;
}
.job-progress {
  margin: 6px 0;
}
.section-title {
  margin: 14px 0 4px;
  font-size: 14px;
  font-weight: 600;
}
.panel {
  margin-top: 12px;
}
.counts {
  font-size: 13px;
  line-height: 1.7;
}
.warn {
  color: var(--hb-warning-text);
}
.headline {
  font-size: 15px;
}
.headline.bad {
  color: var(--hb-error-text);
}
.choice {
  display: flex;
  gap: 8px;
  align-items: flex-start;
  margin-top: 10px;
  font-size: 13px;
  max-width: 64ch;
}
.choice input[type="text"],
.choice input[type="password"] {
  margin-top: 4px;
}
</style>
