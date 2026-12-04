"""Commands: a ``/word`` somebody writes in Signal, handed on to something else.

rssignal publishes to Signal and, for the most part, reads nothing back. This
is the one exception. The ``signal-cli jsonRpc`` process that ``rssignal serve``
keeps reports every message the account receives; with :data:`URL_ENV` set,
those that contain a command — a word that starts with a slash, ``/garbage`` —
are posted there as JSON, one request per command::

    {"command": "garbage", "text": "/garbage please", "from": "+31600000000",
     "from_name": "Bert", "to": "group:AbC…=", "group": "🏡 Home",
     "timestamp": 1733222000000}

``to`` is where an answer belongs, in the form ``/api/send`` takes: the group
the message was written in, or the other end of a one-to-one chat. Whatever
gets the request decides what the command means; rssignal knows none of them.
Under Home Assistant the add-on points this at Home Assistant's event bus, and
an automation triggers on the event.

Everything else — every message without a command — is dropped unread, as it
always was. That is the point of asking for a slash: an account linked to
somebody's own phone sees all of their conversations, and none of that is
anyone else's business.

A message the account's owner writes on another device counts too (it arrives
as a *sync* message), so on a linked account you can give commands yourself.
What rssignal sends never comes back to it, so an answer cannot set off the
next one. An edit is not looked at: correcting a typo should not run the
command again.
"""

from __future__ import annotations

import json
import os
import re
import threading
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .signal_cli import GROUP_PREFIX

# Where a command is posted. ``{command}`` in it is replaced by the command, for
# a receiver that wants one address each (Home Assistant's webhooks do).
URL_ENV = "RSSIGNAL_COMMAND_URL"
# Sent as a bearer token with it, if set.
TOKEN_ENV = "RSSIGNAL_COMMAND_TOKEN"

POST_TIMEOUT = 15

# A slash at the start of a word, then a name. Not a slash inside a word, which
# is a path, a date or a URL. Lowercased before it is handed on.
_COMMAND = re.compile(r"(?<!\S)/([A-Za-z][A-Za-z0-9_]{0,31})(?![A-Za-z0-9_/])")


def url() -> str:
    """Where commands go, or ``""`` when nothing listens for them."""
    return os.environ.get(URL_ENV, "").strip()


def commands(text: str) -> list[str]:
    """The commands in ``text``, in the order written, each once."""
    found: list[str] = []
    for match in _COMMAND.finditer(text or ""):
        name = match.group(1).lower()
        if name not in found:
            found.append(name)
    return found


def parse(params, account: str = "") -> dict | None:
    """What a ``receive`` notification from signal-cli says, if it is a message.

    ``None`` for everything that is not somebody's text: receipts, typing,
    reactions, edits, calls, and the sync traffic of a linked device.
    """
    if not isinstance(params, dict):
        return None
    # With a subscription, signal-cli wraps the same thing in "result".
    if isinstance(params.get("result"), dict):
        params = params["result"]
    envelope = params.get("envelope")
    if not isinstance(envelope, dict):
        return None

    sender = envelope.get("sourceNumber") or envelope.get("source") or ""
    data = envelope.get("dataMessage")
    if isinstance(data, dict):
        other = sender
    else:
        # Written by this account on another of its devices.
        sync = envelope.get("syncMessage")
        data = sync.get("sentMessage") if isinstance(sync, dict) else None
        if not isinstance(data, dict):
            return None
        other = data.get("destinationNumber") or data.get("destination") or ""
        sender = sender or account

    text = data.get("message")
    if not isinstance(text, str) or not text.strip():
        return None

    group = data.get("groupInfo")
    if isinstance(group, dict) and group.get("groupId"):
        to, group_name = GROUP_PREFIX + str(group["groupId"]), str(group.get("groupName") or "")
    else:
        to, group_name = str(other or ""), ""

    return {
        "text": text,
        "from": str(sender or ""),
        "from_name": str(envelope.get("sourceName") or ""),
        "to": to,
        "group": group_name,
        "timestamp": data.get("timestamp") or envelope.get("timestamp"),
    }


def post(command: str, message: dict) -> int:
    """Hand one command on. Returns the HTTP status; raises ``OSError`` if none came."""
    target = url().replace("{command}", command)
    body = json.dumps({"command": command, **message}).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    token = os.environ.get(TOKEN_ENV, "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        with urlopen(Request(target, data=body, headers=headers, method="POST"), timeout=POST_TIMEOUT) as answer:
            return answer.status
    except HTTPError as exc:
        return exc.code
    except URLError as exc:
        raise OSError(str(exc.reason)) from exc


def handle(params, *, account: str = "", note=None) -> None:
    """Deal with one notification: post the commands in it, if it has any.

    Called on the thread that reads signal-cli's answers, which must not wait
    for anybody's web server — so the posting happens on a thread of its own.
    ``note(command, message, status, error)`` is told how each one went.
    """
    if not url():
        return
    message = parse(params, account)
    if message is None:
        return
    found = commands(message["text"])
    if not found:
        return

    def work() -> None:
        for command in found:
            status, error = None, ""
            try:
                status = post(command, message)
            except (OSError, ValueError) as exc:
                error = str(exc)
            if note is not None:
                note(command, message, status, error)

    threading.Thread(target=work, daemon=True, name="rssignal-command").start()
