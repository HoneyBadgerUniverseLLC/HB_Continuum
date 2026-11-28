<script setup lang="ts">
import { onMounted, ref } from "vue";
import { invoke } from "@tauri-apps/api/core";

const props = defineProps<{
  sourceType: "email" | "facebook" | "document" | "journal";
  recordId: string;
  quote?: string;
  compact?: boolean;
}>();

interface DossierSummary {
  id: number;
  name: string;
  workspace: string;
  item_count: number;
}

const dossiers = ref<DossierSummary[]>([]);
const selected = ref<number | null>(null);
const status = ref("");
const busy = ref(false);

async function load() {
  try {
    const response = (await invoke("dossier", { params: { action: "list" } })) as {
      dossiers: DossierSummary[];
    };
    dossiers.value = response.dossiers;
    if (selected.value === null && dossiers.value.length) {
      selected.value = dossiers.value[0].id;
    }
  } catch (e) {
    status.value = String(e);
  }
}

async function pin() {
  if (selected.value === null) {
    status.value = "Create a dossier first, in the Dossiers tab.";
    return;
  }
  busy.value = true;
  status.value = "";
  try {
    await invoke("dossier", {
      params: {
        action: "add",
        dossier_id: selected.value,
        source_type: props.sourceType,
        record_id: props.recordId,
        quote: props.quote ?? "",
      },
    });
    const name = dossiers.value.find((entry) => entry.id === selected.value)?.name ?? "dossier";
    status.value = `Pinned to ${name}.`;
    await load();
  } catch (e) {
    status.value = String(e);
  } finally {
    busy.value = false;
  }
}

onMounted(() => {
  void load();
});
</script>

<template>
  <span :class="['pin', { compact }]">
    <select v-model="selected" :disabled="busy || !dossiers.length" aria-label="Dossier">
      <option v-if="!dossiers.length" :value="null">No dossiers</option>
      <option v-for="entry in dossiers" :key="entry.id" :value="entry.id">
        {{ entry.name }}
      </option>
    </select>
    <button type="button" :disabled="busy || !recordId" @click="pin">Pin to dossier</button>
    <span v-if="status" class="status">{{ status }}</span>
  </span>
</template>

<style scoped>
.pin {
  display: inline-flex;
  gap: 0.4rem;
  align-items: center;
  flex-wrap: wrap;
}
.pin select {
  max-width: 12rem;
}
.status {
  font-size: 0.8rem;
  color: var(--muted, #5c5c66);
}
</style>
