"""Name lookups that survive a DNS server answering NXDOMAIN for one address family.

Some local DNS servers (AdGuard Home with a rewrite that only has an IPv4
address, among others) answer the AAAA query for a local name with NXDOMAIN
instead of an empty NOERROR. glibc takes the A record anyway; musl, which the
Alpine image uses, reads the NXDOMAIN as "this name doesn't exist" and fails
the whole lookup. Every HTTP client asks for both families (AF_UNSPEC), so
Paperless, the webhooks and the providers became unreachable by name.

`install()` wraps `socket.getaddrinfo`: when an AF_UNSPEC lookup says the name
doesn't exist, it asks once for IPv4 and once for IPv6 alone and returns
what answers. Names that really don't exist still fail with the first error.
"""

from __future__ import annotations

import socket

_original = socket.getaddrinfo
_NOT_FOUND = {socket.EAI_NONAME, getattr(socket, "EAI_NODATA", socket.EAI_NONAME)}


def getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):  # noqa: A002 - socket's own signature
    try:
        return _original(host, port, family, type, proto, flags)
    except socket.gaierror as exc:
        if family != socket.AF_UNSPEC or exc.errno not in _NOT_FOUND:
            raise
        for single in (socket.AF_INET, socket.AF_INET6):
            try:
                return _original(host, port, single, type, proto, flags)
            except socket.gaierror:
                continue
        raise


def install() -> None:
    """Route every lookup in this process through `getaddrinfo` above; safe to call twice."""
    socket.getaddrinfo = getaddrinfo
