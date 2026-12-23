"""The HTTPS side of an EWS connection: exchangelib's Protocol without its global state.

exchangelib keeps connections in a cache for the whole process and takes its
certificate settings from a class attribute and the environment. Here every
account has its own Protocol, outside that cache, whose sessions carry the
account's own TLS context. So accounts with different CAs can run at the same
time, and a changed password is used at once.
"""

from __future__ import annotations

import ssl
from typing import Any

import httpx
import requests
from exchangelib.configuration import Configuration
from exchangelib.credentials import Credentials
from exchangelib.protocol import BaseProtocol, FailFast, Protocol
from exchangelib.transport import DEFAULT_HEADERS
from exchangelib.util import _get_retry_after
from requests.adapters import HTTPAdapter
from spnego.exceptions import SpnegoError

from .model import MAX_FILE_BYTES, TIMEOUT, AuthFailed, SourceError, Unavailable

# Largest answer that isn't an attachment: a page of the listing, or one mail's text.
MAX_ANSWER_BYTES = 64 * 2**20
# Base64 is a third larger, plus the XML around it.
_MAX_STREAM_BYTES = MAX_FILE_BYTES * 4 // 3 + 2**20
# An attachment's content starts within this. exchangelib keeps what comes before it, at many times its size.
_MAX_STREAM_HEAD = 2**20


class AnswerTooLarge(SourceError):
    pass


def tls_context(ca_certificate: str) -> ssl.SSLContext:
    """Always checks certificate and host name. With an own CA only that one is trusted."""
    if not ca_certificate.strip():
        # The same authorities as for every other connection of the app, SSL_CERT_FILE included.
        return httpx.create_ssl_context()
    if "PRIVATE KEY" in ca_certificate:
        raise SourceError("The own CA certificate contains a private key. Enter only the certificate")
    try:
        context = ssl.create_default_context(cadata=ca_certificate.strip() + "\n")
    except (ssl.SSLError, ValueError, TypeError):
        raise SourceError("The own CA certificate isn't valid PEM text") from None
    # Python's extra strictness about a certificate's form rejects many CAs that
    # companies made themselves. Signature, dates and host name are still checked.
    context.verify_flags &= ~ssl.VERIFY_X509_STRICT
    return context


class _Adapter(HTTPAdapter):
    """Uses one TLS context, whatever `verify` or REQUESTS_CA_BUNDLE say, and limits how much an answer can hold."""

    def __init__(self, context: ssl.SSLContext) -> None:
        self._context = context
        # One connection, as NTLM signs in the connection.
        super().__init__(pool_connections=1, pool_maxsize=1, max_retries=0, pool_block=True)

    def build_connection_pool_key_attributes(self, request, verify, cert=None):
        host, pool = super().build_connection_pool_key_attributes(request, True, None)
        return host, {**pool, "ssl_context": self._context}

    def cert_verify(self, conn, url, verify, cert):
        # requests would add its own authorities to the context here.
        conn.cert_reqs = "CERT_REQUIRED"

    def send(self, request, stream=False, timeout=None, verify=True, cert=None, proxies=None):
        response = super().send(request, stream=stream, timeout=timeout, proxies=proxies)
        _limit(response.raw, attachment=stream and response.status_code == 200)
        return response


def _limit(raw: Any, attachment: bool) -> None:
    """Count what is read from an answer, unpacked, and stop at the limit.

    On the object itself rather than with a wrapper: requests_ntlm needs the
    original one to bind the login to the server's certificate."""
    limit = _MAX_STREAM_BYTES if attachment else MAX_ANSWER_BYTES
    seen = 0
    head: bytes | None = b"" if attachment else None
    read, read_chunked = raw.read, raw.read_chunked

    def count(data: bytes) -> bytes:
        nonlocal seen, head
        seen += len(data)
        if head is not None:
            head += data
            if b"Content>" in head:
                head = None
        if seen > limit or (head is not None and len(head) > _MAX_STREAM_HEAD):
            raise AnswerTooLarge("The Exchange server's answer is too large")
        return data

    raw.read = lambda *args, **kwargs: count(read(*args, **kwargs))
    raw.read_chunked = lambda *args, **kwargs: (count(data) for data in read_chunked(*args, **kwargs))


class _Session(requests.Session):
    """Turns connection errors into ours, before exchangelib builds messages with the URL and headers from them."""

    def post(self, url, **kwargs):  # type: ignore[override]
        try:
            return super().post(url, **kwargs)
        except requests.exceptions.SSLError:
            raise SourceError(
                "The Exchange server's certificate can't be verified. Check the host name, or enter your own CA certificate"
            ) from None
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout, requests.exceptions.ChunkedEncodingError):
            raise Unavailable("The Exchange server can't be reached") from None
        except requests.exceptions.RequestException as exc:
            raise SourceError(f"The request to the Exchange server failed ({type(exc).__name__})") from None
        except PermissionError:  # requests_ntlm: a refusal instead of the login's next step
            raise AuthFailed("The Exchange server refused the login") from None
        except SpnegoError:
            raise SourceError("The NTLM sign-in with the Exchange server failed") from None
        except UnicodeEncodeError:  # its text quotes the password
            raise SourceError("Basic sign-in can't send this user name or password. Use NTLM") from None


class _Once(FailFast):
    """No retries: the next fetch is the retry, and repeating a wrong password locks accounts."""

    def __init__(self, auth: str) -> None:
        self._auth = auth

    def raise_response_errors(self, response: requests.Response) -> None:
        status = response.status_code
        # Before exchangelib's own rules, which take a 401 for a busy server when it closes the connection.
        if status == 401:
            offered = response.headers.get("www-authenticate", "").lower()
            schemes = ("ntlm", "negotiate") if self._auth == "ntlm" else ("basic",)
            if offered and not any(scheme in offered for scheme in schemes):
                raise SourceError(f"The Exchange server doesn't offer {'NTLM' if self._auth == 'ntlm' else 'Basic'} sign-in for EWS")
            raise AuthFailed("The Exchange server refused the login")
        if 300 <= status < 400:
            raise SourceError("The Exchange server redirects to another address. Enter the full EWS address as the server")
        if status in (429, 503):
            raise Unavailable("The Exchange server is busy", _get_retry_after(response))
        if status in (403, 404):
            raise SourceError(f"The Exchange server doesn't allow EWS at this address (HTTP {status})")
        if status in (502, 504):
            raise Unavailable(f"The Exchange server can't be reached (HTTP {status})")
        super().raise_response_errors(response)


class AccountProtocol(Protocol):
    TIMEOUT = TIMEOUT
    # Not a wait: exchangelib reports this as the server's wish when the server named no time.
    RETRY_WAIT = 0

    def __init__(self, config: Configuration, context: ssl.SSLContext) -> None:
        self._context = context
        super().__init__(config=config)

    def raw_session(self, prefix, **_):  # type: ignore[override]
        session = _Session()
        # Only the entered address, so nothing can be sent elsewhere or without TLS.
        session.adapters.clear()
        session.mount(prefix, _Adapter(self._context))
        session.headers.update(DEFAULT_HEADERS)
        session.headers["User-Agent"] = BaseProtocol.USERAGENT
        return session


def connect(url: str, username: str, password: str, auth: str, context: ssl.SSLContext) -> AccountProtocol:
    """A protocol of its own for one account. Doesn't connect yet."""
    config = Configuration(
        credentials=Credentials(username, password),
        service_endpoint=url,
        auth_type="NTLM" if auth == "ntlm" else "basic",
        retry_policy=_Once(auth),
        max_connections=1,
    )
    # type.__call__ passes by the metaclass, whose only job is the cache.
    return type.__call__(AccountProtocol, config, context)
