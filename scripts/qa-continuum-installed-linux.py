#!/usr/bin/env python3
"""Actual installed Linux Tauri GUI acceptance, on a disposable hosted runner only."""
import hashlib
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import time
import traceback

import pyatspi as a11y

if os.environ.get("GITHUB_ACTIONS") != "true" or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted":
    raise SystemExit("This harness requires a disposable GitHub-hosted runner.")
exe = Path(sys.argv[1]).absolute()  # Preserve AppRun launch semantics if symlinked.
fixture, evidence = map(lambda p: Path(p).resolve(), sys.argv[2:4])
evidence.mkdir(parents=True, exist_ok=True)
root = Path(tempfile.mkdtemp(prefix="continuum-gui-", dir=os.environ["RUNNER_TEMP"]))
archive = root / "archive"
home = root / "home"
home.mkdir(mode=0o700)
env = dict(os.environ, HOME=str(home), XDG_CONFIG_HOME=str(home / "config"),
           XDG_DATA_HOME=str(home / "data"), XDG_CACHE_HOME=str(home / "cache"),
           HB_ARCHIVE=str(archive))
for key in ("HB_ENGINE", "HB_ENGINE_SCRIPT", "PYTHONPATH"):
    env.pop(key, None)
process = None
frame = None

def walk(node):
    stack = [node]
    seen = 0
    while stack and seen < 5000:
        item = stack.pop()
        seen += 1
        try:
            yield item
            stack.extend(reversed([item[i] for i in range(item.childCount) if item[i] is not None]))
        except Exception:
            continue

def role(node):
    try:
        return node.getRoleName()
    except Exception:
        return ""

def name(node):
    try:
        return node.name or ""
    except Exception:
        return ""

def state(node, value):
    try:
        return node.getState().contains(value)
    except Exception:
        return False

def shown(node):
    return state(node, a11y.STATE_SHOWING) and state(node, a11y.STATE_VISIBLE)

def node_text(node):
    value = name(node)
    try:
        if role(node) not in ("password text",):
            interface = node.queryText()
            text = interface.getText(0, min(interface.characterCount, 2000))
            if text and text != value:
                value += " " + text
    except Exception:
        pass
    return value

def tree_text():
    return " ".join(" ".join(node_text(n).split()) for n in walk(frame) if shown(n))

def wait_for(description, predicate, seconds=90):
    end = time.monotonic() + seconds
    last_error = None
    while time.monotonic() < end:
        if process is not None and process.poll() is not None:
            raise RuntimeError(f"Application exited early: {process.returncode}")
        try:
            result = predicate()
            if result:
                return result
        except Exception as exc:
            last_error = str(exc)
        time.sleep(0.35)
    raise RuntimeError(f"Timed out: {description}; last error={last_error}")

def button(label):
    def find():
        candidates = [n for n in walk(frame)
                      if name(n).strip() == label and role(n) in ("push button", "button")
                      and shown(n) and state(n, a11y.STATE_SENSITIVE)]
        return candidates[0] if len(candidates) == 1 else None
    node = wait_for("unique enabled button " + label, find)
    action = node.queryAction()
    if not any(action.doAction(i) for i in range(action.nActions)
               if action.getName(i).lower() in ("click", "press", "activate")):
        raise RuntimeError("Accessible button action failed: " + label)
    print("GUI action:", label, flush=True)

def expect(pattern):
    wait_for("visible text matching " + pattern,
             lambda: re.search(pattern, tree_text(), re.I))
    print("GUI visible result:", pattern, flush=True)

def input_text(placeholder, value):
    def find():
        candidates = []
        for n in walk(frame):
            if role(n) not in ("entry", "text") or not shown(n) or not state(n, a11y.STATE_EDITABLE):
                continue
            fields = [name(n), getattr(n, "description", "") or ""]
            try:
                fields.extend(n.getAttributes())
            except Exception:
                pass
            if any(placeholder.casefold() in f.casefold() for f in fields):
                candidates.append(n)
        return candidates[0] if len(candidates) == 1 else None
    node = wait_for("unique editable field " + placeholder, find)
    if not node.queryComponent().grabFocus():
        raise RuntimeError("Failed to focus accessible editable field: " + placeholder)
    subprocess.run(["xdotool", "key", "--clearmodifiers", "ctrl+a"], check=True)
    subprocess.run(["xdotool", "type", "--clearmodifiers", "--delay", "2", value], check=True)
    wait_for("typed value retained", lambda: node.queryText().getText(0, -1) == value)
    print("Keyboard entry verified:", placeholder, flush=True)

def engine_pids():
    results = []
    for directory in Path("/proc").iterdir():
        if not directory.name.isdigit():
            continue
        try:
            args = (directory / "cmdline").read_bytes().split(b"\0")
            if os.fsencode(archive) in args and b"serve" in args:
                engine_path = os.readlink(directory / "exe")
                if Path(engine_path).name.startswith("hb-engine"):
                    results.append((int(directory.name), engine_path))
        except (OSError, PermissionError):
            continue
    return results

def launch(label):
    global process, frame
    log = open(evidence / (label + ".log"), "wb")
    try:
        process = subprocess.Popen([str(exe)], cwd=root, env=env, stdout=log,
                                   stderr=subprocess.STDOUT, start_new_session=True)
    finally:
        log.close()
    def find_frame():
        hits = [n for n in walk(a11y.Registry.getDesktop(0))
                if role(n) == "frame" and name(n) == "HB Continuum" and shown(n)]
        return hits[0] if len(hits) == 1 else None
    frame = wait_for("actual accessible HB Continuum window", find_frame)
    windows = subprocess.check_output(["xdotool", "search", "--onlyvisible",
                                       "--name", "^HB Continuum$"], text=True).split()
    if len(windows) != 1:
        raise RuntimeError(f"Expected one visible exact title, got {windows}")
    subprocess.run(["xdotool", "windowactivate", "--sync", windows[0]], check=True, timeout=10)
    subprocess.run(["xdotool", "windowsize", windows[0], "1500", "1000"], check=True)
    print("Native visible window:", windows[0], "owned app PID:", process.pid, flush=True)

def verify_engine():
    pids = wait_for("real packaged engine child", engine_pids)
    if not pids:
        raise RuntimeError("no engine process")
    for pid, path in pids:
        if not Path(path).is_file() or "dispatch.py" in path:
            raise RuntimeError("Unexpected engine path")
        # The desktop sidecar must be physically alongside the installed/extracted app.
        if not Path(path).is_relative_to(exe.parent):
            raise RuntimeError("Engine outside package root: " + path)
        print("Actual packaged engine:", pid, path, flush=True)

def close(label):
    global process, frame
    subprocess.run(["import", "-window", "root", str(evidence / (label + ".png"))], check=True)
    windows = subprocess.check_output(["xdotool", "search", "--onlyvisible",
                                       "--name", "^HB Continuum$"], text=True).split()
    if len(windows) != 1:
        raise RuntimeError("Cannot close exactly one owned window")
    subprocess.run(["xdotool", "windowactivate", "--sync", windows[0]], check=True, timeout=10)
    subprocess.run(["xdotool", "key", "--clearmodifiers", "alt+F4"], check=True)
    result = process.wait(timeout=35)
    if result:
        raise RuntimeError(f"Nonzero app exit {result}")
    until = time.monotonic() + 20
    while engine_pids() and time.monotonic() < until:
        time.sleep(0.25)
    if engine_pids():
        raise RuntimeError("Orphan hb-engine for isolated archive")
    print("Normal application-process exit 0; no owned hb-engine orphan", flush=True)
    process = None
    frame = None

def search_and_verify():
    button("Search")
    input_text("Search archived email and Facebook records", "invoice")
    subprocess.run(["xdotool", "key", "--clearmodifiers", "Return"], check=True)
    expect(r"\b1 results?\b")
    expect(r"Totally fictional invoice QS-1042")
    button("Verify integrity")
    expect(r"\b1 checked\s*·\s*0 failed\b")
    verify_engine()

try:
    assert fixture.is_file() and not archive.exists()
    fixture_digest = hashlib.sha256(fixture.read_bytes()).hexdigest()
    launch("first-start")
    expect(r"Where should this archive live")
    button("Create or open this archive")
    expect(r"System readiness")
    button("Continue")
    expect(r"Bring in your first records")
    button("Skip for now")
    button("Understood")
    button("Import")
    input_text("type a path to a .eml file or directory", str(fixture))
    button("Import EML")
    expect(r"1 files seen\s*·\s*1 newly imported\s*·\s*0 already present\s*·\s*0 errors")
    assert archive.is_dir()
    search_and_verify()
    close("first-close")
    # Independent data check: source bytes unchanged, preserved original bytes exist.
    assert hashlib.sha256(fixture.read_bytes()).hexdigest() == fixture_digest
    matches = [p for p in archive.rglob("*") if p.is_file() and p.stat().st_size == fixture.stat().st_size
               and hashlib.sha256(p.read_bytes()).hexdigest() == fixture_digest]
    assert matches, "No byte-identical original in archive"
    print("Preserved original SHA256:", fixture_digest, "matching files:", len(matches), flush=True)
    launch("restart")
    search_and_verify()
    close("restart-close")
    print("CONTINUUM INSTALLED GUI LIFECYCLE PASS", flush=True)
except Exception:
    traceback.print_exc()
    if frame is not None:
        try:
            (evidence / "accessibility-tree.txt").write_text("\n".join(
                f"{role(n)} | {name(n)} | {node_text(n)[:300]}" for n in walk(frame)), encoding="utf-8")
        except Exception:
            pass
    subprocess.run(["import", "-window", "root", str(evidence / "failure.png")], timeout=10, check=False)
    raise
finally:
    if process is not None and process.poll() is None:
        # Only terminate our own newly launched process group on this disposable runner.
        os.killpg(process.pid, signal.SIGTERM)
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            print("Test-owned process did not exit after graceful termination", file=sys.stderr)
