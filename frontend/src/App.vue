<script setup lang="ts">
import { onMounted, onUnmounted, ref, watch } from "vue";
import { invoke } from "@tauri-apps/api/core";
import { open } from "@tauri-apps/plugin-dialog";
import OverviewView from "./components/OverviewView.vue";
import ArchiveManagerView from "./components/ArchiveManagerView.vue";
import MigrationView from "./components/MigrationView.vue";
import SearchView from "./components/SearchView.vue";
import AdvancedSearchView from "./components/AdvancedSearchView.vue";
import ImportView from "./components/ImportView.vue";
import SourcesView from "./components/SourcesView.vue";
import CollectionsView from "./components/CollectionsView.vue";
import DossiersView from "./components/DossiersView.vue";
import EntitiesView from "./components/EntitiesView.vue";
import OnboardingWizard from "./components/OnboardingWizard.vue";
import JournalView from "./components/JournalView.vue";
import ReportsView from "./components/ReportsView.vue";
import ResearchView from "./components/ResearchView.vue";
import SyncView from "./components/SyncView.vue";
import PreferencesView from "./components/PreferencesView.vue";
import HealthView from "./components/HealthView.vue";
import BackupView from "./components/BackupView.vue";
import TimelineView from "./components/TimelineView.vue";
import RelationshipsView from "./components/RelationshipsView.vue";
import IntelligenceView from "./components/IntelligenceView.vue";
import { useEngineJob } from "./composables/useEngineJob";

interface Stats {
  archive: { messages: number; origins: number };
  catalog: { files: number; records: number };
}

interface EncryptionStatus {
  encrypted: boolean;
  unlocked: boolean;
  auto_lock?: {
    enabled: boolean;
    idle_limit_seconds: number;
    seconds_remaining: number | null;
  };
}

const tabs = [
  "Overview",
  "Archive",
  "Migrate",
  "Intelligence",
  "Timeline",
  "Relationships",
  "Search",
  "Advanced",
  "Sources",
  "Import",
  "Research",
  "Collections",
  "Dossiers",
  "Entities",
  "Journal",
  "Reports",
  "Sync",
  "Health",
  "Backup",
  "Preferences",
] as const;
const tab = ref<(typeof tabs)[number]>("Overview");
const { busy: jobBusy, progress: jobProgress, start: startJob, clearSensitiveState } = useEngineJob();
const tabHelp: Record<(typeof tabs)[number], string> = {
  Overview: "Archive summary and coverage",
  Archive: "Archive location, encryption, storage and integrity",
  Migrate: "Combine several archives into a new one",
  Intelligence: "Ask questions and inspect cited evidence",
  Timeline: "Browse records in date order",
  Relationships: "Thread co-participation",
  Search: "Search email, Facebook and documents",
  Advanced: "Build an explicit boolean query",
  Sources: "Coverage and removal of imported sources",
  Import: "Import EML, Facebook exports and documents",
  Research: "Saved searches, rules and reports",
  Collections: "Named evidence collections",
  Dossiers: "Structured dossiers and evidence binders",
  Entities: "Cross-source identities, aliases and activity",
  Journal: "Your retrospective notes",
  Reports: "Archive consistency reports",
  Sync: "Scheduled mailbox synchronization",
  Health: "Local consistency checks and repair",
  Backup: "Verified snapshots and restoration",
  Preferences: "Archive-specific settings",
};

const archive = ref("~/.hb-dispatch");
let archiveGeneration = 0;
const stats = ref<Stats | null>(null);
const error = ref("");
const verifyResult = ref<{ checked: number; bad: string[] } | null>(null);
const encryption = ref<EncryptionStatus>({ encrypted: false, unlocked: false });
interface KeychainStatus {
  available: boolean;
  stored: boolean;
  service: string;
}
const keychain = ref<KeychainStatus>({ available: false, stored: false, service: "" });
const rememberOnUnlock = ref(false);
const password = ref("");
const unlocking = ref(false);
const working = ref(false);
const archiveExists = ref<boolean | null>(null);
/** True once encryption_status has answered; false while it is unknown or failed. */
const encryptionKnown = ref(false);
watch(() => archiveExists.value === true && encryptionKnown.value &&
  (!encryption.value.encrypted || encryption.value.unlocked), (open) => {
  if (!open) clearSensitiveState();
}, { flush: "sync" });
/** First launch shows the guided setup; Settings can reopen it. */
const showWizard = ref(true);
const boundaryAck = ref(false);

const boundaryAckBusy = ref(false);
const boundaryAckError = ref("");

async function acknowledgeBoundary() {
  if (boundaryAckBusy.value || boundaryAck.value) return;
  boundaryAckBusy.value = true;
  boundaryAckError.value = "";
  try {
    await invoke("acknowledge_boundary_notice");
    boundaryAck.value = true;
  } catch (e) {
    boundaryAckError.value = String(e);
  } finally {
    boundaryAckBusy.value = false;
  }
}

async function refreshStats() {
  const generation = archiveGeneration;
  try {
    const next = (await invoke("stats")) as Stats;
    if (generation !== archiveGeneration || !encryptionKnown.value ||
        (encryption.value.encrypted && !encryption.value.unlocked)) return;
    stats.value = next;
  } catch (e) {
    if (generation === archiveGeneration) error.value = String(e);
  }
}

async function refreshEncryption() {
  const generation = archiveGeneration;
  try {
    const next = (await invoke("encryption_status")) as EncryptionStatus;
    if (generation !== archiveGeneration) return;
    encryption.value = next;
    encryptionKnown.value = true;
    if (encryption.value.encrypted && !encryption.value.unlocked) {
      stats.value = null;
    }
    await refreshKeychain();
    if (generation !== archiveGeneration) return;
    if (encryption.value.encrypted && encryption.value.unlocked) startCountdown();
    else stopCountdown();
  } catch (e) {
    if (generation !== archiveGeneration) return;
    encryptionKnown.value = false;
    stats.value = null;
    verifyResult.value = null;
    stopCountdown();
    error.value = String(e);
  }
}

async function refreshKeychain() {
  const generation = archiveGeneration;
  try {
    const next = (await invoke("encryption_keychain_status")) as KeychainStatus;
    if (generation === archiveGeneration) keychain.value = next;
  } catch {
    if (generation === archiveGeneration) keychain.value = { available: false, stored: false, service: "" };
  }
}

async function refreshArchive() {
  error.value = "";
  const generation = archiveGeneration;
  try {
    const status = (await invoke("archive_status")) as { exists: boolean; path: string; boundary_acknowledged?: boolean };
    if (generation !== archiveGeneration) return;
    boundaryAck.value = status.boundary_acknowledged === true;
    boundaryAckError.value = "";
    archive.value = status.path;
    archiveExists.value = Boolean(status.exists);
    if (!status.exists) {
      stats.value = null;
      verifyResult.value = null;
      encryption.value = { encrypted: false, unlocked: false };
      encryptionKnown.value = true;
      stopCountdown();
      return;
    }
    // Do not assume unencrypted while the real status is still unknown: a
    // failed refresh must leave the workspace closed rather than briefly
    // showing content as if the archive were not encrypted.
    encryptionKnown.value = false;
    await refreshEncryption();
    if (generation !== archiveGeneration) return;
    if (encryptionKnown.value && (!encryption.value.encrypted || encryption.value.unlocked)) {
      await refreshStats();
    }
  } catch (e) {
    if (generation !== archiveGeneration) return;
    archiveExists.value = null;
    encryptionKnown.value = false;
    error.value = String(e);
  }
}

async function retryArchive() {
  if (working.value || jobBusy.value || unlocking.value || boundaryAckBusy.value) return;
  working.value = true;
  try {
    await refreshArchive();
  } finally {
    working.value = false;
  }
}

async function applyArchive() {
  if (working.value || jobBusy.value || boundaryAckBusy.value || unlocking.value) {
    error.value = "Finish the current operation before switching archives.";
    return;
  }
  if (!archive.value.trim()) {
    error.value = "Enter an archive folder or choose one.";
    return;
  }
  error.value = "";
  clearSensitiveState();
  archiveGeneration += 1;
  boundaryAck.value = false;
  boundaryAckError.value = "";
  verifyResult.value = null;
  stats.value = null;
  password.value = "";
  rememberOnUnlock.value = false;
  encryption.value = { encrypted: false, unlocked: false };
  encryptionKnown.value = false;
  stopCountdown();
  archiveExists.value = null;
  working.value = true;
  try {
    await invoke("set_archive", { path: archive.value.trim() });
    await refreshArchive();
  } catch (e) {
    archiveExists.value = null;
    error.value = String(e);
  } finally {
    working.value = false;
  }
}

async function chooseArchiveFolder() {
  if (working.value || jobBusy.value || boundaryAckBusy.value || unlocking.value) return;
  error.value = "";
  try {
    const selected = await open({
      directory: true,
      multiple: false,
      title: "Choose an HB Continuum archive folder",
    });
    if (!selected || Array.isArray(selected)) return;
    archive.value = selected;
    await applyArchive();
  } catch (e) {
    error.value = String(e);
  }
}

async function finishWizard() {
  showWizard.value = false;
  await refreshArchive();
}

async function createArchive() {
  if (working.value || jobBusy.value || boundaryAckBusy.value || unlocking.value) return;
  if (!archive.value.trim()) {
    error.value = "Choose a folder for the new archive first.";
    return;
  }
  error.value = "";
  stats.value = null;
  archiveExists.value = null;
  working.value = true;
  try {
    await invoke("create_archive", { path: archive.value.trim() });
    await invoke("set_archive", { path: archive.value.trim() });
    await refreshArchive();
  } catch (e) {
    archiveExists.value = null;
    error.value = String(e);
  } finally {
    working.value = false;
  }
}

async function unlockArchive() {
  if (!password.value || unlocking.value || working.value) return;
  unlocking.value = true;
  error.value = "";
  try {
    encryption.value = (await invoke("encryption_unlock", {
      password: password.value,
    })) as EncryptionStatus;
    encryptionKnown.value = true;
    let keychainError = "";
    if (rememberOnUnlock.value && keychain.value.available) {
      // Consent here is the checkbox the user just ticked; the engine refuses
      // to store a password without it.
      try {
        keychain.value = (await invoke("encryption_keychain_remember", {
          password: password.value,
          consent: true,
        })) as KeychainStatus;
      } catch (e) {
        keychainError = "Password not saved: " + String(e);
      }
    }
    startCountdown();
    await refreshStats();
    if (keychainError) error.value = keychainError;
  } catch (e) {
    password.value = "";
    error.value = String(e);
  } finally {
    password.value = "";
    rememberOnUnlock.value = false;
    unlocking.value = false;
  }
}

async function unlockFromKeychain() {
  if (unlocking.value || working.value) return;
  unlocking.value = true;
  error.value = "";
  try {
    encryption.value = (await invoke("encryption_unlock", {
      useKeychain: true,
    })) as EncryptionStatus;
    encryptionKnown.value = true;
    startCountdown();
    await refreshStats();
  } catch (e) {
    error.value = String(e);
    await refreshKeychain();
  } finally {
    unlocking.value = false;
  }
}

async function forgetKeychainPassword() {
  error.value = "";
  try {
    keychain.value = (await invoke("encryption_keychain_forget")) as KeychainStatus;
  } catch (e) {
    error.value = String(e);
  }
}

/**
 * Idle lock countdown. Polling `encryption_status` is passive on the engine
 * side, so refreshing it cannot keep an idle archive open; the engine still
 * enforces the lock before every non-passive request.
 */
const lockCountdown = ref("");
let countdownTimer: number | undefined;
let countdownTick = 0;

function updateCountdown() {
  const autoLock = encryption.value.auto_lock;
  if (!encryption.value.encrypted || !encryption.value.unlocked || !autoLock?.enabled
      || autoLock.seconds_remaining === null) {
    lockCountdown.value = "";
    return;
  }
  const total = Math.max(0, autoLock.seconds_remaining);
  const minutes = Math.floor(total / 60);
  const seconds = total % 60;
  lockCountdown.value = `Locks after ${minutes}:${String(seconds).padStart(2, "0")} idle`;
}

let encryptionPollPending = false;
let encryptionGeneration = 0;
async function syncEncryption() {
  if (encryptionPollPending || working.value || unlocking.value) return;
  encryptionPollPending = true;
  const generation = encryptionGeneration;
  try {
    const status = (await invoke("encryption_status")) as EncryptionStatus;
    if (generation !== encryptionGeneration) return;
    encryption.value = status;
    encryptionKnown.value = true;
    if (status.encrypted && status.unlocked) {
      updateCountdown();
      return;
    }
    stopCountdown();
    if (status.encrypted) {
      stats.value = null;
      verifyResult.value = null;
    }
  } catch (e) {
    if (generation !== encryptionGeneration) return;
    encryptionKnown.value = false;
    stats.value = null;
    verifyResult.value = null;
    error.value = "Could not confirm archive encryption status: " + String(e);
    stopCountdown();
  } finally {
    encryptionPollPending = false;
  }
}

function startCountdown() {
  stopCountdown();
  updateCountdown();
  countdownTick = 0;
  countdownTimer = window.setInterval(() => {
    countdownTick += 1;
    const autoLock = encryption.value.auto_lock;
    if (!autoLock?.enabled || autoLock.seconds_remaining === null) {
      void syncEncryption();
      return;
    }
    // Re-sync with the engine every five ticks: the engine owns the idle
    // clock, and any activity elsewhere refreshes its remaining seconds.
    if (countdownTick % 5 === 0) {
      void syncEncryption();
      return;
    }
    autoLock.seconds_remaining = Math.max(0, autoLock.seconds_remaining - 1);
    updateCountdown();
    if (autoLock.seconds_remaining === 0) void syncEncryption();
  }, 1000);
}

function stopCountdown() {
  encryptionGeneration += 1;
  if (countdownTimer !== undefined) {
    window.clearInterval(countdownTimer);
    countdownTimer = undefined;
  }
  lockCountdown.value = "";
}

async function lockArchive() {
  if (working.value || jobBusy.value || unlocking.value) return;
  working.value = true;
  stopCountdown();
  error.value = "";
  password.value = "";
  try {
    encryption.value = (await invoke("encryption_lock")) as EncryptionStatus;
    stopCountdown();
    stats.value = null;
    verifyResult.value = null;
  } catch (e) {
    error.value = String(e);
    await refreshEncryption();
  } finally {
    working.value = false;
  }
}

async function runVerify() {
  if (working.value || jobBusy.value || !encryptionKnown.value) return;
  error.value = "";
  verifyResult.value = null;
  try {
    const outcome = await startJob("verify_job");
    if (outcome.event === "job_error") throw new Error(outcome.message || "Verification failed");
    verifyResult.value = outcome.result as { checked: number; bad: string[] };
  } catch (e) {
    error.value = String(e);
  }
}

function reportError(message: string) {
  error.value = message;
}

function selectTab(name: (typeof tabs)[number]) {
  tab.value = name;
  error.value = "";
}

function openArchiveFromChild(path: string) {
  archive.value = path;
  void applyArchive();
}

function handleShortcut(event: KeyboardEvent) {
  if (!(event.metaKey || event.ctrlKey) || event.altKey) return;
  if (event.key.toLowerCase() !== "f") return;
  if (archiveExists.value !== true || !encryptionKnown.value || (encryption.value.encrypted && !encryption.value.unlocked)) return;
  event.preventDefault();
  selectTab("Search");
}

onMounted(() => {
  void retryArchive();
  window.addEventListener("keydown", handleShortcut);
});
onUnmounted(() => {
  window.removeEventListener("keydown", handleShortcut);
  stopCountdown();
});
</script>

<template>
  <div class="shell">
    <header class="app-header">
      <div class="brand">
        <h1>HB Continuum</h1>
        <span class="tagline">Personal historical research workstation</span>
      </div>
      <div class="archive-bar">
        <label class="grow">
          Archive
          <input
            v-model="archive"
            placeholder="~/.hb-dispatch"
            spellcheck="false"
            :disabled="working || jobBusy || boundaryAckBusy || unlocking"
            @keyup.enter="applyArchive"
          />
        </label>
        <button :disabled="working || jobBusy || boundaryAckBusy || unlocking" @click="applyArchive">
          {{ working ? "Working…" : "Open" }}
        </button>
        <button :disabled="working || jobBusy || boundaryAckBusy || unlocking" @click="chooseArchiveFolder">Open folder…</button>
        <button
          :disabled="working || jobBusy || !archiveExists || !encryptionKnown || (encryption.encrypted && !encryption.unlocked)"
          @click="runVerify"
        >
          Verify integrity
        </button>
        <button v-if="encryption.encrypted && encryption.unlocked" :disabled="working || jobBusy || unlocking" @click="lockArchive">
          Lock
        </button>
        <button
          v-if="encryption.encrypted && encryption.unlocked && keychain.stored"
          @click="forgetKeychainPassword"
          title="Remove the password this archive remembers in the OS credential store"
        >
          Forget saved password
        </button>
      </div>
    </header>

    <section v-if="archiveExists && !boundaryAck" class="boundary-notice" aria-live="polite">
      <div>
        <strong>What encryption covers.</strong>
        An encrypted archive protects <code>archive.sqlite3</code>,
        <code>research.sqlite3</code> and <code>catalog.sqlite3</code>, the managed
        object store, and the preserved copy of every message. Preferences,
        exports, logs and any file you left in Reference mode stay outside that
        boundary and remain readable on disk. Use FileVault, BitLocker or an
        encrypted container for the archive folder as well.
      </div>
      <div>
        <button class="secondary" :disabled="boundaryAckBusy" @click="acknowledgeBoundary">
          {{ boundaryAckBusy ? "Recording…" : "Understood" }}
        </button>
        <p v-if="boundaryAckError" class="error" role="alert">
          Could not record acknowledgement: {{ boundaryAckError }}
        </p>
      </div>
    </section>

    <section
      v-if="archiveExists === null || (archiveExists === true && !encryptionKnown)"
      class="center-state"
      aria-live="polite"
    >
      <h2>{{ error ? "Could not open the archive" : "Opening archive…" }}</h2>
      <p class="meta">
        {{ error || "Checking the selected archive folder." }}
      </p>
      <div v-if="error" class="row">
        <button :disabled="working" @click="retryArchive">Try again</button>
        <button :disabled="working || jobBusy || boundaryAckBusy || unlocking" @click="chooseArchiveFolder">Choose another folder…</button>
      </div>
    </section>

    <section v-else-if="encryption.encrypted && !encryption.unlocked" class="unlock-panel">
      <h2>Encrypted archive locked</h2>
      <p class="meta">
        Enter the archive password. It is used only in memory to unlock this session and is
        never saved to preferences, logs or command-line arguments.
      </p>
      <p v-if="error" class="error" role="alert">{{ error }}</p>
      <div class="row">
        <input
          v-model="password"
          type="password"
          autocomplete="current-password"
          autofocus
          placeholder="Archive password"
          @keyup.enter="unlockArchive"
        />
        <button :disabled="unlocking || !password" @click="unlockArchive">
          {{ unlocking ? "Unlocking…" : "Unlock" }}
        </button>
      </div>
      <div v-if="keychain.available" class="keychain">
        <label v-if="!keychain.stored" class="checkbox">
          <input v-model="rememberOnUnlock" type="checkbox" />
          Remember this password in the operating system's credential store
        </label>
        <template v-else>
          <div class="row">
            <button :disabled="unlocking" @click="unlockFromKeychain">
              {{ unlocking ? "Unlocking…" : "Unlock with the saved password" }}
            </button>
            <button :disabled="unlocking" @click="forgetKeychainPassword">
              Forget the saved password
            </button>
          </div>
          <p class="meta">
            A saved password means this archive opens without anyone typing it, for as long as
            you stay logged in to this computer. <strong>Forget the saved password</strong>
            before anyone else uses this account.
          </p>
        </template>
      </div>
    </section>

    <section v-else-if="archiveExists === false" class="center-state">
      <OnboardingWizard
        v-if="showWizard"
        :on-error="reportError"
        :on-done="finishWizard"
      />
      <template v-else>
        <h2>No archive at this location</h2>
        <p class="meta">
          HB Continuum keeps each archive in its own folder. Choose an existing archive or
          create a new one here. Nothing is downloaded or uploaded.
        </p>
        <p class="path"><code>{{ archive }}</code></p>
        <p v-if="error" class="error" role="alert">{{ error }}</p>
        <div class="row">
          <button :disabled="working" @click="showWizard = true">Set up with the wizard</button>
          <button :disabled="working" @click="createArchive">
            {{ working ? "Creating…" : "Create archive here" }}
          </button>
          <button :disabled="working || jobBusy || boundaryAckBusy || unlocking" @click="chooseArchiveFolder">Choose another folder…</button>
        </div>
        <p class="meta">
          The wizard offers SQLCipher encryption, a readiness check and a first import.
          Creating a standard archive here uses plain SQLite files protected by your
          operating system's disk encryption.
        </p>
      </template>
    </section>

    <div v-else class="body">
      <nav class="nav" aria-label="Workspaces">
        <button
          v-for="name in tabs"
          :key="name"
          type="button"
          :class="['nav-item', { active: tab === name }]"
          :aria-current="tab === name ? 'page' : undefined"
          :title="tabHelp[name]"
          @click="selectTab(name)"
        >
          {{ name }}
        </button>
      </nav>

      <main class="workspace" :aria-label="tab">
        <p v-if="error" class="error" role="alert">{{ error }}</p>
        <OverviewView v-if="tab === 'Overview'" :on-error="reportError" :on-changed="refreshStats" />
        <ArchiveManagerView v-else-if="tab === 'Archive'" :on-error="reportError" :on-changed="refreshStats" />
        <MigrationView v-else-if="tab === 'Migrate'" :on-error="reportError" :on-changed="refreshStats" />
        <IntelligenceView v-else-if="tab === 'Intelligence'" :on-error="reportError" :on-changed="refreshStats" />
        <SearchView v-else-if="tab === 'Search'" :on-error="reportError" :on-changed="refreshStats" />
        <AdvancedSearchView v-else-if="tab === 'Advanced'" :on-error="reportError" :on-changed="refreshStats" />
        <TimelineView v-else-if="tab === 'Timeline'" :on-error="reportError" :on-changed="refreshStats" />
        <RelationshipsView v-else-if="tab === 'Relationships'" :on-error="reportError" :on-changed="refreshStats" />
        <SourcesView v-else-if="tab === 'Sources'" :on-error="reportError" :on-changed="refreshStats" />
        <ImportView v-else-if="tab === 'Import'" :on-error="reportError" :on-changed="refreshStats" />
        <ResearchView v-else-if="tab === 'Research'" :on-error="reportError" :on-changed="refreshStats" />
        <CollectionsView v-else-if="tab === 'Collections'" :on-error="reportError" :on-changed="refreshStats" />
        <DossiersView v-else-if="tab === 'Dossiers'" :on-error="reportError" :on-changed="refreshStats" />
        <EntitiesView v-else-if="tab === 'Entities'" :on-error="reportError" :on-changed="refreshStats" />
        <JournalView v-else-if="tab === 'Journal'" :on-error="reportError" :on-changed="refreshStats" />
        <ReportsView v-else-if="tab === 'Reports'" :on-error="reportError" :on-changed="refreshStats" />
        <SyncView v-else-if="tab === 'Sync'" :on-error="reportError" :on-changed="refreshStats" />
        <HealthView v-else-if="tab === 'Health'" :on-error="reportError" :on-changed="refreshStats" />
        <BackupView
          v-else-if="tab === 'Backup'"
          :on-error="reportError"
          :on-changed="refreshStats"
          :on-open-archive="openArchiveFromChild"
        />
        <PreferencesView v-else :on-error="reportError" :on-changed="refreshStats" />
      </main>
    </div>

    <footer class="statusbar">
      <span v-if="stats">
        {{ stats.archive.messages.toLocaleString() }} messages ·
        {{ stats.archive.origins.toLocaleString() }} mailbox origins ·
        {{ stats.catalog.records.toLocaleString() }} catalog records
      </span>
      <span v-else>No archive statistics yet.</span>
      <span v-if="jobBusy" class="status-job" aria-live="polite">{{ jobProgress }}</span>
      <span v-if="lockCountdown" class="status-warn">{{ lockCountdown }}</span>
      <span v-if="verifyResult" :class="verifyResult.bad.length ? 'status-error' : 'status-ok'">
        {{ verifyResult.checked }} checked · {{ verifyResult.bad.length }} failed
      </span>
    </footer>
  </div>
</template>

<style scoped>
.shell {
  display: flex;
  flex-direction: column;
  height: 100vh;
  background: var(--hb-app-bg);
}
.boundary-notice {
  display: flex;
  align-items: center;
  gap: 16px;
  justify-content: space-between;
  padding: 10px 16px;
  background: var(--hb-warning-bg, #fff6d6);
  color: var(--hb-warning-text, #4a3a00);
  border-bottom: 1px solid var(--hb-border-strong);
  font-size: 0.9rem;
  line-height: 1.4;
}
.keychain {
  margin-top: 12px;
  max-width: 62ch;
}
.keychain .checkbox {
  display: flex;
  gap: 8px;
  align-items: flex-start;
  font-size: 0.9rem;
  color: var(--hb-text);
}
.boundary-notice code {
  font-size: 0.85em;
}
.boundary-notice button {
  flex: 0 0 auto;
}
.app-header {
  display: flex;
  flex-wrap: wrap;
  align-items: flex-end;
  justify-content: space-between;
  gap: 12px;
  padding: 12px 16px;
  background: var(--hb-header);
  color: var(--hb-header-text);
  border-bottom: 1px solid var(--hb-border-strong);
}
.brand {
  display: flex;
  flex-direction: column;
}
h1 {
  font-size: 17px;
  font-weight: 600;
  margin: 0;
  letter-spacing: 0.01em;
}
.tagline {
  font-size: 11px;
  opacity: 0.85;
}
.archive-bar {
  display: flex;
  align-items: flex-end;
  gap: 8px;
  min-width: 360px;
  flex: 1;
  max-width: 620px;
}
.grow {
  flex: 1;
  display: flex;
  flex-direction: column;
  gap: 2px;
  font-size: 11px;
}
input {
  padding: 5px 7px;
  border: 1px solid var(--hb-border-strong);
  border-radius: var(--hb-radius);
  background: var(--hb-workspace);
  color: var(--hb-text);
  width: 100%;
}
button {
  padding: 5px 12px;
  border: 1px solid var(--hb-border-strong);
  border-radius: var(--hb-radius);
  background: var(--hb-toolbar);
  color: var(--hb-text);
  cursor: pointer;
}
button:hover:not(:disabled) {
  background: var(--hb-panel);
}
button:disabled {
  cursor: default;
  opacity: 0.6;
}
.unlock-panel {
  flex: 1;
  display: flex;
  flex-direction: column;
  justify-content: center;
  max-width: 560px;
  margin: 0 auto;
  padding: 24px;
  gap: 12px;
}
.unlock-panel h2 {
  margin: 0;
  font-size: 18px;
}
.unlock-panel .row {
  display: flex;
  gap: 8px;
}
.unlock-panel input {
  flex: 1;
  padding: 9px;
  font-size: 14px;
}
.center-state {
  flex: 1;
  display: flex;
  flex-direction: column;
  justify-content: center;
  max-width: 620px;
  margin: 0 auto;
  padding: 28px;
  gap: 12px;
}
.center-state h2 {
  margin: 0;
  font-size: 19px;
}
.center-state .row {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}
.path {
  margin: 0;
  padding: 8px 10px;
  background: var(--hb-panel-alt);
  border: 1px solid var(--hb-border);
  border-radius: var(--hb-radius);
  overflow-wrap: anywhere;
}
.body {
  flex: 1;
  display: flex;
  min-height: 0;
}
.nav {
  width: 168px;
  flex-shrink: 0;
  display: flex;
  flex-direction: column;
  gap: 1px;
  padding: 8px;
  background: var(--hb-panel);
  border-right: 1px solid var(--hb-border);
  overflow-y: auto;
}
.nav-item {
  border: 1px solid transparent;
  background: transparent;
  text-align: left;
  padding: 6px 9px;
  border-radius: var(--hb-radius);
}
.nav-item:hover {
  background: var(--hb-panel-alt);
}
.nav-item.active {
  background: var(--hb-workspace);
  border-color: var(--hb-border);
  color: var(--hb-info-text);
  font-weight: 600;
}
.workspace {
  flex: 1;
  min-width: 0;
  overflow: auto;
  padding: 16px 20px;
  background: var(--hb-workspace);
}
.error {
  color: var(--hb-error-text);
  background: var(--hb-panel);
  border: 1px solid var(--hb-error);
  border-radius: var(--hb-radius);
  padding: 6px 10px;
  margin: 0 0 12px;
}
.statusbar {
  display: flex;
  gap: 18px;
  justify-content: space-between;
  padding: 4px 12px;
  font-size: 11px;
  color: var(--hb-text-secondary);
  background: var(--hb-toolbar);
  border-top: 1px solid var(--hb-border);
}
.status-ok {
  color: var(--hb-success-text);
}
.status-error {
  color: var(--hb-error-text);
}
.status-warn {
  color: var(--hb-warning-text);
  font-weight: 600;
}
.status-job {
  color: var(--hb-accent, #0a58ca);
  font-weight: 600;
  font-variant-numeric: tabular-nums;
}
@media (max-width: 720px) {
  .body {
    flex-direction: column;
  }
  .nav {
    width: auto;
    flex-direction: row;
    flex-wrap: wrap;
    border-right: none;
    border-bottom: 1px solid var(--hb-border);
  }
  .archive-bar {
    min-width: 0;
  }
}
</style>
