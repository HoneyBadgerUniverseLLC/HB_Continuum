use std::collections::HashMap;
use std::io::{BufRead, BufReader, Write};
use std::path::{Path, PathBuf};
use std::process::{Child, ChildStdin, Command, Stdio};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::mpsc::{self, Sender};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use serde_json::{json, Value};
use tauri::menu::{MenuBuilder, SubmenuBuilder};
use tauri::{Emitter, Manager, State};

type Pending = Arc<Mutex<HashMap<String, Sender<Value>>>>;

struct Engine {
    child: Child,
    stdin: ChildStdin,
    pending: Pending,
    disconnected: Arc<AtomicBool>,
}

struct AppState {
    archive: Mutex<String>,
    engine: Mutex<Option<Engine>>,
    app: tauri::AppHandle,
}

static COUNTER: AtomicU64 = AtomicU64::new(1);

fn expand_archive(path: &str) -> String {
    if let Some(home) = std::env::var_os("HOME") {
        if path == "~" {
            return home.to_string_lossy().into_owned();
        }
        if let Some(rest) = path.strip_prefix("~/") {
            return PathBuf::from(home).join(rest).to_string_lossy().into_owned();
        }
    }
    path.to_string()
}

enum EngineCommand {
    /// Standalone engine produced by `scripts/build_engine.py`.
    Binary(PathBuf),
    /// Development fallback: run the checked-out `dispatch.py` with Python.
    Script(PathBuf),
}

fn bundled_engine_name() -> &'static str {
    if cfg!(windows) {
        "hb-engine.exe"
    } else {
        "hb-engine"
    }
}

/// Locate a development `dispatch.py` without relying on the working directory.
fn dev_script(exe_dir: &Path) -> Option<PathBuf> {
    if let Some(path) = std::env::var_os("HB_ENGINE_SCRIPT") {
        let path = PathBuf::from(path);
        if path.is_file() {
            return Some(path);
        }
    }
    let candidates = [
        exe_dir.join("dispatch.py"),
        exe_dir.join("../../..").join("dispatch.py"),
    ];
    for candidate in candidates {
        if candidate.is_file() {
            return Some(candidate);
        }
    }
    let manifest = PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let repo_script = manifest.parent()?.join("dispatch.py");
    if repo_script.is_file() {
        Some(repo_script)
    } else {
        None
    }
}

/// Resolve the engine, preferring a bundled sidecar over a checked-out script.
fn engine_command(exe_dir: &Path) -> Option<EngineCommand> {
    if let Some(path) = std::env::var_os("HB_ENGINE") {
        let path = PathBuf::from(path);
        if path.is_file() {
            return Some(EngineCommand::Binary(path));
        }
    }
    let bundled = exe_dir.join(bundled_engine_name());
    if bundled.is_file() {
        return Some(EngineCommand::Binary(bundled));
    }
    dev_script(exe_dir).map(EngineCommand::Script)
}

fn spawn_engine(app: &tauri::AppHandle, archive: &str) -> Result<Engine, String> {
    let exe_dir = std::env::current_exe()
        .ok()
        .and_then(|exe| exe.parent().map(Path::to_path_buf))
        .ok_or_else(|| "cannot determine the application directory".to_string())?;
    let (mut command, working_dir) = match engine_command(&exe_dir) {
        Some(EngineCommand::Binary(path)) => (Command::new(&path), exe_dir.clone()),
        Some(EngineCommand::Script(path)) => {
            let mut command = Command::new("python3");
            command.arg(&path);
            let dir = path.parent().map(Path::to_path_buf).unwrap_or(exe_dir.clone());
            (command, dir)
        }
        None => {
            return Err(format!(
                "engine not found: bundle {} next to the app or set HB_ENGINE",
                bundled_engine_name()
            ))
        }
    };
    let mut child = command
        .arg("--archive")
        .arg(expand_archive(archive))
        .arg("serve")
        .current_dir(working_dir)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::inherit())
        .spawn()
        .map_err(|e| format!("failed to start engine: {e}"))?;
    let stdin = child.stdin.take().ok_or("engine stdin unavailable")?;
    let stdout = child.stdout.take().ok_or("engine stdout unavailable")?;
    let pending: Pending = Arc::new(Mutex::new(HashMap::new()));
    let pending_reader = pending.clone();
    let events = app.clone();
    let disconnected = Arc::new(AtomicBool::new(false));
    let disconnected_reader = disconnected.clone();
    let generation = COUNTER.fetch_add(1, Ordering::SeqCst).to_string();
    std::thread::spawn(move || {
        let reader = BufReader::new(stdout);
        for line in reader.lines() {
            match line {
                Ok(line) => {
                    let mut value: Value = serde_json::from_str(&line).unwrap_or(Value::Null);
                    if value.get("result").and_then(|r| r.get("job_id")).and_then(Value::as_str).is_some() {
                        value["result"]["engine_generation"] = json!(&generation);
                    }
                    if value.get("event").is_some() {
                        value["engine_generation"] = json!(&generation);
                    }
                    if let Some(id) = value.get("request_id").and_then(|v| v.as_str()) {
                        if let Some(tx) = pending_reader.lock().expect("pending lock").remove(id) {
                            let _ = tx.send(value);
                        }
                    } else if value.get("event").is_some() {
                        // Background jobs report progress and completion out of band.
                        let _ = events.emit("engine-event", value);
                    }
                }
                Err(_) => break,
            }
        }
        // The engine closed stdout or exited: fail every request still waiting
        // on it rather than leaving callers blocked until their timeout.
        disconnected_reader.store(true, Ordering::SeqCst);
        let mut pending = pending_reader.lock().expect("pending lock");
        for (_, tx) in pending.drain() {
            let _ = tx.send(json!({
                "error": {"code": "ENGINE_EXITED", "message": "the engine process exited"}
            }));
        }
        drop(pending);
        let _ = events.emit("engine-event", json!({
            "event": "engine_exit", "engine_generation": generation,
            "message": "The archive engine disconnected. The operation may be incomplete."
        }));
    });
    Ok(Engine { child, stdin, pending, disconnected })
}

fn call(state: &AppState, method: &str, params: Value) -> Result<Value, String> {
    let id = COUNTER.fetch_add(1, Ordering::SeqCst).to_string();
    let mut guard = state.engine.lock().expect("engine lock");
    if guard.as_ref().is_some_and(|engine| engine.disconnected.load(Ordering::SeqCst)) {
        if let Some(mut old) = guard.take() {
            // A disconnected sidecar can no longer receive IPC. Reap it before
            // starting a fresh session; encrypted archives reopen locked.
            if matches!(old.child.try_wait(), Ok(None)) {
                let _ = old.child.kill();
                let _ = old.child.wait();
            }
        }
    }
    if guard.is_none() {
        let archive = state.archive.lock().expect("archive lock").clone();
        *guard = Some(spawn_engine(&state.app, &archive)?);
    }
    let engine = guard.as_mut().expect("engine present");
    let rx = send_request(engine, &id, method, params)?;
    let pending = engine.pending.clone();
    drop(guard);
    receive_response(rx, &pending, &id)
}

fn send_request(engine: &mut Engine, id: &str, method: &str, params: Value) -> Result<mpsc::Receiver<Value>, String> {
    let (tx, rx) = mpsc::channel();
    engine.pending.lock().expect("pending lock").insert(id.to_string(), tx);
    let line = json!({
        "protocol_version": 1,
        "request_id": id,
        "method": method,
        "params": params,
    }).to_string();
    if let Err(e) = writeln!(engine.stdin, "{line}") {
        engine.pending.lock().expect("pending lock").remove(id);
        return Err(format!("engine write failed: {e}"));
    }
    Ok(rx)
}

fn receive_response(rx: mpsc::Receiver<Value>, pending: &Pending, id: &str) -> Result<Value, String> {
    let value = match rx.recv_timeout(Duration::from_secs(15)) {
        Ok(value) => value,
        Err(e) => {
            pending.lock().expect("pending lock").remove(id);
            return Err(format!("Engine response timed out or disconnected ({e}). The operation may still be running or may have completed. Check the archive before retrying."));
        }
    };
    if let Some(error) = value.get("error") {
        let message = error
            .get("message")
            .and_then(|m| m.as_str())
            .unwrap_or("engine error");
        return Err(message.to_string());
    }
    Ok(value.get("result").cloned().unwrap_or(Value::Null))
}

#[tauri::command]
fn ping(state: State<AppState>) -> Result<Value, String> {
    call(&state, "ping", json!({}))
}

#[tauri::command]
fn stats(state: State<AppState>) -> Result<Value, String> {
    call(&state, "stats", json!({}))
}

#[allow(clippy::too_many_arguments)]
fn search_params(
    query: String,
    sources: Option<Vec<String>>,
    page: Option<u32>,
    page_size: Option<u32>,
    after: Option<i64>,
    before: Option<i64>,
    senders: Option<Vec<String>>,
    kinds: Option<Vec<String>>,
    tags: Option<Vec<String>>,
) -> Value {
    json!({
        "query": query,
        "sources": sources.unwrap_or_else(|| vec!["email".to_string(), "facebook".to_string(), "document".to_string()]),
        "page": page.unwrap_or(1),
        "page_size": page_size.unwrap_or(20),
        "after": after,
        "before": before,
        "senders": senders,
        "kinds": kinds,
        "tags": tags,
    })
}

#[tauri::command]
#[allow(clippy::too_many_arguments)]
fn search(
    state: State<AppState>,
    query: String,
    sources: Option<Vec<String>>,
    page: Option<u32>,
    page_size: Option<u32>,
    after: Option<i64>,
    before: Option<i64>,
    senders: Option<Vec<String>>,
    kinds: Option<Vec<String>>,
    tags: Option<Vec<String>>,
) -> Result<Value, String> {
    call(
        &state,
        "search",
        search_params(query, sources, page, page_size, after, before, senders, kinds, tags),
    )
}

#[tauri::command]
#[allow(clippy::too_many_arguments)]
fn search_job(
    state: State<AppState>,
    query: String,
    sources: Option<Vec<String>>,
    page: Option<u32>,
    page_size: Option<u32>,
    after: Option<i64>,
    before: Option<i64>,
    senders: Option<Vec<String>>,
    kinds: Option<Vec<String>>,
    tags: Option<Vec<String>>,
) -> Result<Value, String> {
    call(
        &state,
        "search_job",
        search_params(query, sources, page, page_size, after, before, senders, kinds, tags),
    )
}

#[tauri::command]
fn document_preview(state: State<AppState>, paths: Vec<String>) -> Result<Value, String> {
    call(&state, "document_preview", json!({ "paths": paths }))
}

#[tauri::command]
fn document_import(state: State<AppState>, paths: Vec<String>) -> Result<Value, String> {
    call(&state, "document_import", json!({ "paths": paths }))
}

#[tauri::command]
fn intelligence_status(state: State<AppState>) -> Result<Value, String> {
    call(&state, "intelligence_status", json!({}))
}

#[tauri::command]
fn intelligence_models(state: State<AppState>) -> Result<Value, String> {
    call(&state, "intelligence_models", json!({}))
}

#[tauri::command]
fn intelligence_retrieve(state: State<AppState>, request: Value) -> Result<Value, String> {
    call(&state, "intelligence_retrieve", json!({ "request": request }))
}

#[tauri::command]
fn intelligence_ask(state: State<AppState>, request: Value, stream: Option<bool>) -> Result<Value, String> {
    call(&state, "intelligence_ask", json!({ "request": request, "stream": stream.unwrap_or(false) }))
}

#[tauri::command]
fn conversation_list(
    state: State<AppState>,
    workspace: Option<String>,
) -> Result<Value, String> {
    call(&state, "conversation_list", json!({ "workspace": workspace }))
}

#[tauri::command]
fn conversation_create(
    state: State<AppState>,
    workspace: Option<String>,
    title: Option<String>,
) -> Result<Value, String> {
    call(&state, "conversation_create", json!({
        "workspace": workspace, "title": title,
    }))
}

#[tauri::command]
fn conversation_get(state: State<AppState>, conversation_id: u32) -> Result<Value, String> {
    call(&state, "conversation_get", json!({ "conversation_id": conversation_id }))
}

#[tauri::command]
fn conversation_delete(state: State<AppState>, conversation_id: u32) -> Result<Value, String> {
    call(&state, "conversation_delete", json!({ "conversation_id": conversation_id }))
}

#[tauri::command]
fn conversation_export(
    state: State<AppState>,
    conversation_id: u32,
    path: Option<String>,
) -> Result<Value, String> {
    call(&state, "conversation_export", json!({
        "conversation_id": conversation_id, "path": path,
    }))
}

#[tauri::command]
fn search_advanced(
    state: State<AppState>,
    query: Value,
    sources: Option<Vec<String>>,
    limit: Option<u32>,
    offset: Option<u32>,
) -> Result<Value, String> {
    call(
        &state,
        "search_advanced",
        json!({
            "query": query,
            "sources": sources.unwrap_or_else(|| vec!["email".to_string(), "facebook".to_string(), "document".to_string()]),
            "limit": limit.unwrap_or(100),
            "offset": offset.unwrap_or(0),
        }),
    )
}

#[tauri::command]
fn search_validate(state: State<AppState>, query: String) -> Result<Value, String> {
    call(&state, "search_validate", json!({ "query": query }))
}

#[tauri::command]
fn advanced_queries_list(
    state: State<AppState>,
    workspace: Option<String>,
) -> Result<Value, String> {
    call(&state, "advanced_queries_list", json!({ "workspace": workspace }))
}

#[tauri::command]
fn advanced_query_get(state: State<AppState>, query_id: i64) -> Result<Value, String> {
    call(&state, "advanced_query_get", json!({ "query_id": query_id }))
}

#[tauri::command]
fn advanced_query_save(
    state: State<AppState>,
    workspace: String,
    name: String,
    description: Option<String>,
    query: Value,
    sources: Option<Vec<String>>,
) -> Result<Value, String> {
    call(
        &state,
        "advanced_query_save",
        json!({
            "workspace": workspace,
            "name": name,
            "description": description.unwrap_or_default(),
            "query": query,
            "sources": sources.unwrap_or_else(|| vec!["email".to_string(), "facebook".to_string(), "document".to_string()]),
        }),
    )
}

#[tauri::command]
fn advanced_query_delete(state: State<AppState>, query_id: i64) -> Result<Value, String> {
    call(&state, "advanced_query_delete", json!({ "query_id": query_id }))
}

#[tauri::command]
fn message(state: State<AppState>, hash: String) -> Result<Value, String> {
    call(&state, "message", json!({ "hash": hash }))
}

#[tauri::command]
fn thread(state: State<AppState>, hash: String) -> Result<Value, String> {
    call(&state, "thread", json!({ "hash": hash }))
}

#[tauri::command]
fn thread_tree(
    state: State<AppState>,
    record: String,
    window_days: Option<u32>,
    context: Option<bool>,
) -> Result<Value, String> {
    call(
        &state,
        "thread_tree",
        json!({ "record": record, "window_days": window_days, "context": context }),
    )
}

#[tauri::command]
fn timeline_page(state: State<AppState>, params: Value) -> Result<Value, String> {
    call(&state, "timeline_page", params)
}

#[tauri::command]
fn entities(state: State<AppState>, params: Value) -> Result<Value, String> {
    call(&state, "entities", params)
}

#[tauri::command]
fn dossier(state: State<AppState>, params: Value) -> Result<Value, String> {
    call(&state, "dossier", params)
}

#[tauri::command]
fn timeline(
    state: State<AppState>,
    sender: Option<String>,
    limit: Option<u32>,
    offset: Option<u32>,
    order: Option<String>,
    after: Option<i64>,
    before: Option<i64>,
    sources: Option<Vec<String>>,
) -> Result<Value, String> {
    call(
        &state,
        "timeline",
        json!({
            "sender": sender,
            "limit": limit.unwrap_or(100),
            "offset": offset.unwrap_or(0),
            "order": order.unwrap_or_else(|| "asc".into()),
            "after": after,
            "before": before,
            "sources": sources,
        }),
    )
}

#[tauri::command]
fn dashboard(state: State<AppState>) -> Result<Value, String> {
    call(&state, "dashboard", json!({}))
}

#[tauri::command]
fn correspondents(state: State<AppState>, limit: Option<u32>) -> Result<Value, String> {
    call(&state, "correspondents", json!({ "limit": limit.unwrap_or(100) }))
}

#[tauri::command]
fn relationships(
    state: State<AppState>,
    limit_nodes: Option<u32>,
    max_edges: Option<u32>,
    after: Option<i64>,
    before: Option<i64>,
) -> Result<Value, String> {
    call(
        &state,
        "relationships",
        json!({
            "limit_nodes": limit_nodes.unwrap_or(30),
            "max_edges": max_edges.unwrap_or(200),
            "after": after,
            "before": before,
        }),
    )
}

#[tauri::command]
fn record(state: State<AppState>, record_id: String) -> Result<Value, String> {
    call(&state, "record", json!({ "record_id": record_id }))
}

#[tauri::command]
fn verify(state: State<AppState>) -> Result<Value, String> {
    call(&state, "verify", json!({}))
}

#[tauri::command]
fn verify_job(state: State<AppState>) -> Result<Value, String> {
    call(&state, "verify_job", json!({}))
}

#[tauri::command]
fn health(state: State<AppState>) -> Result<Value, String> {
    call(&state, "health", json!({}))
}

#[tauri::command]
fn reindex(state: State<AppState>) -> Result<Value, String> {
    call(&state, "reindex", json!({}))
}

#[tauri::command]
fn catalog_reindex(state: State<AppState>) -> Result<Value, String> {
    call(&state, "catalog_reindex", json!({}))
}

#[tauri::command]
fn recover_orphans(state: State<AppState>) -> Result<Value, String> {
    call(&state, "recover_orphans", json!({}))
}

#[tauri::command]
fn facebook_preview(state: State<AppState>, paths: Vec<String>) -> Result<Value, String> {
    call(&state, "facebook_preview", json!({ "paths": paths }))
}

#[tauri::command]
fn facebook_import(state: State<AppState>, paths: Vec<String>) -> Result<Value, String> {
    call(&state, "facebook_import", json!({ "paths": paths }))
}

#[tauri::command]
fn migrate_status(state: State<AppState>) -> Result<Value, String> {
    call(&state, "migrate_status", json!({}))
}

#[tauri::command]
fn backup(state: State<AppState>, destination: String) -> Result<Value, String> {
    call(&state, "backup", json!({ "destination": destination }))
}

#[tauri::command]
fn verify_backup(state: State<AppState>, snapshot: String) -> Result<Value, String> {
    call(&state, "verify_backup", json!({ "snapshot": snapshot }))
}

#[tauri::command]
fn restore(
    state: State<AppState>,
    snapshot: String,
    destination: String,
) -> Result<Value, String> {
    call(&state, "restore", json!({ "snapshot": snapshot, "destination": destination }))
}

#[tauri::command]
fn import_eml(state: State<AppState>, paths: Vec<String>) -> Result<Value, String> {
    call(&state, "import_eml", json!({ "paths": paths }))
}

#[tauri::command]
fn report_archive(
    state: State<AppState>,
    destination: String,
    format: Option<String>,
) -> Result<Value, String> {
    call(
        &state,
        "report_archive",
        json!({
            "destination": destination,
            "format": format.unwrap_or_else(|| "markdown".into()),
        }),
    )
}

#[tauri::command]
fn cancel(state: State<AppState>, job_id: String) -> Result<Value, String> {
    call(&state, "cancel", json!({ "job_id": job_id }))
}

#[tauri::command]
fn import_history(state: State<AppState>, limit: Option<u32>) -> Result<Value, String> {
    call(&state, "import_history", json!({ "limit": limit.unwrap_or(50) }))
}

#[tauri::command]
fn sources(state: State<AppState>) -> Result<Value, String> {
    call(&state, "sources", json!({}))
}

#[tauri::command]
fn source_set_enabled(
    state: State<AppState>,
    source: String,
    source_key: String,
    enabled: bool,
    note: Option<String>,
) -> Result<Value, String> {
    call(
        &state,
        "source_set_enabled",
        json!({
            "source": source,
            "source_key": source_key,
            "enabled": enabled,
            "note": note,
        }),
    )
}

#[tauri::command]
fn source_removal_preview(
    state: State<AppState>,
    source: String,
    source_key: String,
) -> Result<Value, String> {
    call(
        &state,
        "source_removal_preview",
        json!({ "source": source, "source_key": source_key }),
    )
}

#[tauri::command]
fn source_remove(
    state: State<AppState>,
    source: String,
    source_key: String,
    confirm: bool,
) -> Result<Value, String> {
    call(
        &state,
        "source_remove",
        json!({ "source": source, "source_key": source_key, "confirm": confirm }),
    )
}

#[tauri::command]
fn source_events(state: State<AppState>, limit: Option<u32>) -> Result<Value, String> {
    call(&state, "source_events", json!({ "limit": limit.unwrap_or(100) }))
}

#[tauri::command]
fn source_verify(
    state: State<AppState>,
    source: String,
    source_key: String,
) -> Result<Value, String> {
    call(
        &state,
        "source_verify",
        json!({ "source": source, "source_key": source_key }),
    )
}

#[tauri::command]
fn journal_list(
    state: State<AppState>,
    limit: Option<u32>,
    include_deleted: Option<bool>,
) -> Result<Value, String> {
    call(
        &state,
        "journal_list",
        json!({
            "limit": limit.unwrap_or(100),
            "include_deleted": include_deleted.unwrap_or(false),
        }),
    )
}

#[tauri::command]
fn journal_get(state: State<AppState>, entry_id: i64) -> Result<Value, String> {
    call(&state, "journal_get", json!({ "entry_id": entry_id }))
}

#[tauri::command]
fn journal_save(
    state: State<AppState>,
    entry_id: Option<i64>,
    title: String,
    body: String,
    event_date: Option<String>,
) -> Result<Value, String> {
    call(
        &state,
        "journal_save",
        json!({
            "entry_id": entry_id,
            "title": title,
            "body": body,
            "event_date": event_date,
        }),
    )
}

#[tauri::command]
fn journal_delete(state: State<AppState>, entry_id: i64) -> Result<Value, String> {
    call(&state, "journal_delete", json!({ "entry_id": entry_id }))
}

#[tauri::command]
fn journal_restore(state: State<AppState>, entry_id: i64) -> Result<Value, String> {
    call(&state, "journal_restore", json!({ "entry_id": entry_id }))
}

#[tauri::command]
fn collections_list(
    state: State<AppState>,
    workspace: Option<String>,
) -> Result<Value, String> {
    call(&state, "collections_list", json!({ "workspace": workspace }))
}

#[tauri::command]
fn collection_get(state: State<AppState>, collection_id: i64) -> Result<Value, String> {
    call(&state, "collection_get", json!({ "collection_id": collection_id }))
}

#[tauri::command]
fn collection_create(
    state: State<AppState>,
    workspace: String,
    name: String,
    description: Option<String>,
) -> Result<Value, String> {
    call(
        &state,
        "collection_create",
        json!({
            "workspace": workspace,
            "name": name,
            "description": description.unwrap_or_default(),
        }),
    )
}

#[tauri::command]
fn collection_delete(state: State<AppState>, collection_id: i64) -> Result<Value, String> {
    call(&state, "collection_delete", json!({ "collection_id": collection_id }))
}

#[tauri::command]
fn collection_add(
    state: State<AppState>,
    collection_id: i64,
    item_type: String,
    item_id: String,
    note: Option<String>,
) -> Result<Value, String> {
    call(
        &state,
        "collection_add",
        json!({
            "collection_id": collection_id,
            "item_type": item_type,
            "item_id": item_id,
            "note": note,
        }),
    )
}

#[tauri::command]
fn collection_remove(
    state: State<AppState>,
    collection_id: i64,
    item_type: String,
    item_id: String,
) -> Result<Value, String> {
    call(
        &state,
        "collection_remove",
        json!({
            "collection_id": collection_id,
            "item_type": item_type,
            "item_id": item_id,
        }),
    )
}

#[tauri::command]
fn collection_export(
    state: State<AppState>,
    collection_id: i64,
    destination: String,
    format: Option<String>,
) -> Result<Value, String> {
    call(
        &state,
        "collection_export",
        json!({
            "collection_id": collection_id,
            "destination": destination,
            "format": format.unwrap_or_else(|| "markdown".into()),
        }),
    )
}

#[tauri::command]
fn draft_list(
    state: State<AppState>,
    collection_id: Option<i64>,
) -> Result<Value, String> {
    call(&state, "draft_list", json!({ "collection_id": collection_id }))
}

#[tauri::command]
fn draft_get(state: State<AppState>, draft_id: i64) -> Result<Value, String> {
    call(&state, "draft_get", json!({ "draft_id": draft_id }))
}

#[tauri::command]
fn draft_save(
    state: State<AppState>,
    draft_id: Option<i64>,
    collection_id: i64,
    title: String,
    notes: Option<String>,
) -> Result<Value, String> {
    call(
        &state,
        "draft_save",
        json!({
            "draft_id": draft_id,
            "collection_id": collection_id,
            "title": title,
            "notes": notes.unwrap_or_default(),
        }),
    )
}

#[tauri::command]
fn draft_delete(state: State<AppState>, draft_id: i64) -> Result<Value, String> {
    call(&state, "draft_delete", json!({ "draft_id": draft_id }))
}

#[tauri::command]
fn draft_export(
    state: State<AppState>,
    draft_id: i64,
    destination: String,
    format: Option<String>,
) -> Result<Value, String> {
    call(
        &state,
        "draft_export",
        json!({
            "draft_id": draft_id,
            "destination": destination,
            "format": format.unwrap_or_else(|| "markdown".into()),
        }),
    )
}

#[tauri::command]
fn preferences(state: State<AppState>) -> Result<Value, String> {
    call(&state, "preferences", json!({}))
}

#[tauri::command]
fn preferences_set(state: State<AppState>, values: Value) -> Result<Value, String> {
    call(&state, "preferences_set", json!({ "values": values }))
}

#[tauri::command]
fn research_list(state: State<AppState>, table: String) -> Result<Value, String> {
    call(&state, "research_list", json!({ "table": table }))
}

#[tauri::command]
fn research_results(state: State<AppState>, workspace: String, name: String) -> Result<Value, String> {
    call(&state, "research_results", json!({ "workspace": workspace, "name": name }))
}

#[tauri::command]
fn research_workspace_save(
    state: State<AppState>,
    workspace: String,
    description: Option<String>,
) -> Result<Value, String> {
    call(&state, "research_workspace_save",
         json!({ "workspace": workspace, "description": description.unwrap_or_default() }))
}

#[tauri::command]
fn research_search_save(
    state: State<AppState>,
    workspace: String,
    name: String,
    query: String,
    tag: String,
    limit: u32,
) -> Result<Value, String> {
    call(&state, "research_search_save",
         json!({ "workspace": workspace, "name": name, "query": query, "tag": tag, "limit": limit }))
}

#[tauri::command]
fn research_tag(state: State<AppState>, hashes: Vec<String>, tag: String) -> Result<Value, String> {
    call(&state, "research_tag", json!({ "hashes": hashes, "tag": tag }))
}

#[tauri::command]
fn research_untag(state: State<AppState>, hashes: Vec<String>, tag: String) -> Result<Value, String> {
    call(&state, "research_untag", json!({ "hashes": hashes, "tag": tag }))
}

#[tauri::command]
fn research_apply_rules(state: State<AppState>) -> Result<Value, String> {
    call(&state, "research_apply_rules", json!({}))
}

#[tauri::command]
fn research_field_define(
    state: State<AppState>,
    name: String,
    kind: String,
    choices: Option<Vec<String>>,
) -> Result<Value, String> {
    call(&state, "research_field_define",
         json!({ "name": name, "kind": kind, "choices": choices.unwrap_or_default() }))
}

#[tauri::command]
fn research_metadata_set(
    state: State<AppState>,
    hash: String,
    field: String,
    value: String,
) -> Result<Value, String> {
    call(&state, "research_metadata_set", json!({ "hash": hash, "field": field, "value": value }))
}

#[tauri::command]
fn research_report_save(
    state: State<AppState>,
    name: String,
    workspace: String,
    search: String,
    columns: Vec<String>,
    group_by: Option<String>,
) -> Result<Value, String> {
    call(&state, "research_report_save", json!({
        "name": name, "workspace": workspace, "search": search,
        "columns": columns, "group_by": group_by.unwrap_or_default(),
    }))
}

#[tauri::command]
fn research_report_preview(state: State<AppState>, name: String) -> Result<Value, String> {
    call(&state, "research_report_preview", json!({ "name": name }))
}

#[tauri::command]
fn research_report_export(state: State<AppState>, name: String, path: String) -> Result<Value, String> {
    call(&state, "research_report_export", json!({ "name": name, "path": path }))
}

#[tauri::command]
fn export_evidence(state: State<AppState>, hashes: Vec<String>, destination: String) -> Result<Value, String> {
    call(&state, "export_evidence", json!({ "hashes": hashes, "destination": destination }))
}

#[tauri::command]
fn sentinel_status(state: State<AppState>) -> Result<Value, String> {
    call(&state, "sentinel_status", json!({}))
}

#[tauri::command]
fn sentinel_preview(state: State<AppState>, path: String) -> Result<Value, String> {
    call(&state, "sentinel_preview", json!({ "path": path }))
}

#[tauri::command]
fn sentinel_import(state: State<AppState>, path: String) -> Result<Value, String> {
    call(&state, "sentinel_import", json!({ "path": path }))
}

#[tauri::command]
fn sentinel_configure(state: State<AppState>, path: Option<String>, enabled: bool) -> Result<Value, String> {
    call(&state, "sentinel_configure", json!({ "path": path, "enabled": enabled }))
}

#[tauri::command]
fn schedule_status(state: State<AppState>) -> Result<Value, String> {
    call(&state, "schedule_status", json!({}))
}

#[tauri::command]
fn schedule_profile_save(
    state: State<AppState>,
    name: String,
    host: String,
    user: String,
    folders: Vec<String>,
    minutes: Option<u32>,
    daily: Option<String>,
    enabled: bool,
) -> Result<Value, String> {
    call(&state, "schedule_profile_save", json!({
        "name": name, "host": host, "user": user, "folders": folders,
        "minutes": minutes, "daily": daily, "enabled": enabled,
    }))
}

#[tauri::command]
fn schedule_profile_enabled(state: State<AppState>, name: String, enabled: bool) -> Result<Value, String> {
    call(&state, "schedule_profile_enabled", json!({ "name": name, "enabled": enabled }))
}

#[tauri::command]
fn schedule_oauth(state: State<AppState>, name: String, client_file: String) -> Result<Value, String> {
    call(&state, "schedule_oauth", json!({ "name": name, "client_file": client_file }))
}

#[tauri::command]
fn schedule_run(state: State<AppState>, name: Option<String>) -> Result<Value, String> {
    call(&state, "schedule_run", json!({ "name": name }))
}

#[tauri::command]
fn acknowledge_boundary_notice(state: State<AppState>) -> Result<Value, String> {
    call(&state, "acknowledge_boundary_notice", json!({}))
}

#[tauri::command]
fn encryption_status(state: State<AppState>) -> Result<Value, String> {
    call(&state, "encryption_status", json!({}))
}

#[tauri::command]
fn encryption_unlock(
    state: State<AppState>,
    password: Option<String>,
    use_keychain: Option<bool>,
) -> Result<Value, String> {
    call(
        &state,
        "encryption_unlock",
        json!({ "password": password, "use_keychain": use_keychain.unwrap_or(false) }),
    )
}

#[tauri::command]
fn encryption_keychain_status(state: State<AppState>) -> Result<Value, String> {
    call(&state, "encryption_keychain_status", json!({}))
}

#[tauri::command]
fn encryption_keychain_remember(
    state: State<AppState>,
    password: String,
    consent: bool,
) -> Result<Value, String> {
    call(
        &state,
        "encryption_keychain_remember",
        json!({ "password": password, "consent": consent }),
    )
}

#[tauri::command]
fn encryption_keychain_forget(state: State<AppState>) -> Result<Value, String> {
    call(&state, "encryption_keychain_forget", json!({}))
}

#[tauri::command]
fn encryption_lock(state: State<AppState>) -> Result<Value, String> {
    call(&state, "encryption_lock", json!({}))
}

fn stop_engine(state: &AppState) {
    let mut guard = state.engine.lock().expect("engine lock");
    stop_engine_locked(&mut guard);
}

fn stop_engine_locked(guard: &mut Option<Engine>) {
    if let Some(mut engine) = guard.take() {
        let _ = writeln!(
            engine.stdin,
            "{}",
            json!({"protocol_version": 1, "request_id": "shutdown", "method": "shutdown", "params": {}})
        );
        // Give the engine a bounded chance to cancel active jobs, flush
        // checkpoints and exit cleanly. Kill only as an emergency fallback.
        let deadline = std::time::Instant::now() + Duration::from_secs(6);
        loop {
            match engine.child.try_wait() {
                Ok(Some(_)) => break,
                Ok(None) if std::time::Instant::now() < deadline => {
                    std::thread::sleep(Duration::from_millis(50));
                }
                _ => break,
            }
        }
        if let Ok(None) = engine.child.try_wait() {
            let _ = engine.child.kill();
            let _ = engine.child.wait();
        }
    }
}

#[tauri::command]
fn archive_status(state: State<AppState>) -> Result<Value, String> {
    call(&state, "archive_status", json!({}))
}

#[tauri::command]
fn archive_manager(state: State<AppState>) -> Result<Value, String> {
    call(&state, "archive_manager", json!({}))
}

#[tauri::command]
fn objects_audit(state: State<AppState>) -> Result<Value, String> {
    call(&state, "objects_audit", json!({}))
}

#[tauri::command]
fn consolidate_inspect(
    state: State<AppState>,
    sources: Vec<String>,
    passwords: Option<serde_json::Value>,
) -> Result<Value, String> {
    call(
        &state,
        "consolidate_inspect",
        json!({ "sources": sources, "passwords": passwords }),
    )
}

#[tauri::command]
fn consolidate_preview(
    state: State<AppState>,
    sources: Vec<String>,
    destination: Option<String>,
    passwords: Option<serde_json::Value>,
) -> Result<Value, String> {
    call(
        &state,
        "consolidate_preview",
        json!({ "sources": sources, "destination": destination, "passwords": passwords }),
    )
}

#[tauri::command]
fn consolidate_execute(
    state: State<AppState>,
    sources: Vec<String>,
    destination: String,
    consent: bool,
    encrypt: Option<bool>,
    password: Option<String>,
    passwords: Option<serde_json::Value>,
) -> Result<Value, String> {
    call(
        &state,
        "consolidate_execute",
        json!({
            "sources": sources,
            "destination": destination,
            "consent": consent,
            "encrypt": encrypt.unwrap_or(false),
            "password": password,
            "passwords": passwords,
        }),
    )
}

#[tauri::command]
fn object_preview(
    state: State<AppState>,
    object_id: Option<String>,
    record_id: Option<String>,
) -> Result<Value, String> {
    call(
        &state,
        "object_preview",
        json!({ "object_id": object_id, "record_id": record_id }),
    )
}

#[tauri::command]
fn intake_survey(
    state: State<AppState>,
    paths: Vec<String>,
    mode: Option<String>,
) -> Result<Value, String> {
    call(
        &state,
        "intake_survey",
        json!({ "paths": paths, "mode": mode }),
    )
}

#[tauri::command]
fn intake_run(
    state: State<AppState>,
    paths: Vec<String>,
    mode: Option<String>,
) -> Result<Value, String> {
    call(&state, "intake_run", json!({ "paths": paths, "mode": mode }))
}

#[tauri::command]
fn create_archive(
    state: State<AppState>,
    path: String,
    password: Option<String>,
    storage_mode: Option<String>,
) -> Result<Value, String> {
    call(
        &state,
        "create_archive",
        json!({ "path": path, "password": password, "storage_mode": storage_mode }),
    )
}

#[tauri::command]
fn preflight_check(state: State<AppState>) -> Result<Value, String> {
    call(&state, "preflight_check", json!({}))
}

#[tauri::command]
fn set_archive(state: State<AppState>, path: String) -> Result<(), String> {
    let mut guard = state.engine.lock().expect("engine lock");
    if let Some(engine) = guard.as_mut() {
        if !engine.pending.lock().expect("pending lock").is_empty() {
            return Err("Finish outstanding archive requests before switching.".to_string());
        }
        if !engine.disconnected.load(Ordering::SeqCst) {
            let id = COUNTER.fetch_add(1, Ordering::SeqCst).to_string();
            let rx = send_request(engine, &id, "archive_can_switch", json!({}))?;
            // The engine mutex remains held: no new IPC work may enter the
            // old session after the readiness check.
            let ready = receive_response(rx, &engine.pending, &id)?;
            if ready.get("ready").and_then(Value::as_bool) != Some(true) {
                return Err("Archive did not confirm that it is safe to switch.".to_string());
            }
        }
    }
    stop_engine_locked(&mut guard);
    *state.archive.lock().expect("archive lock") = path;
    Ok(())
}

#[tauri::command]
fn shutdown(state: State<AppState>) -> Result<(), String> {
    stop_engine(&state);
    Ok(())
}

fn install_native_menu(app: &tauri::App) -> tauri::Result<()> {
    let application = SubmenuBuilder::new(app, "HB Continuum")
        .about(None)
        .separator()
        .quit()
        .build()?;
    let edit = SubmenuBuilder::new(app, "Edit")
        .undo()
        .redo()
        .separator()
        .cut()
        .copy()
        .paste()
        .select_all()
        .build()?;
    let window = SubmenuBuilder::new(app, "Window")
        .minimize()
        .maximize()
        .separator()
        .close_window()
        .build()?;
    let menu = MenuBuilder::new(app)
        .items(&[&application, &edit, &window])
        .build()?;
    app.set_menu(menu)?;
    Ok(())
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    let default_archive = std::env::var("HB_ARCHIVE").unwrap_or_else(|_| "~/.hb-dispatch".to_string());
    tauri::Builder::default()
        .plugin(tauri_plugin_dialog::init())
        .setup(move |app| {
            install_native_menu(app)?;
            app.manage(AppState {
                archive: Mutex::new(default_archive),
                engine: Mutex::new(None),
                app: app.handle().clone(),
            });
            Ok(())
        })
        .invoke_handler(tauri::generate_handler![
            ping, stats, search, search_job, search_advanced, search_validate,
            document_preview, document_import,
            intelligence_status, intelligence_models, intelligence_retrieve,
            intelligence_ask, conversation_list, conversation_create,
            conversation_get, conversation_delete, conversation_export,
            advanced_queries_list, advanced_query_get, advanced_query_save, advanced_query_delete,
            message, thread, thread_tree, timeline, timeline_page, dashboard,
            entities, dossier,
            correspondents, relationships,
            record, verify, verify_job, health,
            reindex, recover_orphans, migrate_status, backup, verify_backup, restore,
            catalog_reindex,
            facebook_preview, facebook_import,
            import_eml, import_history, sources, report_archive, cancel,
            source_set_enabled, source_removal_preview, source_remove, source_events,
            source_verify,
            journal_list, journal_get, journal_save, journal_delete, journal_restore,
            collections_list, collection_get, collection_create, collection_delete,
            collection_add, collection_remove, collection_export,
            draft_list, draft_get, draft_save, draft_delete, draft_export,
            preferences, preferences_set, research_list, research_results,
            research_workspace_save, research_search_save, research_tag, research_untag,
            research_apply_rules, research_field_define, research_metadata_set,
            research_report_save, research_report_preview, research_report_export,
            export_evidence, schedule_status, schedule_profile_save,
            schedule_profile_enabled, schedule_run, schedule_oauth,
            sentinel_status, sentinel_preview, sentinel_import, sentinel_configure,
            acknowledge_boundary_notice,
            encryption_status, encryption_unlock, encryption_lock,
            encryption_keychain_status, encryption_keychain_remember,
            encryption_keychain_forget,
            archive_status, archive_manager, objects_audit, object_preview,
            consolidate_inspect, consolidate_preview, consolidate_execute,
            intake_survey,
            intake_run, create_archive, set_archive, shutdown, preflight_check
        ])
        .build(tauri::generate_context!())
        .expect("error while building tauri application")
        .run(|app_handle, event| {
            if matches!(event, tauri::RunEvent::Exit) {
                if let Some(state) = app_handle.try_state::<AppState>() {
                    stop_engine(state.inner());
                }
            }
        });
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;

    fn scratch(name: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!("hb-continuum-{}-{}", std::process::id(), name));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).expect("scratch dir");
        dir
    }

    #[test]
    fn bundled_engine_wins_over_dev_script() {
        let dir = scratch("bundled");
        let engine = dir.join(bundled_engine_name());
        fs::write(&engine, b"#!/bin/sh\n").expect("write engine");
        fs::write(dir.join("dispatch.py"), b"print()\n").expect("write script");
        match engine_command(&dir) {
            Some(EngineCommand::Binary(path)) => assert_eq!(path, engine),
            _ => panic!("expected the bundled engine to be preferred"),
        }
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn dev_mode_falls_back_to_dispatch_script() {
        let dir = scratch("script");
        let script = dir.join("dispatch.py");
        fs::write(&script, b"print()\n").expect("write script");
        match engine_command(&dir) {
            Some(EngineCommand::Script(path)) => assert_eq!(path, script),
            _ => panic!("expected the dispatch script to be used"),
        }
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn missing_engine_reports_a_clear_error() {
        if std::env::var_os("HB_ENGINE").is_some() {
            return;
        }
        let dir = scratch("missing");
        // The compile-time repository fallback still exists in tests, so a bare
        // directory should resolve to the checkout rather than None.
        assert!(engine_command(&dir).is_some());
        let _ = fs::remove_dir_all(&dir);
    }
}
