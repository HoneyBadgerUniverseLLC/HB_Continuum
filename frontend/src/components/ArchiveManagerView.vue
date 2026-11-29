<script setup lang="ts">
import { computed, onMounted, ref } from "vue";
import { invoke } from "@tauri-apps/api/core";
import { useEngineJob } from "../composables/useEngineJob";

const props = defineProps<{
  onError: (message: string) => void;
  onChanged: () => void;
}>();

interface KindRow {
  kind: string;
  objects: number;
  bytes: number;
}

interface ManagerStatus {
  path: string;
  name: string;
  schema: Record<string, number | null>;
  encryption: {
    encrypted: boolean;
    unlocked: boolean;
    descriptor_version?: number | null;
    content_key_available?: boolean;
    warning?: string;
  };
  storage: {
    managed_bytes: number;
    objects: number;
    associations: number;
    by_kind: KindRow[];
    referenced_files: number;
    referenced_bytes: number;
  };
  coverage: { versioned_associations: number; preserved_only_associations: number };
  index: { messages: number; message_index: number; records: number; record_index: number };
  integrity: { missing: number; corrupt: number; orphaned: number; staging: number };
  activity: { last_import: string | null; last_sync: string | null; last_message: string | null };
  snapshots: string[];
  warnings: string[];
}

const status = ref<ManagerStatus | null>(null);
const checked = ref("");
const auditResult = ref("");
const { busy, progress, start, cancel } = useEngineJob();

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

function when(value: string | null): string {
  return value ? value.replace("T", " ").replace(/(\+00:00|Z)$/, " UTC") : "never recorded";
}

const storageTotal = computed(() => {
  if (!status.value) return 0;
  return status.value.storage.managed_bytes + status.value.storage.referenced_bytes;
});

const lockLabel = computed(() => {
  const encryption = status.value?.encryption;
  if (!encryption) return "unknown";
  if (!encryption.encrypted) return "Not encrypted";
  return encryption.unlocked ? "Encrypted · unlocked in this session" : "Encrypted · locked";
});

const integrityProblem = computed(() => {
  const integrity = status.value?.integrity;
  if (!integrity) return 0;
  return integrity.missing + integrity.corrupt;
});

// Preserve and index are different promises; the screen must not merge them.
const coverageRows = computed(() => {
  const coverage = status.value?.coverage;
  if (!coverage) return [];
  return [
    { label: "Preserved with a link to a searchable record", value: coverage.versioned_associations },
    { label: "Preserved but not indexed (archived only)", value: coverage.preserved_only_associations },
  ];
});

async function refresh() {
  try {
    status.value = (await invoke("archive_manager")) as ManagerStatus;
    checked.value = new Date().toLocaleTimeString();
    props.onChanged();
  } catch (e) {
    props.onError(String(e));
  }
}

async function deepAudit() {
  auditResult.value = "";
  try {
    const outcome = await start("objects_audit");
    if (outcome.event === "job_error") {
      props.onError(String(outcome.message || "object check failed"));
      return;
    }
    const result = outcome.result || {};
    const bad = (result.missing?.length || 0) + (result.corrupt?.length || 0);
    auditResult.value =
      `${result.checked ?? 0} of ${result.objects ?? 0} objects re-hashed · ` +
      `${bad} missing or damaged` + (result.cancelled ? " (cancelled, progress kept)" : "");
    await refresh();
  } catch (e) {
    props.onError(String(e));
  }
}

onMounted(refresh);
</script>

<template>
  <section class="view">
    <div class="row">
      <button :disabled="busy" @click="refresh">Refresh</button>
      <button :disabled="busy" @click="deepAudit">
        {{ busy ? "Checking…" : "Re-hash every managed object" }}
      </button>
      <button v-if="busy" class="secondary" @click="cancel">Cancel</button>
      <span v-if="checked" class="meta">checked {{ checked }}</span>
    </div>
    <p v-if="progress" class="meta">{{ progress }}</p>
    <p v-if="auditResult" class="meta">{{ auditResult }}</p>

    <div v-if="status">
      <p class="section-title">Archive</p>
      <ul class="counts">
        <li>Name: <strong>{{ status.name }}</strong></li>
        <li>Location: <code>{{ status.path }}</code></li>
        <li>
          Schema versions: archive
          {{ status.schema.archive ?? "none" }}, catalog {{ status.schema.catalog ?? "none" }},
          research {{ status.schema.research ?? "none" }}
        </li>
        <li>{{ lockLabel }}</li>
        <li v-if="status.encryption.content_key_available === false" class="warn">
          This build has no authenticated object encryption, so preserved content is not
          sealed. Install the <code>cryptography</code> package to enable it.
        </li>
      </ul>

      <p class="section-title">Storage</p>
      <ul class="counts">
        <li>
          Continuum-managed copies: {{ bytes(status.storage.managed_bytes) }}
          ({{ status.storage.objects.toLocaleString() }} objects,
          {{ status.storage.associations.toLocaleString() }} references)
        </li>
        <li>
          Externally referenced source files: {{ bytes(status.storage.referenced_bytes) }}
          ({{ status.storage.referenced_files.toLocaleString() }} files)
        </li>
        <li>Total accounted for: {{ bytes(storageTotal) }}</li>
      </ul>
      <table v-if="status.storage.by_kind.length" class="kinds">
        <thead>
          <tr><th scope="col">Kind</th><th scope="col">Objects</th><th scope="col">Stored</th></tr>
        </thead>
        <tbody>
          <tr v-for="row in status.storage.by_kind" :key="row.kind">
            <td>{{ row.kind }}</td>
            <td>{{ row.objects.toLocaleString() }}</td>
            <td>{{ bytes(row.bytes) }}</td>
          </tr>
        </tbody>
      </table>
      <p class="meta">
        Managed copies live inside the archive and survive moving or deleting the original
        files. Externally referenced files stay wherever they were; if that folder moves,
        those references break.
      </p>

      <p class="section-title">Coverage</p>
      <ul class="counts">
        <li v-for="row in coverageRows" :key="row.label">
          {{ row.label }}: {{ row.value.toLocaleString() }}
        </li>
        <li>
          Search index: {{ status.index.message_index.toLocaleString() }} of
          {{ status.index.messages.toLocaleString() }} messages ·
          {{ status.index.record_index.toLocaleString() }} of
          {{ status.index.records.toLocaleString() }} catalog records
        </li>
      </ul>
      <p class="meta">
        Preserving a file and indexing its text are separate promises. A file can be safely
        archived without being searchable, and the counts above are never added together.
      </p>

      <p class="section-title">Integrity</p>
      <p :class="['headline', { bad: integrityProblem }]">
        <template v-if="!integrityProblem">
          No missing or damaged managed objects
        </template>
        <template v-else>
          {{ status.integrity.missing }} missing · {{ status.integrity.corrupt }} damaged
        </template>
      </p>
      <ul class="counts">
        <li>Orphaned object files: {{ status.integrity.orphaned }}</li>
        <li>Interrupted import staging files: {{ status.integrity.staging }}</li>
      </ul>
      <p class="meta">
        This is a presence and size check. Use Health for a full re-hash of every managed
        object.
      </p>

      <p class="section-title">Activity</p>
      <ul class="counts">
        <li>Last import: {{ when(status.activity.last_import) }}</li>
        <li>Last mailbox synchronization: {{ when(status.activity.last_sync) }}</li>
        <li>Latest message in the archive: {{ when(status.activity.last_message) }}</li>
        <li>
          Schema snapshots kept beside the archive:
          {{ status.snapshots.length ? status.snapshots.join(", ") : "none" }}
        </li>
      </ul>
      <p class="meta">
        Snapshots are pre-migration copies of the databases, not backups. Use Backup for a
        verified snapshot you can restore.
      </p>

      <ul v-if="status.warnings.length" class="warnings">
        <li v-for="warning in status.warnings" :key="warning">{{ warning }}</li>
      </ul>
      <details>
        <summary>Full report</summary>
        <pre class="json">{{ JSON.stringify(status, null, 2) }}</pre>
      </details>
    </div>
    <p v-else class="meta">Reading archive status…</p>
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
  max-width: 70ch;
  line-height: 1.5;
}
.section-title {
  margin: 18px 0 4px;
  font-size: 14px;
  font-weight: 600;
  color: var(--hb-text);
}
.headline {
  font-size: 15px;
}
.headline.bad {
  color: var(--hb-error-text);
}
.warn {
  color: var(--hb-warning-text);
}
.counts {
  font-size: 13px;
  color: var(--hb-text);
  line-height: 1.7;
}
.kinds {
  width: 100%;
  max-width: 420px;
  border-collapse: collapse;
  font-size: 13px;
  margin: 6px 0 4px;
}
.kinds th,
.kinds td {
  text-align: left;
  padding: 4px 10px 4px 0;
  border-bottom: 1px solid var(--hb-border);
}
.kinds th {
  color: var(--hb-text-secondary);
  font-weight: 600;
}
.warnings {
  margin-top: 12px;
  font-size: 13px;
  color: var(--hb-warning-text);
}
.json {
  background: var(--hb-panel-alt);
  padding: 10px;
  font-size: 12px;
  overflow-x: auto;
}
</style>
