"""The one TLS context every outgoing HTTPS call uses.

A Python installed from python.org ships without any certificate authorities until its "Install Certificates" step is
run, so a plain `ssl.create_default_context()` refuses every site's certificate there. Each place that opened a connection
used to work around that on its own (or turned verification off). This is the one place that does it, so a connection that
works in one part of Orchestrator works in all of them. Verification is always on: nothing here falls back to an
unverified context, and an unusable bundle fails the connection instead of weakening it.
"""
from __future__ import annotations

import ssl
from pathlib import Path

MACOS_BUNDLE = Path("/etc/ssl/cert.pem")


def _has_authorities(context: ssl.SSLContext) -> bool:
    return context.cert_store_stats().get("x509_ca", 0) > 0


def verified_context() -> ssl.SSLContext:
    """The system's trusted certificate authorities when Python has them; otherwise the `certifi` bundle, then macOS's own."""
    context = ssl.create_default_context()
    if _has_authorities(context):
        return context
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:  # certifi missing or unreadable: try the system's file before giving up
        pass
    if MACOS_BUNDLE.is_file():
        try:
            return ssl.create_default_context(cafile=str(MACOS_BUNDLE))
        except (OSError, ssl.SSLError):
            pass
    return context  # no authorities anywhere: connections fail verification, and the error says so
