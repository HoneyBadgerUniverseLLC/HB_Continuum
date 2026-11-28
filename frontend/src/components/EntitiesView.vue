<script setup lang="ts">
import { onMounted, ref } from "vue";
import { invoke } from "@tauri-apps/api/core";

const props = defineProps<{ onError: (message: string) => void; onChanged: () => void }>();

interface EntitySummary {
  entity_id: number;
  canonical_name: string;
  entity_type: string;
  notes: string;
  mention_count: number;
}
interface Alias {
  alias_id: number;
  entity_id: number;
  alias_value: string;
  alias_type: string;
  confidence: string;
}
interface TimelineEntry {
  source_type: string;
  record_id: string;
  role: string;
  timestamp: number | null;
}
interface ActivityBucket {
  bucket: string;
  count: number;
}

const entities = ref<EntitySummary[]>([]);
const selected = ref<EntitySummary | null>(null);
const aliases = ref<Alias[]>([]);
const timeline = ref<TimelineEntry[]>([]);
const activity = ref<ActivityBucket[]>([]);
const correspondents = ref<{ name: string; count: number }[]>([]);
const mergeTarget = ref<string>("");
const splitName = ref("");
const notice = ref("");
const busy = ref(false);

async function call(params: Record<string, unknown>) {
  return (await invoke("entities", { params })) as any;
}

async function load() {
  busy.value = true;
  try {
    const response = (await call({ action: "list", limit: 200 })) as {
      entities: EntitySummary[];
    };
    entities.value = response.entities;
  } catch (e) {
    props.onError(String(e));
  } finally {
    busy.value = false;
  }
}

async function open(entity: EntitySummary) {
  selected.value = entity;
  notice.value = "";
  busy.value = true;
  try {
    const [aliasResponse, timelineResponse, activityResponse, peopleResponse] =
      await Promise.all([
        call({ action: "aliases", entity_id: entity.entity_id }) as Promise<{ aliases: Alias[] }>,
        call({ action: "timeline", entity_id: entity.entity_id }) as Promise<{
          timeline: TimelineEntry[];
        }>,
        call({ action: "activity", entity_id: entity.entity_id }) as Promise<{
          activity: ActivityBucket[];
        }>,
        call({ action: "correspondents", entity_id: entity.entity_id }) as Promise<{
          correspondents: { name: string; count: number }[];
        }>,
      ]);
    aliases.value = aliasResponse.aliases;
    timeline.value = timelineResponse.timeline;
    activity.value = activityResponse.activity;
    correspondents.value = peopleResponse.correspondents;
  } catch (e) {
    props.onError(String(e));
  } finally {
    busy.value = false;
  }
}

async function verify(alias: Alias) {
  busy.value = true;
  try {
    await call({ action: "verify", alias_id: alias.alias_id });
    if (selected.value) await open(selected.value);
    notice.value = `Alias ${alias.alias_value} is now verified.`;
    props.onChanged();
  } catch (e) {
    props.onError(String(e));
  } finally {
    busy.value = false;
  }
}

async function split(alias: Alias) {
  if (!splitName.value.trim()) {
    notice.value = "Enter a canonical name for the split identity.";
    return;
  }
  busy.value = true;
  try {
    await call({ action: "split", alias_id: alias.alias_id, name: splitName.value });
    splitName.value = "";
    await load();
    if (selected.value) await open(selected.value);
    notice.value = "Alias split into a separate identity.";
    props.onChanged();
  } catch (e) {
    props.onError(String(e));
  } finally {
    busy.value = false;
  }
}

async function merge() {
  const other = Number(mergeTarget.value);
  if (!selected.value || !Number.isInteger(other) || other <= 0) {
    notice.value = "Enter the numeric id of the identity to absorb.";
    return;
  }
  busy.value = true;
  try {
    await call({ action: "merge", keep: selected.value.entity_id, merge: other });
    mergeTarget.value = "";
    await load();
    if (selected.value) await open(selected.value);
    notice.value = "Identities merged. The absorbed identity's aliases and mentions moved here.";
    props.onChanged();
  } catch (e) {
    props.onError(String(e));
  } finally {
    busy.value = false;
  }
}

onMounted(() => {
  void load();
});
</script>

<template>
  <section class="view">
    <div class="row">
      <button :disabled="busy" @click="load">Refresh</button>
      <span class="meta">{{ entities.length }} identities</span>
    </div>
    <p v-if="notice" class="notice">{{ notice }}</p>

    <div class="panes">
      <aside class="pane">
        <h2>Identities</h2>
        <ul class="list">
          <li v-for="entry in entities" :key="entry.entity_id">
            <button
              type="button"
              :class="['entry', { active: selected?.entity_id === entry.entity_id }]"
              @click="open(entry)"
            >
              <strong>{{ entry.canonical_name }}</strong>
              <span class="meta">{{ entry.entity_type }} · {{ entry.mention_count }} mention(s)</span>
            </button>
          </li>
          <li v-if="!entities.length" class="meta">
            No identities yet. Run <code>dispatch.py entities build</code> to scan the archive.
          </li>
        </ul>
      </aside>

      <div v-if="selected" class="pane wide">
        <h2>{{ selected.canonical_name }}</h2>
        <p class="meta">{{ selected.entity_type }} · id {{ selected.entity_id }}</p>

        <h3>Aliases</h3>
        <ul class="aliases">
          <li v-for="alias in aliases" :key="alias.alias_id">
            <span class="value">{{ alias.alias_value }}</span>
            <span class="meta">{{ alias.alias_type }}</span>
            <span :class="['confidence', alias.confidence]">{{ alias.confidence }}</span>
            <button v-if="alias.confidence !== 'verified'" :disabled="busy" @click="verify(alias)">
              Verify
            </button>
            <button :disabled="busy" @click="split(alias)">Split</button>
          </li>
          <li v-if="!aliases.length" class="meta">No aliases recorded.</li>
        </ul>
        <label>
          Name for a split identity
          <input v-model="splitName" type="text" placeholder="Separate canonical name" />
        </label>

        <h3>Merge into this identity</h3>
        <div class="row">
          <input v-model="mergeTarget" type="number" min="1" placeholder="Other entity id" />
          <button :disabled="busy" @click="merge">Merge</button>
        </div>
        <p class="meta">
          Merging folds the other identity's aliases and mentions into this one. Splitting reverses a
          wrong guess without touching any stored message.
        </p>

        <h3>Activity by year</h3>
        <ul class="activity">
          <li v-for="bucket in activity" :key="bucket.bucket">
            <span>{{ bucket.bucket }}</span>
            <span class="bar" :style="{ width: `${Math.min(100, bucket.count * 6)}%` }" />
            <span class="meta">{{ bucket.count }}</span>
          </li>
          <li v-if="!activity.length" class="meta">No dated mentions.</li>
        </ul>

        <h3>Top correspondents</h3>
        <ul class="aliases">
          <li v-for="person in correspondents" :key="person.name">
            <span class="value">{{ person.name }}</span>
            <span class="meta">{{ person.count }}</span>
          </li>
          <li v-if="!correspondents.length" class="meta">No co-occurring correspondents yet.</li>
        </ul>

        <h3>Cross-source timeline</h3>
        <ul class="aliases">
          <li v-for="entry in timeline" :key="`${entry.source_type}:${entry.record_id}:${entry.role}`">
            <span class="badge">{{ entry.source_type }}</span>
            <span class="meta">{{ entry.role }}</span>
            <code>{{ entry.record_id }}</code>
          </li>
          <li v-if="!timeline.length" class="meta">No mentions recorded.</li>
        </ul>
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
.list,
.aliases,
.activity {
  list-style: none;
  padding: 0;
  margin: 0 0 1rem;
}
.aliases li,
.activity li {
  display: flex;
  gap: 0.5rem;
  align-items: center;
  padding: 0.3rem 0;
  border-bottom: 1px solid var(--line, #ececf0);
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
.value {
  font-weight: 600;
}
.badge,
.confidence {
  font-size: 0.7rem;
  text-transform: uppercase;
  letter-spacing: 0.04em;
  border: 1px solid var(--line, #d8d8dc);
  border-radius: 0.25rem;
  padding: 0.05rem 0.35rem;
}
.confidence.verified {
  border-color: #1f7a3d;
  color: #1f7a3d;
}
.confidence.heuristic {
  border-color: #a8461f;
  color: #a8461f;
}
.bar {
  display: inline-block;
  height: 0.5rem;
  background: var(--accent, #0a58ca);
  border-radius: 0.25rem;
  min-width: 0.3rem;
}
.notice {
  font-weight: 600;
}
</style>
