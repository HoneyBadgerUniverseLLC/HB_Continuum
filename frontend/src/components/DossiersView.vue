<script setup lang="ts">
import { computed, onMounted, ref } from "vue";
import { invoke } from "@tauri-apps/api/core";
import { open } from "@tauri-apps/plugin-dialog";

const props = defineProps<{ onError: (message: string) => void; onChanged: () => void }>();

interface DossierSummary {
  id: number;
  workspace: string;
  name: string;
  summary: string;
  created_at: string;
  updated_at: string;
  item_count: number;
}
interface DossierItem {
  id: number;
  position: number;
  source_type: string;
  record_id: string;
  pinned_quote: string;
  investigator_note: string;
  tags: string;
  added_at: string;
  title?: string;
  actor?: string;
  date?: string;
  excerpt?: string;
  resolved?: boolean;
}
interface Dossier extends DossierSummary {
  items: DossierItem[];
}

const dossiers = ref<DossierSummary[]>([]);
const current = ref<Dossier | null>(null);
const chronology = ref<DossierItem[]>([]);
const form = ref({ name: "", summary: "" });
const summaryDraft = ref("");
const notice = ref("");
const busy = ref(false);
const editing = ref<Record<number, { quote: string; note: string; tags: string }>>({});

async function call(params: Record<string, unknown>) {
  return (await invoke("dossier", { params })) as any;
}

async function load() {
  try {
    const response = (await call({ action: "list" })) as { dossiers: DossierSummary[] };
    dossiers.value = response.dossiers;
  } catch (e) {
    props.onError(String(e));
  }
}

async function openDossier(dossier: DossierSummary) {
  busy.value = true;
  notice.value = "";
  editing.value = {};
  try {
    current.value = (await call({ action: "show", dossier_id: dossier.id })) as Dossier;
    const view = (await call({ action: "chronology", dossier_id: dossier.id })) as {
      items: DossierItem[];
    };
    chronology.value = view.items;
    summaryDraft.value = current.value.summary;
  } catch (e) {
    props.onError(String(e));
  } finally {
    busy.value = false;
  }
}

async function createDossier() {
  if (!form.value.name.trim()) {
    notice.value = "Enter a dossier name.";
    return;
  }
  busy.value = true;
  try {
    const created = (await call({
      action: "create",
      name: form.value.name,
      summary: form.value.summary,
    })) as Dossier;
    form.value = { name: "", summary: "" };
    await load();
    await openDossier(created as DossierSummary);
    notice.value = "Dossier created.";
    props.onChanged();
  } catch (e) {
    props.onError(String(e));
  } finally {
    busy.value = false;
  }
}

async function saveSummary() {
  if (!current.value) return;
  busy.value = true;
  try {
    await call({ action: "summary", dossier_id: current.value.id, text: summaryDraft.value });
    await openDossier(current.value);
    notice.value = "Executive summary saved. Source records were not touched.";
    props.onChanged();
  } catch (e) {
    props.onError(String(e));
  } finally {
    busy.value = false;
  }
}

function startEditing(item: DossierItem) {
  editing.value = {
    ...editing.value,
    [item.id]: {
      quote: item.pinned_quote,
      note: item.investigator_note,
      tags: item.tags,
    },
  };
}

async function saveItem(item: DossierItem) {
  const draft = editing.value[item.id];
  if (!draft) return;
  busy.value = true;
  try {
    await call({
      action: "update",
      item_id: item.id,
      quote: draft.quote,
      note: draft.note,
      tags: draft.tags,
    });
    delete editing.value[item.id];
    if (current.value) await openDossier(current.value);
    notice.value = "Pin updated.";
    props.onChanged();
  } catch (e) {
    props.onError(String(e));
  } finally {
    busy.value = false;
  }
}

async function removeItem(item: DossierItem) {
  busy.value = true;
  try {
    await call({ action: "remove", item_id: item.id });
    if (current.value) await openDossier(current.value);
    notice.value = "Pin removed from the dossier. The source record is unchanged.";
    props.onChanged();
  } catch (e) {
    props.onError(String(e));
  } finally {
    busy.value = false;
  }
}

async function move(item: DossierItem, direction: -1 | 1) {
  const index = chronology.value.findIndex((entry) => entry.id === item.id);
  if (index < 0) return;
  const target = Math.max(1, item.position + direction);
  busy.value = true;
  try {
    await call({ action: "move", item_id: item.id, position: target });
    if (current.value) await openDossier(current.value);
  } catch (e) {
    props.onError(String(e));
  } finally {
    busy.value = false;
  }
}

async function exportBinder() {
  if (!current.value) return;
  busy.value = true;
  try {
    const directory = await open({ directory: true, multiple: false, title: "Export dossier binder" });
    if (!directory || Array.isArray(directory)) return;
    const report = (await call({
      action: "export",
      dossier_id: current.value.id,
      out: directory,
    })) as { items: number; files: string[]; skipped_sources: unknown[] };
    notice.value = `Exported ${report.items} item(s) and ${report.files.length} file(s) into ${directory}. Verify with sha256sum -c MANIFEST.sha256.`;
    props.onChanged();
  } catch (e) {
    props.onError(String(e));
  } finally {
    busy.value = false;
  }
}

const pinSummary = computed(() =>
  chronology.value.length
    ? `${chronology.value.length} pinned item(s), ordered chronologically`
    : "No evidence pinned yet. Use “Pin to dossier” from search, the timeline, or a citation.",
);

onMounted(() => {
  void load();
});
</script>

<template>
  <section class="view">
    <div class="row">
      <button :disabled="busy" @click="load">Refresh</button>
      <button :disabled="busy || !current" @click="exportBinder">Export binder</button>
      <span class="meta">{{ pinSummary }}</span>
    </div>
    <p v-if="notice" class="notice">{{ notice }}</p>

    <div class="panes">
      <aside class="pane">
        <h2>Dossiers</h2>
        <ul class="list">
          <li v-for="entry in dossiers" :key="entry.id">
            <button
              type="button"
              :class="['entry', { active: current?.id === entry.id }]"
              @click="openDossier(entry)"
            >
              <strong>{{ entry.name }}</strong>
              <span class="meta">{{ entry.item_count }} item(s) · {{ entry.workspace }}</span>
            </button>
          </li>
          <li v-if="!dossiers.length" class="meta">No dossiers yet.</li>
        </ul>
        <h2>New dossier</h2>
        <label>
          Name
          <input v-model="form.name" type="text" maxlength="200" />
        </label>
        <button :disabled="busy" @click="createDossier">Create</button>
      </aside>

      <div v-if="current" class="pane wide">
        <h2>{{ current.name }}</h2>
        <label>
          Executive summary
          <textarea v-model="summaryDraft" rows="4" />
        </label>
        <button :disabled="busy" @click="saveSummary">Save summary</button>

        <ol class="chronology">
          <li v-for="item in chronology" :key="item.id">
            <div class="card">
              <header>
                <strong>{{ item.title || item.record_id }}</strong>
                <span class="badge">{{ item.source_type }}</span>
                <span v-if="!item.resolved" class="warning">source not found</span>
              </header>
              <p class="meta">
                {{ item.date || "undated" }}
                <span v-if="item.actor"> · {{ item.actor }}</span>
                · pinned {{ item.added_at }}
              </p>
              <blockquote v-if="item.pinned_quote">{{ item.pinned_quote }}</blockquote>
              <p v-if="item.investigator_note" class="note">{{ item.investigator_note }}</p>
              <p v-if="item.tags" class="meta">Tags: {{ item.tags }}</p>
              <details v-if="item.excerpt">
                <summary>Source excerpt</summary>
                <p class="excerpt">{{ item.excerpt }}</p>
              </details>

              <div v-if="editing[item.id]" class="editor">
                <label>
                  Pinned quote
                  <textarea v-model="editing[item.id].quote" rows="2" />
                </label>
                <label>
                  Investigator note
                  <textarea v-model="editing[item.id].note" rows="3" />
                </label>
                <label>
                  Tags (comma separated)
                  <input v-model="editing[item.id].tags" type="text" />
                </label>
                <button :disabled="busy" @click="saveItem(item)">Save</button>
                <button @click="delete editing[item.id]">Cancel</button>
              </div>
              <div v-else class="row">
                <button @click="startEditing(item)">Edit note</button>
                <button :disabled="busy" @click="move(item, -1)">Move up</button>
                <button :disabled="busy" @click="move(item, 1)">Move down</button>
                <button :disabled="busy" @click="removeItem(item)">Remove</button>
              </div>
            </div>
          </li>
        </ol>
      </div>
    </div>
  </section>
</template>

<style scoped>
.panes {
  display: grid;
  grid-template-columns: minmax(16rem, 22rem) minmax(0, 1fr);
  gap: 1.5rem;
  align-items: start;
}
.list {
  list-style: none;
  padding: 0;
  margin: 0 0 1.5rem;
}
.entry {
  display: block;
  width: 100%;
  text-align: left;
  padding: 0.6rem 0.75rem;
  border: 1px solid var(--line, #d8d8dc);
  border-radius: 0.4rem;
  background: transparent;
  margin-bottom: 0.4rem;
  cursor: pointer;
}
.entry.active {
  border-color: var(--accent, #0a58ca);
}
.chronology {
  padding-left: 1.25rem;
  margin-top: 1.5rem;
}
.card {
  border: 1px solid var(--line, #d8d8dc);
  border-radius: 0.5rem;
  padding: 0.9rem 1rem;
  margin-bottom: 1rem;
}
.card header {
  display: flex;
  gap: 0.5rem;
  align-items: baseline;
}
.badge {
  font-size: 0.7rem;
  text-transform: uppercase;
  letter-spacing: 0.04em;
  border: 1px solid var(--line, #d8d8dc);
  border-radius: 0.25rem;
  padding: 0.05rem 0.35rem;
}
blockquote {
  margin: 0.6rem 0;
  padding: 0.5rem 0.85rem;
  border-left: 3px solid var(--accent, #0a58ca);
  white-space: pre-wrap;
}
.note,
.excerpt {
  white-space: pre-wrap;
}
.editor label {
  display: block;
  margin-bottom: 0.5rem;
}
.notice {
  font-weight: 600;
}
.warning {
  color: #a8461f;
  font-size: 0.8rem;
}
</style>
