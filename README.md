# HB Continuum

![HB Continuum](hb-classic-banner.svg)

<!-- hbu-portfolio-badges -->
[![Ci](https://github.com/HoneyBadgerUniverseLLC/HB_Continuum/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/HoneyBadgerUniverseLLC/HB_Continuum/actions/workflows/ci.yml) [![Release](https://img.shields.io/github/v/release/HoneyBadgerUniverseLLC/HB_Continuum?include_prereleases)](https://github.com/HoneyBadgerUniverseLLC/HB_Continuum/releases) [![License](https://img.shields.io/github/license/HoneyBadgerUniverseLLC/HB_Continuum)](https://github.com/HoneyBadgerUniverseLLC/HB_Continuum/blob/main/LICENSE)
<!-- /hbu-portfolio-badges -->

[Project Wiki](https://github.com/HoneyBadgerUniverseLLC/HB_Continuum/wiki)

A local archive for email, documents and personal records. Keep copies of the originals, search them and organize research without depending on a cloud service. Encryption is available; local AI is optional.

## Getting started

[Download v2.5.1](https://github.com/HoneyBadgerUniverseLLC/HB_Continuum/releases/tag/v2.5.1) for Linux or Windows. Verify downloads against `SHA256SUMS.txt`. No macOS bundle was published for this release; see the source build instructions. Bundles are unsigned.

From a checkout with Python 3.12+ and SQLite FTS5:

```sh
python3 dispatch.py --version
python3 dispatch.py --archive ~/HB_Continuum_Archive import sample.eml
python3 dispatch.py --archive ~/HB_Continuum_Archive search invoice
```

Keep independent backups. Hashes detect changes, not authenticity. Exports and files outside the encrypted archive may remain plaintext. Read the security notes before migrating data.

[Tutorial](docs/TUTORIAL.md) | [CLI and build reference](docs/QUICK_REFERENCE.md) | [Installation](docs/PACKAGING.md) | [Encryption](docs/ENCRYPTION.md) | [Security](SECURITY.md) | [Platform testing](PLATFORM_QUALIFICATION.md) | [Roadmap](docs/ROADMAP.md)

Honey Badger Universe LLC. [GPL-3.0-only](LICENSE). Prior MIT releases retain their original license rights. Copyright (c) 2026 Honey Badger Universe LLC.

[Contributor guidance](AGENTS.md) | [Community conduct](CODE_OF_CONDUCT.md)
