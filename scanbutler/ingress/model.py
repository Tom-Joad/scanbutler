"""What the parts of the ingress share: accounts, items, sources and their errors."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol

# Input names (config.Profile.name) a document can be delivered to. Not
# "stacks": it would split the file into documents.
TARGETS = ("paperless", "paperless-2", "scanner")
# A rule's or an account's target that means "leave it".
SKIP = "skip"

# One file larger than this is skipped with a note, whatever the source.
MAX_FILE_BYTES = 200 * 2**20
# Seconds a source waits for its server.
TIMEOUT = 60

MAIL_KINDS = ("exchange-online", "outlook", "exchange", "imap", "pop")
CLOUD_KINDS = ("onedrive", "google-drive", "nextcloud")
KINDS = MAIL_KINDS + CLOUD_KINDS


# ---- errors --------------------------------------------------------------
# Their text is shown on the web interface and logged: never a password, a
# token or a mail's content.


class SourceError(RuntimeError):
    """The account can't be read as it is set up (an unknown folder, a refused permission).

    Shown on the status page and tried again with the next fetch."""


class AuthFailed(SourceError):
    """The server refused the login. The account pauses until someone changes
    or resumes it: a mail server may lock a mailbox after a few wrong tries."""


class Unavailable(SourceError):
    """The server can't be reached or is busy; tried again with the next fetch.

    `retry_after`: seconds the server asked to wait, if it said so."""

    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class ItemError(SourceError):
    """This one mail or file can't be read; the others can. Tried a few times, then skipped with a note."""


# ---- accounts ------------------------------------------------------------


@dataclass(frozen=True)
class Field:
    """One setting of an account kind; the web interface builds its form from these."""

    name: str
    label: str
    hint: str = ""
    secret: bool = False  # kept in Account.secrets, never shown again
    required: bool = True
    # Where the secrets are sent (server, port, user): changing it needs the secrets again.
    address: bool = False
    # Which mailbox or storage it is: with another value, everything there is new.
    identity: bool = False
    choices: tuple[tuple[str, str], ...] = ()  # (value, label)
    default: str = ""
    multiline: bool = False


@dataclass
class Rule:
    """Every condition that is filled in must match; the first matching rule decides.

    Conditions compare without case. With `*` or `?` they are patterns for the
    whole text, otherwise the text only has to appear somewhere in it."""

    target: str  # one of TARGETS, or SKIP
    folder: str = ""
    sender: str = ""  # against "Name <address>"
    subject: str = ""
    filename: str = ""


@dataclass
class Account:
    id: str  # 16 hex digits
    name: str
    kind: str  # one of KINDS
    enabled: bool = True
    settings: dict[str, str] = field(default_factory=dict)  # the kind's Fields that are no secrets
    # The secret Fields, and what a source keeps itself (a refresh token).
    secrets: dict[str, str] = field(default_factory=dict, repr=False)
    folders: list[str] = field(default_factory=list)  # empty: the inbox (mail) or the root folder (cloud)
    since: str = ""  # ISO time with zone; nothing older is fetched
    interval_minutes: int = 10
    limit: int = 50  # documents per fetch
    whole_mail: bool = False  # the mail's text as a PDF too
    default_target: str = SKIP
    rules: list[Rule] = field(default_factory=list)
    exclude: list[str] = field(default_factory=list)  # file names never fetched, matched like Rule.filename

    @property
    def mail(self) -> bool:
        return self.kind in MAIL_KINDS


# ---- what a source returns -----------------------------------------------


@dataclass(frozen=True)
class Ref:
    """A mail or file as the source lists it, before it is read.

    `key` names it for good within its account (at most 500 characters): the
    same mail has the same key in every later fetch. `date` is when it was
    received or changed, where the listing says so without extra requests."""

    key: str
    folder: str = ""
    date: datetime | None = None  # with a time zone
    data: Any = None  # the source's own


@dataclass(frozen=True)
class Attachment:
    """A file; `read` loads it only when it is wanted.

    `read` raises ItemError when the file is larger than MAX_FILE_BYTES, and
    checks that while loading rather than afterwards where it can."""

    key: str  # unique and stable within the item
    name: str  # as sent, not made safe
    read: Callable[[], bytes]
    size: int | None = None
    content_type: str = ""


@dataclass(frozen=True)
class MailBody:
    """The mail's text; `html` is empty when it only has plain text.

    `images`: pictures inside the mail by Content-ID, without the angle brackets, as (type, bytes)."""

    text: str = ""
    html: str = ""
    images: dict[str, tuple[str, bytes]] = field(default_factory=dict)


@dataclass(frozen=True)
class Item:
    """One mail with its attachments, or one file of a cloud folder (one attachment, no subject)."""

    ref: Ref
    date: datetime  # with a time zone
    attachments: tuple[Attachment, ...] = ()
    sender: str = ""  # "Name <address>"
    recipients: str = ""
    subject: str = ""
    # Same for the same mail in another folder (mail_id()); "" when unknown.
    message_id: str = ""
    body: Callable[[], MailBody] | None = None  # None: not a mail


class Source(Protocol):
    """One account's connection. Reads only: never moves, deletes or marks anything.

    A source module has FIELDS (its kinds' settings) and a class whose
    constructor takes `(account, save_secret)`; `save_secret(name, value)`
    stores a secret the source renewed, such as a refresh token. The
    constructor doesn't connect. Used by one thread at a time."""

    def folders(self) -> list[str]:
        """Every folder that can be picked, without spam and trash. Connects and logs in, so it is also the connection test."""

    def refs(self, since: datetime) -> Iterator[Ref]:
        """What the account's folders hold since then, oldest first where the server can sort.

        A source that can't tell the date from the listing returns everything
        with `date` None. Spam and trash are left out even when picked."""

    def load(self, ref: Ref) -> Item:
        """The mail's headers and its list of attachments; files are read later, by Attachment.read()."""

    def close(self) -> None: ...


SaveSecret = Callable[[str, str], None]


def is_pdf(attachment: Attachment) -> bool:
    """Whether to fetch it: by name or type; the content is checked after reading."""
    return attachment.name.lower().endswith(".pdf") or attachment.content_type.lower().split(";")[0].strip() in (
        "application/pdf",
        "application/x-pdf",
    )


def mail_id(message_id: str, sender: str, subject: str, sent: str) -> str:
    """Item.message_id from the mail's own headers; "" without a Message-ID.

    More than the Message-ID alone, because some shop systems use one for
    several mails. `sent` is the Date header as an ISO time in UTC, or ""."""
    import hashlib

    if not message_id.strip():
        return ""
    joined = "\0".join(part.strip() for part in (message_id, sender, subject, sent))
    return hashlib.sha256(joined.encode("utf-8", "surrogatepass")).hexdigest()
