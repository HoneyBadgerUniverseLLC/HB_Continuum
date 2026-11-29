# Platform qualification

What has actually been run, on what hardware, and what has not. Nothing here
is inferred from a passing build on another platform.

## Current status for `v2.5.0`

| Platform | Engine (Python) | Desktop shell | Status |
| --- | --- | --- | --- |
| macOS 27.3, Apple Silicon | 794 tests pass on 3.12; PyInstaller sidecar with SQLCipher and object encryption | `.dmg` built; bundle contents verified (arm64 binaries, sidecar smoke test) | **Built and verified locally, not CI-reproducible** |
| macOS, Intel | Not built | Not built | Unqualified |
| Linux x86_64 / arm64 | CI test suite only | `.AppImage` + `.deb` built by CI, not launched by hand | Unqualified |
| Windows x86_64 | CI test suite only | `.msi` + `.exe` built by CI, not launched by hand | Unqualified |

The macOS Apple Silicon CLI archive and `.dmg` for v2.5.0 were built on the
maintainer's machine (macOS 27.3, arm64). The `.dmg` was mounted and its two
binaries confirmed as arm64; the bundled `hb-engine` sidecar reports SQLCipher,
`cryptography`, pypdf, docx and keyring present and answers a smoke request. The
application was **not** launched and exercised as a GUI on a clean machine, so
this is not a full qualification, and macOS runners remain unavailable in CI on
this account. The sections below record the v2.0.0 state verbatim.

## Current status for `v2.0.0`

| Platform | Engine (Python) | Desktop shell | Status |
| --- | --- | --- | --- |
| macOS 14+, Apple Silicon | Qualified | Built and launched locally; no CI artefact | **Qualified (source build)** |
| macOS, Intel | Not tested locally | Not built | Unqualified |
| Linux x86_64 | CI test suite only | `.AppImage` + `.deb` built by CI, not launched by hand | Unqualified |
| Linux arm64 | CI test suite only | `.AppImage` + `.deb` built by CI, not launched by hand | Unqualified |
| Windows x86_64 | CI test suite only | `.msi` + `.exe` built by CI, not launched by hand | Unqualified |
| Anything else | No | No | Unsupported |

"Qualified" means the artefact was built on that platform, started, exercised
through a representative workflow and left no stray process behind. A bundle
produced by an automated workflow is **not** qualified: it proves the toolchain
ran, not that the application works.

## What was verified on macOS Apple Silicon

- 571 Python tests pass on Python 3.12 (`skipped=24` without `sqlcipher3`;
  fewer with it), plus `mypy` clean over the configured file set.
- PyInstaller engine sidecar builds and answers a smoke request.
- Tauri debug build, then a native `.app` bundle containing the ARM64 sidecar.
- The bundle launches, opens an archive, and exits without leaving an
  `hb-engine` process.
- The security vectors in `scripts/security_review_vectors.sh` pass end to end
  with SQLCipher installed.

## What CI proves, and what it does not

CI runs the Python suite on Ubuntu 3.12/3.13, macOS 3.13 and Windows 3.13, plus
scheduler, engine-packaging, type-check, frontend build, documentation-fidelity
and CodeQL jobs, and installs a real SQLCipher binding in the encryption job.

The release workflow (`.github/workflows/release.yml`) builds, on every
`v*.*.*` tag:

| Artefact | Job | Proven by the workflow |
| --- | --- | --- |
| `.dmg` (macOS Apple Silicon) | `desktop` (macos-14) | Build, capability-gated sidecar smoke test |
| `.AppImage` + `.deb` (Linux x86_64, arm64) | `desktop` (ubuntu-22.04 / -arm) | Build, capability-gated sidecar smoke test |
| `.msi` + `.exe` (Windows x86_64) | `desktop` (windows-2022) | Build, capability-gated sidecar smoke test |
| CLI archives (all four platforms) | `cli` | `--version`, import, search, health, IPC smoke |
| `SHA256SUMS.txt` | `publish` | Checksums over every uploaded artefact |

Each desktop job fails if the bundled sidecar is missing `sqlcipher3`, `pypdf`,
`python-docx` or `keyring`, so a build that would ship a hollow "batteries
included" claim cannot be published.

What this does **not** prove: that the `.dmg`, `.AppImage`, `.deb`, `.msi` or
`.exe` starts on a machine without Python, Node or Rust installed, or that the
first-run wizard, SQLCipher unlock, PDF/DOCX extraction and dossier export work
in that environment. Those require a clean-machine test, recorded below when it
happens. Until then the matrix above stays "Unqualified" for Linux and Windows.

## What v2.0.0 actually published

| Expected | Published | Note |
| --- | --- | --- |
| `.dmg` (macOS arm64) | **No** | Both macOS jobs were cancelled while queued, before any step ran |
| macOS CLI archive | **No** | Same cancellation |
| `.AppImage`, `.deb` (Linux x86_64) | Yes | Built and capability-smoke-tested |
| `.AppImage`, `.deb` (Linux arm64) | Yes | Built and capability-smoke-tested |
| `.msi`, `.exe` (Windows x86_64) | Yes | Built and capability-smoke-tested |
| CLI archives (Linux x86_64, Linux arm64, Windows) | Yes | Built and smoke-tested |
| `SHA256SUMS.txt` | Yes | Covers every published file |

The release body is generated from the files that exist, so it names any pattern
the run did not produce. Reproduce the macOS gap by checking whether the
`desktop (macos-14)` and `cli (macos-14)` jobs executed at all: a cancelled
queued job is an infrastructure fact, not a passing test.

## Capability verification performed locally

Verified on macOS Apple Silicon against the v2.0.0 tree:

- `dispatch.py capabilities` reports `sqlcipher`, `pypdf`, `docx`, `keyring`,
  `ocr` (`tesseract`) and `pdf_page_rendering` (`pdftoppm`) status from the
  running interpreter, and the bundled-sidecar build refuses to publish when a
  required capability is missing.
- `preflight_check` returns every wizard badge plus free/total disk space, and
  degrades any missing tool to a warning with a copyable hint rather than an
  error.
- The OAuth2 loopback flow, MCP server, OCR path, streaming output and hybrid
  retrieval are covered by automated tests, but no live provider authorization
  or live model run is performed in CI.

## How to qualify a new platform

1. Install Python 3.12+, Node 22+, Rust, and the Tauri system prerequisites.
2. `python3 -m unittest discover -s tests -v` and record failures verbatim.
3. `mypy` and `python3 scripts/check_doc_fidelity.py`.
4. `python3 scripts/build_engine.py`, then in `frontend`: `npm ci` and
   `npm run tauri -- build --config src-tauri/tauri.bundle.conf.json`.
5. Launch the bundle, create an archive in a temporary directory, import
   `tests/fixtures/security_review/fictional-2023-03-14.eml`, search for
   `invoice`, verify integrity, then quit.
6. Confirm no `hb-engine` process survives the window closing.
7. `PYTHON=<interpreter with sqlcipher3> ./scripts/security_review_vectors.sh`.
8. Record the results in this file, including anything that failed.

## Known packaging limits

- Every bundle is unsigned and not notarized; Gatekeeper, SmartScreen and
  AppArmor/SELinux policies will warn. There is no auto-update and no crash
  reporting.
- `LSMinimumSystemVersion` is generated, not independently verified.
- The bundled sidecar is host-specific: build it on each target platform and
  architecture (the release workflow does exactly that).
- The Linux `.deb` declares its dependencies but has only been produced by CI.

## Known dependency advisory

Dependabot reports `GHSA-wrw7-89jp-8q8g` (unsoundness in `glib` iterator
implementations) against `glib` 0.18.5 in `src-tauri/Cargo.lock`. The patched
release is 0.20.0, which requires the GTK-rs 0.20 chain and therefore a Tauri
dependency upgrade, not a version pin.

`glib` enters the lock file through Tauri's GTK dependencies, which are compiled
only for Linux desktop builds. The qualified macOS Apple Silicon build does not
compile it, and no Linux desktop artifact is shipped or claimed.

An upgrade was attempted and is not possible from this repository:

```
$ cargo update -p glib --precise 0.20.0
error: failed to select a version for the requirement `glib = "^0.18"`
required by package `gtk v0.18.2`
... which satisfies dependency `gtk = "^0.18"` (locked to 0.18.2)
... of package `tauri v2.12.7`
```

`tauri 2.12.7` pins `gtk ^0.18`, so `glib` cannot move to the patched 0.20.0
without an upstream GTK-rs migration. The Dependabot alert is therefore
dismissed as `not_used` with that rationale, not as fixed. Re-check before any
Linux desktop packaging is attempted, and revisit when Tauri adopts GTK-rs 0.20
or later.
