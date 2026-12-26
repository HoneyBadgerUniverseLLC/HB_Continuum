<script setup lang="ts">
import { ref } from "vue";
import { invoke } from "@tauri-apps/api/core";
import { open } from "@tauri-apps/plugin-dialog";
import { useEngineJob } from "../composables/useEngineJob";

const props = defineProps<{ onError: (message: string) => void; onChanged: () => void }>();

const profiles = ref<Record<string, any>>({});
const status = ref<Record<string, any>>({});
const notice = ref("");
const sentinel = ref<{ enabled: boolean; path: string | null; state: Record<string, any> }>({ enabled: false, path: null, state: {} });
const sentinelPath = ref("");
const sentinelPreview = ref<{ records: number; bytes: number; format: string } | null>(null);
const sentinelMessage = ref("");
const sentinelBusy = ref(false);
const jobState = ref("");
const { busy, progress, start } = useEngineJob();
const draft = ref({
  name: "",
  host: "",
  user: "",
  folders: "INBOX",
  mode: "Interval",
  time: "30",
  enabled: false,
});

async function refresh() {
  try {
    const response = (await invoke("schedule_status")) as {
      profiles: Record<string, any>;
      status: Record<string, any>;
    };
    profiles.value = response.profiles;
    status.value = response.status;
  } catch (e) {
    props.onError(String(e));
  }
}

async function saveProfile() {
  notice.value = "";
  const interval = draft.value.mode === "Interval";
  try {
    await invoke("schedule_profile_save", {
      name: draft.value.name.trim(),
      host: draft.value.host.trim(),
      user: draft.value.user.trim(),
      folders: draft.value.folders.split(";").map((f) => f.trim()).filter(Boolean),
      minutes: interval ? Number(draft.value.time) : null,
      daily: interval ? null : draft.value.time,
      enabled: draft.value.enabled,
    });
    notice.value = `Profile “${draft.value.name}” saved.`;
    await refresh();
    props.onChanged();
  } catch (e) {
    props.onError(String(e));
  }
}

async function toggle(name: string, enabled: boolean) {
  notice.value = "";
  try {
    await invoke("schedule_profile_enabled", { name, enabled: !enabled });
    await refresh();
  } catch (e) {
    props.onError(String(e));
  }
}

function authGuidance(host: string): string {
  switch (host.toLowerCase()) {
    case "imap.gmail.com":
      return "Google: prefer browser OAuth. Select your own Google Cloud Desktop OAuth client JSON. App passwords are an alternative only if account policy allows.";
    case "imap.purelymail.com":
      return "Purelymail: use the primary mailbox address and an IMAP-scoped app password when using two-factor authentication.";
    case "imap.mail.me.com":
      return "iCloud: use an Apple app-specific password; verify the primary iCloud Mail username.";
    default:
      return "Use your provider's IMAP credential. Configure it in the OS credential store with the local CLI; do not share it here.";
  }
}

async function signInGoogle(name: string) {
  notice.value = "";
  try {
    const path = await open({ multiple: false, filters: [{ name: "Google Desktop OAuth client", extensions: ["json"] }] });
    if (typeof path !== "string") return;
    const outcome = await start("schedule_oauth", { name, clientFile: path });
    if (outcome.event === "job_error") {
      props.onError(String(outcome.message || "Authorization failed"));
      return;
    }
    notice.value = "Google authorization stored securely. Run now to verify the mailbox, then enable synchronization.";
    await refresh();
    props.onChanged();
  } catch (e) {
    props.onError(String(e));
  }
}

async function runNow(name: string) {
  notice.value = "";
  jobState.value = "";
  try {
    const outcome = await start("schedule_run", { name });
    if (outcome.event === "job_error") {
      props.onError(String(outcome.message || "Sync failed"));
      return;
    }
    // The job result is the per-profile status map; report the profile that
    // was actually requested rather than the first profile in the list.
    const result = outcome.result ?? {};
    const entry = result[name];
    jobState.value = entry && entry.status
      ? `${name}: ${entry.status}`
      : `${name}: finished`;
    await refresh();
    props.onChanged();
  } catch (e) {
    props.onError(String(e));
  }
}

async function refreshSentinel() {
  try {
    sentinel.value = await invoke("sentinel_status");
  } catch (e) {
    props.onError(String(e));
  }
}
async function chooseSentinel() {
  sentinelPreview.value = null;
  sentinelMessage.value = "";
  try {
    const selected = await open({ multiple: false, filters: [{ name: "Sentinel export", extensions: ["md", "json"] }] });
    if (typeof selected !== "string") return;
    sentinelPath.value = selected;
    sentinelPreview.value = await invoke("sentinel_preview", { path: selected });
  } catch (e) {
    props.onError(String(e));
  }
}
async function configureSentinel(enabled: boolean) {
  sentinelBusy.value = true;
  try {
    sentinel.value = await invoke("sentinel_configure", { path: enabled ? sentinelPath.value : null, enabled });
    sentinelMessage.value = enabled ? "Automatic import enabled for the selected export. Requires the OS scheduler and encrypted scheduled unlock." : "Automatic import disabled.";
  } catch (e) {
    props.onError(String(e));
  } finally {
    sentinelBusy.value = false;
  }
}
async function importSentinel() {
  sentinelMessage.value = "";
  try {
    const result = await start("sentinel_import", { path: sentinelPath.value });
    if (result.event === "job_error") {
      props.onError(String(result.message || "Sentinel import failed"));
      return;
    }
    const data = result.result ?? {};
    sentinelMessage.value = data.status === "ok" ? `Indexed ${data.indexed} new records; ${data.duplicates} already present. Preserved export verified.` : String(data.status || "Import incomplete");
    await refreshSentinel();
    props.onChanged();
  } catch (e) {
    props.onError(String(e));
  }
}
refresh();
refreshSentinel();
</script>

<template>
  <section>
    <h2>Synchronization</h2>
    <p class="meta">
      Read-only IMAP retrieval. Passwords are never stored in profiles or transferred through this interface;
      the engine resolves credentials from the operating system credential store when a sync runs.
      Google browser authorization uses an OS-stored refresh token, never a saved mailbox password.
    </p>
    <p class="warn">
      Background scheduling uses launchd and Keychain on macOS, systemd and SecretService on Linux,
      and Task Scheduler and Credential Manager on Windows. macOS Apple Silicon is the qualified
      desktop target; the other scheduler paths are exercised by CI but are not packaged-desktop
      qualified. Manual ad-hoc sync with a typed password remains a CLI operation
      (<code>dispatch sync</code>).
    </p>
    <p v-if="notice" class="notice">{{ notice }}</p>
    <p v-if="busy" class="meta job-progress" aria-live="polite">{{ progress || "Working…" }}</p>
    <p v-if="jobState" class="meta">{{ jobState }}</p>

    <h3>HB Sentinel</h3>
    <p class="meta">Preserve a completed intelligence report or verified research package inside an encrypted archive. The original export stays untouched. Automatic intake checks the selected file on the regular OS scheduler, no more than every five minutes.</p>
    <p v-if="sentinel.enabled" class="meta">Enabled: {{ sentinel.path }} · {{ sentinel.state.status || "not run" }}</p>
    <div class="row">
      <button :disabled="busy || sentinelBusy" @click="chooseSentinel">Choose Sentinel export</button>
      <span v-if="sentinelPath" class="meta">{{ sentinelPath }}</span>
      <span v-if="sentinelPreview" class="meta">{{ sentinelPreview.records }} records · {{ sentinelPreview.format }}</span>
      <button v-if="sentinelPreview" :disabled="busy || sentinelBusy" @click="importSentinel">Import now</button>
      <button v-if="sentinelPreview" :disabled="busy || sentinelBusy" @click="configureSentinel(true)">Enable automatic import</button>
      <button v-if="sentinel.enabled" :disabled="busy || sentinelBusy" @click="configureSentinel(false)">Disable</button>
      <button :disabled="busy || sentinelBusy" @click="refreshSentinel">Refresh status</button>
    </div>
    <p v-if="sentinelMessage" class="notice" aria-live="polite">{{ sentinelMessage }}</p>

    <h3>Profiles</h3>
    <ul class="plain">
      <li v-for="(profile, name) in profiles" :key="name">
        <strong>{{ name }}</strong>
        <span class="meta">{{ profile.user }} @ {{ profile.host }} · {{ profile.folders.join(", ") }}</span>
        <span class="meta">{{ profile.minutes ? "every " + profile.minutes + " min" : "daily " + profile.daily }}</span>
        <span class="meta">{{ (status[name] && status[name].status) || "not run" }}</span>
        <button @click="toggle(String(name), !!profile.enabled)" :disabled="busy">
          {{ profile.enabled ? "Disable" : "Enable" }}
        </button>
        <button @click="runNow(String(name))" :disabled="busy">Run now</button>
        <button v-if="profile.host.toLowerCase() === 'imap.gmail.com'" @click="signInGoogle(String(name))" :disabled="busy || profile.enabled">Sign in with Google</button>
        <p class="meta">{{ profile.auth_method === 'google_oauth' ? 'Google OAuth configured. ' : '' }}{{ authGuidance(profile.host) }}<span v-if="profile.host.toLowerCase() === 'imap.gmail.com' && profile.enabled"> Pause the profile to authorize again.</span></p>
        <p v-if="status[name]?.auth_hint" class="warn">{{ status[name].auth_hint }}</p>
      </li>
    </ul>

    <h3>Add or update a profile</h3>
    <div class="row">
      <input v-model="draft.name" placeholder="Profile name" />
      <input v-model="draft.host" placeholder="IMAP host" />
      <input v-model="draft.user" placeholder="Username" />
    </div>
    <div class="row">
      <input v-model="draft.folders" placeholder="Folders (semicolon separated)" />
      <select v-model="draft.mode">
        <option>Interval</option>
        <option>Daily</option>
      </select>
      <input v-model="draft.time" placeholder="minutes or HH:MM" class="narrow" />
      <label class="inline"><input type="checkbox" v-model="draft.enabled" /> Enabled</label>
      <button @click="saveProfile">Save profile</button>
    </div>
  </section>
</template>

<style scoped>
.row {
  display: flex;
  gap: 8px;
  margin-bottom: 10px;
  align-items: center;
  flex-wrap: wrap;
}
input {
  padding: 6px;
  font-size: 13px;
  flex: 1;
  min-width: 130px;
}
.narrow {
  flex: 0 0 130px;
  min-width: 130px;
}
select {
  padding: 6px;
}
button {
  padding: 6px 14px;
  margin-left: 6px;
}
.plain {
  list-style: none;
  padding: 0;
}
.plain li {
  padding: 6px 0;
  border-bottom: 1px solid var(--hb-border);
  font-size: 13px;
}
.meta {
  color: var(--hb-text-secondary);
  font-size: 12px;
  margin-left: 8px;
}
.warn {
  background: var(--hb-panel-alt);
  border-left: 3px solid var(--hb-warning);
  padding: 8px 12px;
  font-size: 13px;
  color: var(--hb-warning-text);
}
.notice {
  color: var(--hb-success-text);
}
.job-progress {
  font-variant-numeric: tabular-nums;
}
.inline {
  display: flex;
  align-items: center;
  gap: 4px;
  font-size: 13px;
}
.inline input {
  flex: 0 0 auto;
  min-width: 0;
}
</style>
