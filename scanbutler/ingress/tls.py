"""TLS for the ingress: always verified, with an own CA next to the system's where one is given."""

from __future__ import annotations

import ssl


def context(ca_pem: str = "") -> ssl.SSLContext:
    """The system's CAs, plus the certificates in `ca_pem`."""
    made = ssl.create_default_context()
    if ca_pem.strip():
        made.load_verify_locations(cadata=ca_pem)
    return made
