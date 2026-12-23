# SPDX-License-Identifier: GPL-3.0-only
"""Use verified TLS for mailbox connections and OAuth token exchange."""
import os
import ssl
import sys
from pathlib import Path


def context():
    # Frozen macOS Python may point at an absent build-machine CA directory.
    # Use the OS-maintained CA bundle, respecting an explicit environment override.
    if (sys.platform == 'darwin' and getattr(sys, 'frozen', False)
            and not os.environ.get('SSL_CERT_FILE') and not os.environ.get('SSL_CERT_DIR')
            and Path('/etc/ssl/cert.pem').is_file()):
        return ssl.create_default_context(cafile='/etc/ssl/cert.pem')
    return ssl.create_default_context()
