"""The TLS settings every ingress connection uses."""

from __future__ import annotations

import ssl

from .model import SourceError


def context(ca_pem: str = "") -> ssl.SSLContext:
    """Verifies certificate and host name against the system's CAs, plus `ca_pem` when given."""
    ctx = ssl.create_default_context()
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    if ca_pem.strip():
        try:
            ctx.load_verify_locations(cadata=ca_pem)
        except (ssl.SSLError, ValueError, TypeError):
            raise SourceError("The CA certificate can't be read. It has to be in PEM format (BEGIN CERTIFICATE).") from None
        # Python also insists on extensions that home-made CAs often lack (an
        # authority key identifier). Chain, dates and host name are still checked.
        ctx.verify_flags &= ~ssl.VERIFY_X509_STRICT
    return ctx
