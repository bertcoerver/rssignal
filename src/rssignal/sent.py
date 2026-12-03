"""What rssignal sent lately, so a message can be edited or deleted afterwards.

Signal names a message by the moment its sender stamped it: an edit, or a
"delete for everyone", is a new message that points at that timestamp. signal-cli
hands the timestamp back when it sends and cannot be asked for it later — it
never reads back what it sent — so whoever wants to change a message tomorrow has
to write the timestamp down today. This is where it is written down, with enough
of the message beside it (who it went to, what it said, what asked for it) to
pick the right one out of a list.

Every message is noted by :func:`rssignal.signal_cli.send_msg`, the one place
they all pass, so the record does not depend on who was sending: a feed, the
panel, the send API, the command line.

Kept for :data:`KEEP_DAYS` and no longer. That is also how long a group
rssignal made keeps its messages (see
:data:`rssignal.signal_cli.GROUP_EXPIRATION_SECONDS`), and far longer than
Signal lets a message be changed — see :data:`CHANGE_WINDOW`.

Like :mod:`rssignal.pending`, nothing in here that *writes* is allowed to raise:
a message that went out and could not be noted is a message that cannot be
edited later, never a reason to report the send as failed.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time

from . import cache

# Where the record lives. Beside the cache unless ``RSSIGNAL_SENT`` moves it.
SENT_ENV = "RSSIGNAL_SENT"
DEFAULT_SENT_NAME = "sent.json"

KEEP_DAYS = 7

# How long after sending Signal still takes an edit or a delete-for-everyone.
# Signal's own apps stop offering either after a day, and the apps receiving one
# ignore it when the message it points at is older than that (plus some slack
# for clocks). Sending one anyway would report success for something nobody
# sees, so rssignal refuses instead.
CHANGE_WINDOW = 24 * 60 * 60

# How often one message can be edited. Signal's apps stop offering "Edit" on a
# message that has been edited this many times; what an app receiving an
# eleventh edit does with it is not something to find out on somebody's phone.
# The count is kept per message (``edits``), so it is only as good as this
# record: an edit made around rssignal is not counted.
MAX_EDITS = 10

_lock = threading.Lock()


def path() -> str:
    """Where the record is, honouring :data:`SENT_ENV`."""
    override = os.environ.get(SENT_ENV, "").strip()
    if override:
        return os.path.expanduser(override)
    return os.path.join(os.path.dirname(cache.path()), DEFAULT_SENT_NAME)


def record(
    *,
    timestamp: int | None,
    recipient: str,
    text: str,
    via: str = "",
    tag: str = "",
    attachments: int = 0,
    preview: bool = False,
    voice_note: bool = False,
) -> None:
    """Note a message that has just gone out.

    ``timestamp`` is Signal's name for it, in milliseconds, or ``None`` when
    signal-cli's answer did not carry one — the message is still listed, and
    simply cannot be changed. ``via`` is what asked for it (``feed``, ``api``,
    ``gui``, ``signal-cli-rest-api``, ``cli``); ``tag`` is the sender's own name
    for it, to find it by later.
    """
    entry = {
        "timestamp": timestamp,
        "at": time.time(),
        "recipient": recipient,
        "text": text,
        "via": via,
        "tag": tag,
        "attachments": attachments,
        "preview": preview,
        "voice_note": voice_note,
        "edited": None,
        "edits": 0,
        "deleted": None,
    }
    with _lock:
        entries = _read()
        entries.append(entry)
        _write(entries)


def recent(days: float = KEEP_DAYS) -> list[dict]:
    """The messages of the last ``days`` days, newest first."""
    cutoff = time.time() - days * 24 * 60 * 60
    with _lock:
        entries = [e for e in _read() if e["at"] >= cutoff]
    return sorted(entries, key=lambda e: e["at"], reverse=True)


def find(
    *, timestamp: int | None = None, tag: str = "", recipient: str | None = None
) -> dict | None:
    """The message with this ``timestamp``, or the newest one tagged ``tag``.

    ``recipient`` narrows either: the same tag may be in use in two groups. A
    deleted message is never what a tag finds — the tag has moved on to
    whatever was sent under it before.
    """
    for entry in recent():
        if recipient is not None and entry["recipient"] != recipient:
            continue
        if timestamp is not None:
            if entry["timestamp"] == timestamp:
                return entry
        elif tag and entry["tag"] == tag and not entry["deleted"]:
            return entry
    return None


def changeable(entry: dict) -> bool:
    """Whether Signal would still take an edit or a delete of ``entry``."""
    return bool(
        entry.get("timestamp")
        and not entry.get("deleted")
        and time.time() - entry["at"] < CHANGE_WINDOW
    )


def edits_left(entry: dict) -> int:
    """How many more times ``entry`` can be edited: see :data:`MAX_EDITS`."""
    return max(0, MAX_EDITS - int(entry.get("edits") or 0))


def mark_edited(timestamp: int, recipient: str, text: str) -> None:
    """Note that the message now reads ``text``."""
    _update(timestamp, recipient, lambda e: e.update(text=text, edited=time.time(), edits=e["edits"] + 1))


def mark_deleted(timestamp: int, recipient: str) -> None:
    """Note that the message was deleted for everyone."""
    _update(timestamp, recipient, lambda e: e.update(deleted=time.time()))


def _update(timestamp: int, recipient: str, change) -> None:
    with _lock:
        entries = _read()
        for entry in entries:
            if entry["timestamp"] == timestamp and entry["recipient"] == recipient:
                change(entry)
                _write(entries)
                return


def _read() -> list[dict]:
    """Every usable entry in the file. Call under ``_lock``."""
    try:
        with open(path(), encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError):
        return []  # Missing, unreadable, or garbage: nothing is remembered.
    if not isinstance(raw, list):
        return []
    entries = []
    for item in raw:
        if not isinstance(item, dict) or not isinstance(item.get("at"), (int, float)):
            continue
        try:
            entries.append({
                "timestamp": item.get("timestamp") if isinstance(item.get("timestamp"), int) else None,
                "at": item["at"],
                "recipient": str(item.get("recipient") or ""),
                "text": str(item.get("text") or ""),
                "via": str(item.get("via") or ""),
                "tag": str(item.get("tag") or ""),
                "attachments": int(item.get("attachments") or 0),
                "preview": bool(item.get("preview")),
                "voice_note": bool(item.get("voice_note")),
                "edited": item.get("edited") if isinstance(item.get("edited"), (int, float)) else None,
                "edits": int(item.get("edits") or 0),
                "deleted": item.get("deleted") if isinstance(item.get("deleted"), (int, float)) else None,
            })
        except (TypeError, ValueError):
            continue  # One mangled entry is not a reason to forget the rest.
    return entries


def _write(entries: list[dict]) -> None:
    """Replace the file, dropping what is older than :data:`KEEP_DAYS`.

    Written beside the real file and renamed over it, so a process killed
    mid-write leaves the previous record rather than half of this one.
    """
    cutoff = time.time() - KEEP_DAYS * 24 * 60 * 60
    keep = [e for e in entries if e["at"] >= cutoff]
    target = path()
    try:
        os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(target) or ".", prefix=".sent-", suffix=".json")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(keep, fh, ensure_ascii=False)
            os.replace(tmp, target)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    except (OSError, TypeError, ValueError):
        return
