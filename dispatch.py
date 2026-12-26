# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Honey Badger Universe LLC
"""HB Continuum CLI entry point.

The implementation lives in :mod:`hb_engine.dispatch`. This wrapper keeps
`python3 dispatch.py ...` and the PyInstaller entry contract unchanged.
"""
import sys

# Frozen engine launches this mode without opening or inspecting an archive.
if __name__ == '__main__' and sys.argv[1:] == ['--internal-pdf-worker']:
    from hb_engine.pdf_worker import main as _pdf_main
    raise SystemExit(_pdf_main())

from hb_engine import dispatch as _impl

if __name__ == '__main__':
    raise SystemExit(_impl.main(sys.argv[1:]))
sys.modules[__name__] = _impl
