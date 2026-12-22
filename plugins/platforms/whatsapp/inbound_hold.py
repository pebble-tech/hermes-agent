"""Inbound WhatsApp messages the adapter took from the bridge and has not handed to the gateway yet.

WhatsApp never sends a message again once the bridge received it, so each one either reaches
``handle_message`` or an ERROR line counts it as lost. A message that a stop would drop is written to the
session's spool and replayed by the next connection.
"""
import itertools
import json
import logging
import os
import time
from collections.abc import Iterable
from pathlib import Path
from typing import Any, Optional

from gateway.platforms.helpers import hash_for_log
from hermes_constants import ensure_private_store

logger = logging.getLogger(__name__)

_STATUS_EVENTS = ("session_health", "delivery_status")  # a tuple: a malformed ``event`` may be unhashable


class InboundHold:
    def __init__(self, name: str, spool: Path, home: Optional[Path] = None):
        self._name, self._spool, self._home = name, spool, home
        self._arrivals = itertools.count()
        # id(raw) -> (raw, its spool file name, whether that file exists); the raw kept here pins the id.
        self._pending: dict[int, tuple[Any, str, bool]] = {}
        self._handing: dict[int, tuple[Any, str, bool]] = {}  # the same, inside a handle_message call
        self.reopen()

    def reopen(self) -> None:
        """A new bridge connection: replay what an earlier one spooled."""
        self.stopped = False
        self.ack: Any = 0  # id of the last poll response received; the bridge drops what it confirms
        self.spooled = True  # the spool may hold messages to replay

    def report_lost(self, count: int, reason: str, chat: Any = None) -> None:
        """Never the message or an exception's text: both can hold what the sender wrote."""
        logger.error("[%s] Lost %d inbound WhatsApp message(s): %s (chat %s)", self._name, count, reason, hash_for_log(chat))

    def accept(self, batch: Any) -> list[dict]:
        """Take over one poll response → its messages and status events. Synchronous, so the response is
        acknowledged only once all of it is held here."""
        if not isinstance(batch, list):
            raise TypeError("bridge poll response is not a list")
        items, malformed = [], 0
        for item in batch:
            if not isinstance(item, dict):
                malformed += 1
            elif item.get("event") == "poll_receipt":
                self.ack = item.get("id")
                if dropped := item.get("dropped"):
                    self.report_lost(dropped, "the bridge's queue was full")
                if unread := item.get("unread"):
                    self.report_lost(unread, "the bridge could not read them")
            else:
                if item.get("event") not in _STATUS_EVENTS:
                    self._take(item, f"{time.time_ns():020d}-{next(self._arrivals):06d}.json", False)
                items.append(item)
        if malformed:
            self.report_lost(malformed, "not a message object")
        return items

    def _take(self, raw: dict, file_name: str, on_disk: bool) -> None:
        self._pending[id(raw)] = (raw, file_name, on_disk)

    @property
    def handing(self) -> bool:
        return bool(self._handing)

    def hand(self, raws: Iterable[Any]) -> None:
        """``handle_message`` has these now: :meth:`keep` leaves them alone, or they would be handled twice."""
        self._handing.update((key, entry) for raw in raws if (entry := self._pending.pop(key := id(raw), None)))

    def take_back(self, raws: Iterable[Any]) -> None:
        """The hand-over was interrupted before the gateway accepted them."""
        self._pending.update((key, entry) for raw in raws if (entry := self._handing.pop(key := id(raw), None)))

    def copy(self, raws: Iterable[Any]) -> None:
        """Spool these while ``handle_message`` still has them; :meth:`release` removes the files if it finishes."""
        failed, reason = 0, ""
        for key in map(id, raws):
            raw, file_name, on_disk = self._handing.get(key, (None, "", True))
            if on_disk:
                continue
            try:
                self._write(file_name, raw)
                self._handing[key] = (raw, file_name, True)
            except (OSError, ValueError, TypeError) as exc:
                failed, reason = failed + 1, type(exc).__name__
                del self._handing[key]  # counted here, not again when the hand-over ends
        if failed:
            self._report_unsaved(failed, reason)

    def _report_unsaved(self, count: int, reason: str) -> None:
        self.report_lost(count, f"could not be saved for the next start, {reason}")

    def release(self, raws: Iterable[Any]) -> int:
        """These need no keeping any more → how many of them were still held."""
        entries = [entry for raw in raws
                   if (entry := self._pending.pop(id(raw), None) or self._handing.pop(id(raw), None))]
        for _raw, file_name, on_disk in entries:
            if on_disk:
                self._unlink(file_name)
        return len(entries)

    def lose(self, raw: dict, exc: Exception) -> None:
        """``raw`` failed with ``exc``: count it, unless a stop has already spooled it."""
        if self.release([raw]):
            self.report_lost(1, type(exc).__name__, raw.get("chatId"))

    def keep(self, raws: Optional[Iterable[Any]] = None) -> None:
        """Spool these (default: every message not handed over) for the next connection."""
        held = list(self._pending) if raws is None else [id(raw) for raw in raws]
        entries = [entry for key in held if (entry := self._pending.pop(key, None))]
        if not entries:
            return
        failed, reason = 0, ""
        for raw, file_name, on_disk in entries:
            try:
                if not on_disk:
                    self._write(file_name, raw)
            except (OSError, ValueError, TypeError) as exc:
                failed, reason = failed + 1, type(exc).__name__
        self.spooled = True
        if failed:
            self._report_unsaved(failed, reason)
        if len(entries) > failed:
            logger.info("[%s] Saved %d inbound message(s) for the next connection", self._name, len(entries) - failed)

    def replay(self) -> list[dict]:
        """Take the spooled messages back, oldest first. A file goes when its message is handed over."""
        self.spooled = False
        held = {file_name for _raw, file_name, _on_disk in (*self._pending.values(), *self._handing.values())}
        raws, corrupt = [], 0
        for path in sorted(self._spool.glob("*.json")):
            if path.name in held:
                continue
            try:
                raw = json.loads(path.read_text(encoding="utf-8-sig"))
                if not isinstance(raw, dict):
                    raise ValueError("not a message object")
            except (OSError, ValueError):
                corrupt += 1
                self._set_aside(path)
                continue
            self._take(raw, path.name, True)
            raws.append(raw)
        if corrupt:
            self.report_lost(corrupt, "saved copy unreadable, set aside as .bad")
        return raws

    def _write(self, file_name: str, raw: Any) -> None:
        # No fsync: the copy has to outlive this process, not the machine, and a stop has little time.
        ensure_private_store(self._spool, home=self._home)
        path = self._spool / file_name
        part = path.with_suffix(".part")
        with os.fdopen(os.open(part, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="ascii") as fh:
            json.dump(raw, fh)
        os.replace(part, path)

    def _unlink(self, file_name: str) -> None:
        try:
            (self._spool / file_name).unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("[%s] Could not remove a replayed message's file (%s); it is replayed again on the next "
                           "connection", self._name, type(exc).__name__)

    def _set_aside(self, path: Path) -> None:
        try:
            path.replace(path.with_suffix(".bad"))
        except OSError as exc:
            logger.warning("[%s] Could not set an unreadable saved message aside (%s)", self._name, type(exc).__name__)
