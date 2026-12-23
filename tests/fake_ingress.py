"""An account kind for the ingress tests: a mailbox or a folder in memory."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from scanbutler.ingress.model import Attachment, Field, Item, MailBody, Ref, mail_id
from scanbutler.ingress.sources import Kind

FIELDS = (
    Field("server", "Server", address=True, identity=True),
    Field("user", "User", address=True, identity=True),
    Field("mode", "Mode", required=False, choices=(("a", "A"), ("b", "B")), default="a"),
    Field("password", "Password", secret=True),
    Field("extra", "Second password", secret=True, required=False),
    Field("gate", "Gate", address=True, required=False),
)

NOW = datetime.now(timezone.utc).replace(microsecond=0)


def ago(**delta) -> datetime:
    return NOW - timedelta(**delta)


def pdf(text: str) -> bytes:
    return b"%PDF-1.7\n" + text.encode() + b"\n%%EOF\n"


class Mailbox:
    """What the server holds, and what the sources were asked."""

    def __init__(self) -> None:
        self.items: list[Item] = []
        self.dated = True  # the listing says the dates
        self.asked: list[datetime] = []
        self.loaded: list[str] = []
        self.read: list[str] = []
        self.closed = 0
        self.fail: Exception | None = None  # the listing
        self.fail_load: dict[str, Exception] = {}
        self.fail_read: dict[str, Exception] = {}
        self.on_refs = lambda account, save_secret: None

    def add(self, key: str, *files: tuple[str, bytes], date=None, sender="Shop <shop@example.com>", subject="Your order", folder="INBOX", message_id="", body=True, size=None) -> None:
        date = date or ago(minutes=5)

        def reader(name, data):
            def read():
                self.read.append(name)
                if name in self.fail_read:
                    raise self.fail_read[name]
                return data

            return read

        self.items.append(
            Item(
                Ref(key, folder, date if self.dated else None),
                date,
                tuple(Attachment(str(n), name, reader(name, data), size or len(data)) for n, (name, data) in enumerate(files)),
                sender,
                "me@example.com",
                subject,
                mail_id(message_id, sender, subject, ""),
                (lambda: MailBody(text="Hello")) if body else None,
            )
        )

    def kind(self) -> Kind:
        box = self

        class FakeSource:
            def __init__(self, account, save_secret):
                self.account, self.save_secret = account, save_secret

            def folders(self):
                if box.fail:
                    raise box.fail
                return ["INBOX", "Bills"]

            def refs(self, since):
                box.asked.append(since)
                box.on_refs(self.account, self.save_secret)
                for item in list(box.items):
                    if item.ref.date is None or item.ref.date >= since:
                        yield item.ref
                if box.fail:
                    raise box.fail

            def load(self, ref):
                box.loaded.append(ref.key)
                if ref.key in box.fail_load:
                    raise box.fail_load[ref.key]
                return next(item for item in box.items if item.ref is ref)

            def close(self):
                box.closed += 1

        return Kind("Fake", lambda: (FIELDS, FakeSource))
