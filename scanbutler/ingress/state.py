"""What the ingress fetched already, in WORK_DIR/ingress/state.sqlite3.

An item is recorded once all of its documents are settled; until then every
delivered document is recorded on its own. A delivery is journaled before
its file gets its name (see deliver.finish), so that after a crash at any
point nothing is delivered twice and nothing is left out.
"""

from __future__ import annotations

import logging
import os
import shutil
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger(__name__)

# How an item ended.
DONE = "done"  # at least one document delivered, or delivered before
SKIPPED = "skipped"  # nothing in it to deliver
OLD = "old"  # there before the start date, in a source that lists no dates
FAILED = "failed"  # given up after several tries

NO_PDF = "no PDF attached"
NOTES_SHOWN = 20

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (name TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS accounts (
    id TEXT PRIMARY KEY, since TEXT, address TEXT, folders TEXT, floor TEXT,
    baseline INTEGER NOT NULL DEFAULT 0,
    last_fetch TEXT, last_success TEXT, error TEXT NOT NULL DEFAULT '', paused TEXT NOT NULL DEFAULT '',
    fetched INTEGER NOT NULL DEFAULT 0, skipped INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS items (
    account TEXT NOT NULL, key TEXT NOT NULL, message_id TEXT NOT NULL, outcome TEXT NOT NULL,
    name TEXT NOT NULL, note TEXT NOT NULL, at TEXT NOT NULL, PRIMARY KEY (account, key));
CREATE INDEX IF NOT EXISTS items_message ON items (account, message_id);
CREATE INDEX IF NOT EXISTS items_note ON items (account, at) WHERE note != '';
CREATE TABLE IF NOT EXISTS parts (account TEXT NOT NULL, key TEXT NOT NULL, part TEXT NOT NULL, PRIMARY KEY (account, key, part));
CREATE TABLE IF NOT EXISTS attempts (account TEXT NOT NULL, key TEXT NOT NULL, count INTEGER NOT NULL, PRIMARY KEY (account, key));
CREATE TABLE IF NOT EXISTS contents (target TEXT NOT NULL, sha256 TEXT NOT NULL, account TEXT NOT NULL, PRIMARY KEY (target, sha256));
CREATE TABLE IF NOT EXISTS pending (
    tmp TEXT PRIMARY KEY, path TEXT NOT NULL, account TEXT NOT NULL, key TEXT NOT NULL,
    part TEXT NOT NULL, target TEXT NOT NULL, sha256 TEXT NOT NULL);
PRAGMA user_version = 1;
"""
_BROKEN = (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB)


class StateLost(RuntimeError):
    """The database was broken and has been started anew; what is running must stop."""


@dataclass(frozen=True)
class Progress:
    start: datetime  # nothing older counts
    baseline: bool  # the first complete fetch is done


@dataclass(frozen=True)
class Pending:
    tmp: Path
    path: Path
    account: str
    key: str
    part: str
    target: str
    sha256: str


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class State:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.RLock()
        self._db: sqlite3.Connection | None = None
        # Goes up when the database had to be started anew.
        self.epoch = 0

    # ---- the file ----

    def _open(self, path: Path) -> sqlite3.Connection:
        path.parent.mkdir(parents=True, exist_ok=True)
        os.close(os.open(path, os.O_RDWR | os.O_CREAT, 0o600))
        # The default journal, not WAL: that needs shared memory, which a FUSE share may not have.
        db = sqlite3.connect(path, timeout=30, isolation_level=None, check_same_thread=False)
        try:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA synchronous = FULL")
            if (check := db.execute("PRAGMA quick_check(1)").fetchone()[0]) != "ok":
                raise _corrupt(check)
            db.executescript(_SCHEMA)
        except BaseException:
            db.close()
            raise
        return db

    def _start_anew(self) -> None:
        """Set a broken database aside. The new one says so (meta.reset_at) before it takes the
        name: without that, every account would be fetched from its start date again."""
        if self._db is not None:
            self._db.close()
            self._db = None
        aside = self.path.with_name(f"{self.path.name}.broken-{datetime.now():%Y%m%d-%H%M%S}")
        shutil.copyfile(self.path, aside)
        os.chmod(aside, 0o600)
        fresh = self.path.with_name(self.path.name + ".new")
        for leftover in (fresh, fresh.with_name(fresh.name + "-journal")):
            leftover.unlink(missing_ok=True)
        db = self._open(fresh)
        db.execute("INSERT INTO meta VALUES ('reset_at', ?)", (_now(),))
        db.close()
        # The broken one's journal would be played into the new file.
        self.path.with_name(self.path.name + "-journal").unlink(missing_ok=True)
        fresh.replace(self.path)
        self.epoch += 1
        log.error(
            "ingress state was damaged and has been started anew; accounts go on with what arrives from now on",
            extra={"file": self.path.name, "kept_as": aside.name},
        )

    @contextmanager
    def _use(self, write: bool = True) -> Iterator[sqlite3.Connection]:
        """The database, for one transaction."""
        with self._lock:
            try:
                if self._db is None:
                    self._db = self._open(self.path)
                db = self._db
                if write:
                    db.execute("BEGIN IMMEDIATE")
                try:
                    yield db
                    if write:
                        db.execute("COMMIT")
                except BaseException:
                    if db.in_transaction:
                        db.execute("ROLLBACK")
                    raise
            except sqlite3.DatabaseError as exc:
                if getattr(exc, "sqlite_errorcode", 0) & 0xFF not in _BROKEN:
                    raise
                self._start_anew()
                raise StateLost("The record of what was fetched was damaged and has been started anew") from exc

    def close(self) -> None:
        with self._lock:
            if self._db is not None:
                self._db.close()
                self._db = None

    def claim_reset(self, account_ids: list[str]) -> None:
        """After a database that was started anew: the accounts there are now begin with that moment."""
        with self._use() as db:
            row = db.execute("SELECT value FROM meta WHERE name = 'reset_at'").fetchone()
            if row is None:
                return
            # A fetch that was running may have noted its error already.
            db.executemany(
                "INSERT INTO accounts (id, floor) VALUES (?, ?) ON CONFLICT (id) DO UPDATE SET floor = excluded.floor",
                [(i, row["value"]) for i in account_ids],
            )
            db.execute("DELETE FROM meta WHERE name = 'reset_at'")

    # ---- accounts ----

    def ids(self) -> list[str]:
        with self._use(write=False) as db:
            return [row["id"] for row in db.execute("SELECT id FROM accounts")]

    def begin(self, account: str, since: datetime, address: str, folders: str) -> Progress:
        """Note the start of a fetch; says from when to read.

        Always from the account's start, not from the last fetch: an old mail
        can be put into a picked folder at any time.

        Another address is another mailbox: everything known goes. An earlier
        start or other folders: what was left out is looked at again, what was
        delivered stays known.
        """
        with self._use() as db:
            if db.execute("SELECT 1 FROM meta WHERE name = 'reset_at'").fetchone():
                raise StateLost("The record of what was fetched has been started anew")
            db.execute("INSERT OR IGNORE INTO accounts (id) VALUES (?)", (account,))
            row = db.execute("SELECT * FROM accounts WHERE id = ?", (account,)).fetchone()
            baseline, floor = bool(row["baseline"]), row["floor"]
            if row["since"] is not None:
                if row["address"] != address:
                    for table in ("items", "parts", "attempts"):
                        db.execute(f"DELETE FROM {table} WHERE account = ?", (account,))
                    baseline, floor = False, None
                elif (earlier := since < datetime.fromisoformat(row["since"])) or row["folders"] != folders:
                    db.execute("DELETE FROM items WHERE account = ? AND outcome != ?", (account, DONE))
                    baseline, floor = False, None if earlier else floor
            db.execute(
                "UPDATE accounts SET since = ?, address = ?, folders = ?, floor = ?, baseline = ?, last_fetch = ? WHERE id = ?",
                (since.isoformat(), address, folders, floor, baseline, _now(), account),
            )
        start = max(since, datetime.fromisoformat(floor)) if floor else since
        return Progress(start, baseline)

    def succeeded(self, account: str, complete: bool) -> None:
        """`complete`: everything the source listed is settled."""
        with self._use() as db:
            db.execute("UPDATE accounts SET last_success = ?, error = '', paused = '' WHERE id = ?", (_now(), account))
            if complete:
                db.execute("UPDATE accounts SET baseline = 1 WHERE id = ?", (account,))

    def stopped(self, account: str, error: str, paused: str = "") -> None:
        """A fetch that ended with an error. `paused`: the account's revision whose login was refused."""
        with self._use() as db:
            # The fetch may have ended before begin().
            db.execute("INSERT OR IGNORE INTO accounts (id) VALUES (?)", (account,))
            db.execute("UPDATE accounts SET error = ?, paused = ?, last_fetch = ? WHERE id = ?", (error, paused, _now(), account))

    def resume(self, account: str) -> None:
        with self._use() as db:
            db.execute("UPDATE accounts SET paused = '', error = '' WHERE id = ?", (account,))

    def status(self, account: str, notes: bool = True) -> dict:
        """`notes`: with what was left out; with many of them that takes a while."""
        with self._use(write=False) as db:
            row = db.execute("SELECT * FROM accounts WHERE id = ?", (account,)).fetchone()
            # Mails without a PDF can be many; they mustn't push out what failed.
            left_out = notes and db.execute(
                "SELECT at, name, note FROM items WHERE account = ? AND note != '' ORDER BY note = ?, at DESC, rowid DESC LIMIT ?",
                (account, NO_PDF, NOTES_SHOWN),
            ).fetchall()
        return {
            "last_fetch": row["last_fetch"] if row else None,
            "last_success": row["last_success"] if row else None,
            "error": row["error"] if row else "",
            "paused": row["paused"] if row else "",
            "fetched": row["fetched"] if row else 0,
            "skipped": row["skipped"] if row else 0,
            "baseline": bool(row and row["baseline"]),
            "notes": [dict(note) for note in left_out or ()],
        }

    def forget(self, account: str) -> None:
        """Remove everything about a deleted account, also which contents it delivered: set up again, it starts over."""
        for pending in self.pending(account):
            try:
                pending.tmp.unlink(missing_ok=True)
            except OSError:
                pass  # a hidden file; clean_leftovers() removes it later
        with self._use() as db:
            for table in ("items", "parts", "attempts", "contents", "pending"):
                db.execute(f"DELETE FROM {table} WHERE account = ?", (account,))
            db.execute("DELETE FROM accounts WHERE id = ?", (account,))

    # ---- items ----

    def known(self, account: str, key: str, place: str = "") -> bool:
        """`place`: the item in the folder it is in now, see settle()."""
        with self._use(write=False) as db:
            return db.execute("SELECT 1 FROM items WHERE account = ? AND key IN (?, ?)", (account, key, place or key)).fetchone() is not None

    def delivered(self, account: str, key: str, message_id: str) -> bool:
        """Whether this mail or file delivered something before, maybe from another folder.

        Only then: a rule may skip a mail in one folder and take its copy in another.
        """
        with self._use(write=False) as db:
            # Two lookups: with an OR, SQLite reads all of the account's items.
            found = db.execute(
                "SELECT 1 FROM items WHERE account = ? AND key = ? AND outcome = ? UNION ALL "
                "SELECT 1 FROM items WHERE account = ? AND message_id = ? AND message_id != '' AND outcome = ? LIMIT 1",
                (account, key, DONE, account, message_id, DONE),
            )
            return found.fetchone() is not None

    def settle(
        self, account: str, key: str, outcome: str, message_id: str = "", name: str = "", note: str = "", place: str = ""
    ) -> None:
        """Record an item for good; `name` and `note` tell the status page what was left out and why.

        A skipped one is recorded under its `place`: moved to another folder, it is looked at again.
        """
        recorded = place or key if outcome == SKIPPED else key
        with self._use() as db:
            db.execute("INSERT OR REPLACE INTO items VALUES (?, ?, ?, ?, ?, ?, ?)", (account, recorded, message_id, outcome, name, note, _now()))
            db.execute("DELETE FROM parts WHERE account = ? AND key = ?", (account, key))
            db.execute("DELETE FROM attempts WHERE account = ? AND key = ?", (account, key))
            if note:
                db.execute("UPDATE accounts SET skipped = skipped + 1 WHERE id = ?", (account,))

    def failed(self, account: str, key: str) -> int:
        """Count a fetch that couldn't read the item; how many there were."""
        with self._use() as db:
            db.execute(
                "INSERT INTO attempts VALUES (?, ?, 1) ON CONFLICT (account, key) DO UPDATE SET count = count + 1", (account, key)
            )
            return db.execute("SELECT count FROM attempts WHERE account = ? AND key = ?", (account, key)).fetchone()["count"]

    # ---- deliveries ----

    def parts(self, account: str, key: str) -> set[str]:
        """The documents of an item that isn't settled yet which were delivered."""
        with self._use(write=False) as db:
            return {row["part"] for row in db.execute("SELECT part FROM parts WHERE account = ? AND key = ?", (account, key))}

    def has_content(self, target: str, sha256: str) -> bool:
        with self._use(write=False) as db:
            return db.execute("SELECT 1 FROM contents WHERE target = ? AND sha256 = ?", (target, sha256)).fetchone() is not None

    def part_done(self, account: str, key: str, part: str) -> None:
        """A document that needs no delivery: the same content was delivered before."""
        with self._use() as db:
            db.execute("INSERT OR IGNORE INTO parts VALUES (?, ?, ?)", (account, key, part))

    def journal(self, pending: Pending) -> None:
        row = (str(pending.tmp), str(pending.path), pending.account, pending.key, pending.part, pending.target, pending.sha256)
        with self._use() as db:
            db.execute("INSERT OR REPLACE INTO pending VALUES (?, ?, ?, ?, ?, ?, ?)", row)

    def arrived(self, pending: Pending) -> None:
        """The journaled file has its name: the document counts as delivered."""
        with self._use() as db:
            db.execute("DELETE FROM pending WHERE tmp = ?", (str(pending.tmp),))
            db.execute("INSERT OR IGNORE INTO parts VALUES (?, ?, ?)", (pending.account, pending.key, pending.part))
            db.execute("INSERT OR IGNORE INTO contents VALUES (?, ?, ?)", (pending.target, pending.sha256, pending.account))
            db.execute("UPDATE accounts SET fetched = fetched + 1 WHERE id = ?", (pending.account,))

    def pending(self, account: str | None = None) -> list[Pending]:
        with self._use(write=False) as db:
            rows = db.execute("SELECT * FROM pending WHERE ? IS NULL OR account = ?", (account, account)).fetchall()
        return [Pending(Path(r["tmp"]), Path(r["path"]), r["account"], r["key"], r["part"], r["target"], r["sha256"]) for r in rows]


def _corrupt(text: str) -> sqlite3.DatabaseError:
    error = sqlite3.DatabaseError(text[:200])
    error.sqlite_errorcode = sqlite3.SQLITE_CORRUPT
    return error
