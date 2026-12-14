"""Shared pause after a provider's account refused work (e.g. spending limit).

All workers use the same account per provider, so one refusal pauses every
input that calls that provider; inputs that use only the other one go on.
Files stay in their inboxes. Every `retry_seconds` exactly one worker may try
one file as a probe: if the account answers normally again, processing resumes.

A provider whose key or model was refused at start is held instead (hold()):
paused with no probes, until the service starts again with other settings.
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timezone

from .provider import NAMES, ApiLimitError, ApiUnavailable

log = logging.getLogger(__name__)


def _now_utc() -> str:
    """The time now in UTC, to the second, with Z."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _find(exc: BaseException, kind: type) -> BaseException | None:
    seen = set()
    while exc is not None and id(exc) not in seen:
        if isinstance(exc, kind):
            return exc
        seen.add(id(exc))
        exc = exc.__cause__ or exc.__context__
    return None


def limit_error_in(exc: BaseException) -> BaseException | None:
    """The ApiLimitError behind `exc`, following the cause/context chain."""
    return _find(exc, ApiLimitError)


def unavailable_error_in(exc: BaseException) -> BaseException | None:
    """The ApiUnavailable behind `exc` (an outage, not a bad file), if any."""
    return _find(exc, ApiUnavailable)


class PauseGate:
    def __init__(self, retry_seconds: float, clock=time.monotonic, provider: str = "mistral") -> None:
        self.name = NAMES.get(provider, provider)
        self.retry_seconds = retry_seconds
        self._clock = clock
        self._lock = threading.Lock()
        self._reason: str | None = None
        self._since: str | None = None
        self._next_probe = 0.0
        self._probing = False
        self._held = False

    @property
    def paused(self) -> bool:
        with self._lock:
            return self._reason is not None

    def status(self) -> dict:
        with self._lock:
            return {"paused": self._reason is not None, "pause_reason": self._reason, "paused_since": self._since}

    def may_process(self) -> bool:
        """True when a worker may start a file; while paused, at most one probe at a time."""
        with self._lock:
            if self._reason is None:
                return True
            if self._held or self._probing or self._clock() < self._next_probe:
                return False
            self._probing = True
        log.info("pause probe: trying one file")
        return True

    @property
    def held(self) -> str | None:
        """The reason when held (see hold()), else None."""
        with self._lock:
            return self._reason if self._held else None

    def hold(self, reason: str) -> None:
        """Paused until the next start: the key or model was refused at start.

        No probe: one would only fail again, and with an unknown model it
        would move a good file to failed/. Nothing lifts it but a restart.
        """
        with self._lock:
            self._held = True
            self._reason = reason[:300]
            self._since = _now_utc()
        log.error(f"processing held: {self.name} refused at start", extra={"reason": reason[:300]})

    def pause(self, reason: str) -> None:
        with self._lock:
            if self._held:
                return
            first = self._reason is None
            self._reason = reason[:300]
            if first:
                self._since = _now_utc()
            self._next_probe = self._clock() + self.retry_seconds
            self._probing = False
        log.error(
            f"processing paused: {self.name} refused the account (spending limit, quota or API key)" if first
            else "still paused: probe refused again",
            extra={"error": reason[:300], "retry_minutes": round(self.retry_seconds / 60, 1)},
        )

    def skip_probe(self) -> None:
        """The probe file said nothing about the account (e.g. it was empty); let another one try."""
        with self._lock:
            self._probing = False

    def done(self) -> None:
        """A file finished without a limit error: the account works again."""
        with self._lock:
            if self._held:
                return
            was_paused = self._reason is not None
            self._reason, self._since, self._probing = None, None, False
        if was_paused:
            log.info("processing resumed")


class PauseGates:
    """One gate per provider; an input waits on the gates of the providers it calls."""

    def __init__(self, gates: dict[str, PauseGate]) -> None:
        self._gates = gates

    @classmethod
    def per_provider(cls, retry_seconds: float) -> "PauseGates":
        return cls({provider: PauseGate(retry_seconds, provider=provider) for provider in NAMES})

    @classmethod
    def shared(cls, gate: PauseGate) -> "PauseGates":
        """Every provider behind the same gate (tests)."""
        return cls({provider: gate for provider in NAMES})

    def of(self, providers) -> list[PauseGate]:
        return list({id(gate): gate for gate in (self._gates[p] for p in providers if p in self._gates)}.values())

    def get(self, provider: str) -> PauseGate:
        return self._gates.get(provider) or next(iter(self._gates.values()))

    def held(self, provider: str) -> str | None:
        """Why `provider` is held since the start (see PauseGate.hold()), else None."""
        return self.get(provider).held

    def status(self) -> dict:
        """As PauseGate.status, over all providers: paused if any one is."""
        paused = [status for gate in self.of(self._gates) if (status := gate.status())["paused"]]
        if not paused:
            return {"paused": False, "pause_reason": None, "paused_since": None}
        if len(paused) == 1:
            return paused[0]
        return {
            "paused": True,
            "pause_reason": "; ".join(status["pause_reason"] for status in paused),
            "paused_since": min(status["paused_since"] for status in paused),
        }
