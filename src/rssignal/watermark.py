"""Remembering how far a feed got, inside its Signal group's description.

rssignal keeps no local state file, and Signal offers nowhere obvious to put one:
``signal-cli`` has no way to read back sent messages (the server hands each
message over once, and a linked secondary device never receives its own sends),
and of everything ``listGroups`` reports, ``description`` is the only free-text
field that is writable, readable back, and stored server-side.

So the watermark lives there, on its own line after the feed's blurb::

    Two people argue about films they have not seen. New episode every Thursday.

    [rssignal 2026-07-23T10:03:00+00:00]

The stamp is the publication date of the item being sent, not the time of the
run: it is compared against feed timestamps, so it has to be one of them. It is
written just before that item's messages go out, so the group-detail line Signal
shows in the chat sits above the item rather than after it. Everything here is pure string and datetime work — the reading and
writing of the description itself is :mod:`rssignal.signal_cli`'s job.

Several feeds can share a group — a school's blog and its canteen's menu, say.
Each then keeps its own marker, named after its source, so one feed moving on
never makes the other skip or repeat anything::

    [rssignal@Les Acanthes 2026-11-27T16:12:00+00:00]
    [rssignal@Cantine 2026-11-30T04:00:00+00:00]

A group with one feed keeps the plain, unnamed marker. A feed with no marker of
its own reads the plain one, so a group that gains a second feed carries on from
where its first one was; the first write in a shared group turns the plain
marker into a named one for each of its feeds.

Older versions paced "episodic" feeds and kept a second marker beside the first,
``[rssignal-paced …]``. Pacing is fetchit's job now (``max_per_day``), but groups
may still carry that line, so it is stripped along with the watermark and
disappears the next time the description is written.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone

# The marker is matched anywhere, not anchored, so a description that has been
# reflowed or edited around still parses. The last match wins: a feed blurb that
# happens to quote the marker shouldn't beat the one rssignal appended.
#
# The space (or the "@" of a named marker) after the name is what keeps the
# watermark apart from the legacy "[rssignal-paced" marker, which only ever gets
# stripped. A source's name may hold spaces; the stamp after it never does.
WATERMARK_RE = re.compile(r"\[rssignal(?:@([^\]]+?))? ([^\]\s]+)\]")
LEGACY_PACE_RE = re.compile(r"\[rssignal-paced ([^\]\s]+)\]")


def _key(source: str | None) -> str | None:
    """How a source's name is compared: trimmed, and regardless of case."""
    return source.strip().casefold() if source else None


def _parse(stamp: str) -> datetime | None:
    try:
        when = datetime.fromisoformat(stamp)
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def read_marks(description: str) -> dict[str | None, datetime]:
    """Every marker in ``description``, by the source it is named for.

    The plain marker is under ``None``. Where a name occurs twice the last one
    wins, and a marker whose stamp can't be read is left out. Names keep the
    spelling they were written with; compare them with :func:`read_watermark`.
    """
    marks: dict[str | None, datetime] = {}
    for name, stamp in WATERMARK_RE.findall(description or ""):
        when = _parse(stamp)
        if when is not None:
            marks[name.strip() or None] = when
    return marks


def read_watermark(description: str, source: str | None = None) -> datetime | None:
    """Return how far ``source`` got, or ``None`` if nothing says.

    That is the marker named for ``source`` when there is one, and otherwise the
    plain one — see the module's notes on shared groups. Without ``source`` it
    is the plain marker only.

    A marker that can't be parsed as a timestamp counts as absent. Somebody
    editing the group description by hand should cost one duplicate item, not a
    crashed run. A stamp without a timezone is read as UTC, which is what
    rssignal writes.
    """
    marks = read_marks(description)
    wanted = _key(source)
    if wanted is not None:
        for name, when in marks.items():
            if _key(name) == wanted:
                return when
    return marks.get(None)


def advance(
    description: str, source: str, when: datetime, sources: tuple[str, ...] = ()
) -> dict[str | None, datetime]:
    """The markers ``description`` should carry once ``source`` reached ``when``.

    ``sources`` are all the feeds of the group. With one feed (or none given)
    that is the plain marker alone. With several, each feed keeps its own: one
    that has none yet takes over the plain marker, which goes, and markers of
    feeds no longer in the group go too.
    """
    if len(sources) <= 1:
        return {None: when}
    out: dict[str | None, datetime] = {}
    for name in sources:
        mark = when if _key(name) == _key(source) else read_watermark(description, name)
        if mark is not None:
            out[name] = mark
    return out


def strip_watermark(description: str) -> str:
    """Return ``description`` without rssignal's markers, blank lines and all.

    The legacy pace marker goes too: this is what the blurb is recovered with
    before a new description is composed, so an old one disappears the next
    time the group is written.

    A description that never had a marker comes back unchanged apart from
    surrounding whitespace, so this is safe to run over a blurb somebody typed
    themselves.
    """
    without = LEGACY_PACE_RE.sub("", description or "")
    return WATERMARK_RE.sub("", without).strip()


def format_watermark(when: datetime, source: str | None = None) -> str:
    """Render ``when`` as the marker line, normalised to UTC, named for ``source``."""
    stamp = when.astimezone(timezone.utc) if when.tzinfo else when
    name = f"@{source.strip()}" if source and source.strip() else ""
    return f"[rssignal{name} {stamp.isoformat()}]"


def compose_description(
    blurb: str, when: datetime | dict[str | None, datetime], *, limit: int
) -> str:
    """Join ``blurb`` and the markers within ``limit`` characters.

    ``when`` is one moment, for the plain marker, or the markers by source as
    :func:`advance` gives them. The markers are the part that must survive:
    they are what the next run reads. So the blurb is what gets shortened — on
    a word where possible — and the markers are appended afterwards rather than
    clipped along with it.
    """
    marks = when if isinstance(when, dict) else {None: when}
    marker = "\n".join(format_watermark(stamp, name) for name, stamp in marks.items())

    blurb = strip_watermark(blurb)
    room = limit - len(marker) - 2  # the two newlines between them

    if len(blurb) > room:
        blurb = shorten(blurb, room)
    return f"{blurb}\n\n{marker}" if blurb else marker


def shorten(text: str, limit: int) -> str:
    """Cut ``text`` to ``limit`` characters, on a word where one is close by."""
    text = text.strip()
    if len(text) <= limit:
        return text
    if limit <= 1:
        return ""
    cut = text[: limit - 1]
    space = cut.rfind(" ")
    if space > limit // 2:
        cut = cut[:space]
    return cut.rstrip(" ,;:.—-") + "…"
