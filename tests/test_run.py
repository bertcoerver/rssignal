"""Tests for rssignal.run (feeds, sending, and downloads are monkeypatched)."""

import dataclasses
import os
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import pytest

from rssignal import pending, run
from rssignal.feeds import (
    FeedConfig,
    FeedError,
    FeedFilter,
    FeedItem,
    ParsedFeed,
    SourceMissing,
    is_audio_item,
)
from rssignal.run import AlreadyRunning, run_feeds, single_run
from rssignal.signal_cli import LinkPreview, SignalError, SignalGroup
from rssignal.parts import VideoTooBig
from rssignal.watermark import format_watermark, read_watermark

NOW = datetime(2026, 7, 22, 12, 0, 0, tzinfo=timezone.utc)

# A watermark old enough that every item in a fixture counts as new. Tests about
# first-run behaviour pass their own groups (or none) instead.
LONG_AGO = format_watermark(NOW - timedelta(days=365))


def _stamp(items):
    """Give fixture items what the library would: dates, and files.

    Undated items are never sent — there is no way to tell whether they are new
    — so a test that isn't about dates would otherwise send nothing. Increasing
    in list order means the chronological send order matches how the test wrote
    them.

    An item with an audio enclosure is filed by fetchit with its file, and its
    picture beside it; a fixture written as a feed item gets both, at
    ``/tmp/fake-<name>``, so a test can say where they are without making them.
    """
    return [
        _as_filed(
            item
            if item.published is not None
            else dataclasses.replace(item, published=NOW + timedelta(seconds=i))
        )
        for i, item in enumerate(items)
    ]


def _as_filed(item):
    """``item`` as the library holds it: kind, media and image filled in."""
    if item.kind is None and is_audio_item(item) and item.media is None:
        name = item.enclosure_url.rsplit("/", 1)[-1]
        item = dataclasses.replace(item, kind="audio", media=f"/tmp/fake-{name}")
    if item.image is None and item.image_url:
        name = item.image_url.rsplit("/", 1)[-1]
        item = dataclasses.replace(item, image=f"/tmp/fake-{name}")
    return item


def _patch_feeds(
    monkeypatch, configs, items_by_url, *, image=None, blurb="", groups=None
):
    """Stand in for the config, the feeds, and the account's Signal groups.

    ``groups`` defaults to one group per config, already named after its feed,
    so a test that isn't about group resolution never trips over it.
    """
    monkeypatch.setattr(run, "load_feeds", lambda path: configs)
    monkeypatch.setattr(
        run,
        "read_feed",
        lambda cfg: ParsedFeed(
            items=_stamp(items_by_url[cfg.source]), image=image, description=blurb
        ),
    )
    if groups is None:
        groups = [
            SignalGroup(id=f"{c.name}=", name=c.name, description=LONG_AGO)
            for c in configs
        ]
    return _patch_groups(monkeypatch, groups)


def _patch_groups(monkeypatch, existing=(), *, created_id="new="):
    """Patch group listing/creation, recording every call.

    Nothing here reaches signal-cli: no group is ever listed, created, or
    messaged for real.
    """
    calls = {"list": 0, "receive": 0, "created": [], "updated": []}
    groups = list(existing)

    def fake_list_groups():
        calls["list"] += 1
        return list(groups)

    def fake_receive():
        calls["receive"] += 1

    def fake_create_group(
        name, *, description=None, avatar=None, announcement_only=False
    ):
        calls["created"].append(
            {
                "name": name,
                "description": description,
                "avatar": avatar,
                "announcement_only": announcement_only,
            }
        )
        group = SignalGroup(id=created_id, name=name, description=description or "")
        groups.append(group)
        return group

    def fake_update_group(group_id, *, description=None, avatar=None):
        calls["updated"].append({"id": group_id, "description": description})

    monkeypatch.setattr(run, "list_groups", fake_list_groups)
    monkeypatch.setattr(run, "receive", fake_receive)
    monkeypatch.setattr(run, "create_group", fake_create_group)
    monkeypatch.setattr(run, "update_group", fake_update_group)
    return calls


def _capture_sends(monkeypatch):
    sends = []

    def fake_send(
        text, recipient=None, attachments=None, voice_note=False, preview=None, **kwargs
    ):
        sends.append(
            {
                "text": text,
                "recipient": recipient,
                "attachments": attachments,
                "voice_note": voice_note,
                "preview": preview,
            }
        )

    monkeypatch.setattr(run, "send_msg", fake_send)
    return sends


def test_run_regular_sends_text_per_item(monkeypatch):
    cfg = FeedConfig(source="https://a", name="Blog")
    items = [
        FeedItem(title="One", description="d1", link="https://a/1"),
        FeedItem(title="Two", description="d2", link="https://a/2"),
    ]
    _patch_feeds(monkeypatch, [cfg], {"https://a": items})
    sends = _capture_sends(monkeypatch)

    count = run_feeds("feeds.json")

    assert count == 2
    assert sends[0]["text"] == "One\n\nd1\n\nhttps://a/1"
    assert all(s["voice_note"] is False for s in sends)


def test_run_podcast_sends_its_file_as_a_voice_note(monkeypatch):
    cfg = FeedConfig(source="https://a", name="Pod")
    item = FeedItem(
        title="Ep", description="notes", enclosure_url="https://a/ep.mp3"
    )
    _patch_feeds(monkeypatch, [cfg], {"https://a": [item]})
    sends = _capture_sends(monkeypatch)

    count = run_feeds("feeds.json")

    assert count == 1
    assert sends[0]["voice_note"] is True
    assert sends[0]["attachments"] == ["/tmp/fake-ep.mp3"]
    assert sends[0]["recipient"] == "group:Pod="
    assert sends[0]["text"] == "Ep\n\nnotes"


def test_run_podcast_without_enclosure_falls_back_to_text(monkeypatch):
    cfg = FeedConfig(source="https://a", name="Pod")
    item = FeedItem(title="Ep", description="notes", enclosure_url=None)
    _patch_feeds(monkeypatch, [cfg], {"https://a": [item]})
    sends = _capture_sends(monkeypatch)

    count = run_feeds("feeds.json")

    assert count == 1
    assert sends[0]["voice_note"] is False
    assert sends[0]["attachments"] is None


ARTE_LINK = "https://www.arte.tv/fr/videos/127395-052-A/le-dessous-des-images/"
YOUTUBE_LINK = "https://www.youtube.com/watch?v=BFcjfKZ0BeI"


def _video(title="Le drapeau", media="/tmp/fake.mp4", **fields):
    """A video item as fetchit files it: the video is a file in the library."""
    return FeedItem(
        title=title, description="d", link=ARTE_LINK, kind="video", media=media, **fields
    )


def test_run_video_item_attaches_the_video(monkeypatch):
    cfg = FeedConfig(source="https://a", name="Arte")
    _patch_feeds(monkeypatch, [cfg], {"https://a": [_video()]})
    sends = _capture_sends(monkeypatch)

    count = run_feeds("feeds.json")

    assert count == 1
    # One message, not two: no preview card means nothing for the attachment
    # to displace.
    assert len(sends) == 1
    assert sends[0]["attachments"] == ["/tmp/fake.mp4"]
    # A video is not a voice note.
    assert sends[0]["voice_note"] is False
    assert sends[0]["preview"] is None
    assert sends[0]["text"] == f"Le drapeau\n\nd\n\n{ARTE_LINK}"


def test_run_text_item_goes_out_as_text(monkeypatch):
    cfg = FeedConfig(source="https://a", name="Blog")
    item = FeedItem(title="One", description="d", link=ARTE_LINK, kind="text")
    _patch_feeds(monkeypatch, [cfg], {"https://a": [item]})
    sends = _capture_sends(monkeypatch)

    run_feeds("feeds.json")

    assert sends[0]["attachments"] is None
    assert sends[0]["text"].endswith(ARTE_LINK)


def test_run_steps_over_a_video_whose_file_is_gone(monkeypatch, capsys):
    """fetchit files every video with its file; one without has nothing to send."""
    cfg = FeedConfig(source="https://a", name="Arte")
    later = FeedItem(title="Next", description="d", link="https://a/text", kind="text")
    calls = _patch_feeds(monkeypatch, [cfg], {"https://a": [_video(media=None), later]})
    sends = _capture_sends(monkeypatch)

    assert run_feeds("feeds.json") == 1
    assert [s["text"].splitlines()[0] for s in sends] == ["Next"]
    assert "has no file in the library" in capsys.readouterr().err
    assert calls["updated"][-1]["description"] != LONG_AGO


def test_run_video_too_big_even_split_is_stepped_over(monkeypatch, capsys):
    """The estimate fit and the file didn't, by more than parts can absorb."""
    cfg = FeedConfig(source="https://a", name="Arte")
    calls = _patch_feeds(monkeypatch, [cfg], {"https://a": [_video()]})
    sends = _capture_sends(monkeypatch)

    @contextmanager
    def too_big(path, **kwargs):
        raise VideoTooBig("File is too big to send: 420 MB is over 4 parts of 95 MB")
        yield  # pragma: no cover

    monkeypatch.setattr(run, "split_temp", too_big)

    assert run_feeds("feeds.json") == 0
    assert sends == []
    assert "skipped: File is too big to send" in capsys.readouterr().err
    assert calls["updated"][-1]["description"] != LONG_AGO


def test_run_dry_run_reports_the_video_file_and_its_size(monkeypatch, capsys, tmp_path):
    video = tmp_path / "ep.mp4"
    video.write_bytes(b"x" * (3 * 1024 * 1024))
    cfg = FeedConfig(source="https://a", name="Arte")
    _patch_feeds(monkeypatch, [cfg], {"https://a": [_video(media=str(video))]})

    run_feeds("feeds.json", dry_run=True)

    assert f"video: {video} (~3 MB)" in capsys.readouterr().out


def test_run_uses_message_template(monkeypatch):
    cfg = FeedConfig(
        source="https://a",
        name="Blog",
        message_template="📰 {title} [{feed_name}]\n\n{link}",
    )
    item = FeedItem(title="One", description="d1", link="https://a/1", feed_name="Blog")
    _patch_feeds(monkeypatch, [cfg], {"https://a": [item]})
    sends = _capture_sends(monkeypatch)

    run_feeds("feeds.json")

    assert sends[0]["text"] == "📰 One [Blog]\n\nhttps://a/1"


def test_run_applies_field_filters(monkeypatch):
    cfg = FeedConfig(
        source="https://a",
        name="Blog",
        filters=(FeedFilter("title", "excludes", ("sponsored",)),),
    )
    items = [
        FeedItem(title="Real post", description="d1"),
        FeedItem(title="Sponsored post", description="d2"),
    ]
    _patch_feeds(monkeypatch, [cfg], {"https://a": items})
    sends = _capture_sends(monkeypatch)

    count = run_feeds("feeds.json")

    assert count == 1
    assert sends[0]["text"].startswith("Real post")


# --- link previews ---------------------------------------------------------

_EPISODE = FeedItem(
    title="Ep",
    description="notes",
    link="https://a/ep.mp3",
    enclosure_url="https://a/ep.mp3",
    image_url="https://a/ep.jpg",
)


def _fake_downloads(monkeypatch):
    """Nothing to download any more: the library has the files. Kept so the
    tests read as they did; :func:`_as_filed` says where the files are."""
    return []


def test_run_podcast_splits_card_and_voice_note(monkeypatch):
    # Signal drops a preview card from a message that has an attachment, so the
    # card and the audio have to be two messages.
    cfg = FeedConfig(source="https://a", name="Pod")
    _patch_feeds(monkeypatch, [cfg], {"https://a": [_EPISODE]})
    sends = _capture_sends(monkeypatch)
    _fake_downloads(monkeypatch)

    count = run_feeds("feeds.json")

    assert count == 1  # one item, even though it took two messages
    assert len(sends) == 2

    card, audio = sends
    assert card["preview"] == LinkPreview(
        url="https://a/ep.mp3",
        title="Ep",
        description="",
        image="/tmp/fake-ep.jpg",
    )
    # The card carries the title, so the body is description + url only.
    assert card["text"] == "notes\n\nhttps://a/ep.mp3"
    assert card["attachments"] is None
    assert card["voice_note"] is False

    assert audio["attachments"] == ["/tmp/fake-ep.mp3"]
    assert audio["voice_note"] is True
    assert audio["preview"] is None
    # The title, though — a message with no body at all shows up in the chat
    # list as a bare "Voice Message", and this is the group's last message.
    assert audio["text"] == "Ep"


def test_run_decides_per_item_within_one_feed(monkeypatch):
    # A show that posts the occasional written note. There is no feed-level
    # setting to get this wrong: the note keeps its link and sends no audio.
    note = FeedItem(title="A note", description="words", link="https://a/note")
    cfg = FeedConfig(source="https://a", name="Pod")
    _patch_feeds(monkeypatch, [cfg], {"https://a": [_EPISODE, note]})
    sends = _capture_sends(monkeypatch)
    _fake_downloads(monkeypatch)

    count = run_feeds("feeds.json")

    assert count == 2
    # Two messages for the episode, then one for the note.
    assert len(sends) == 3
    assert sends[-1] == {
        "text": "A note\n\nwords\n\nhttps://a/note",
        "recipient": sends[0]["recipient"],
        "attachments": None,
        "voice_note": False,
        "preview": None,
    }


def test_run_podcast_without_a_card_stays_one_message(monkeypatch):
    cfg = FeedConfig(source="https://a", name="Pod", link_preview=False)
    _patch_feeds(monkeypatch, [cfg], {"https://a": [_EPISODE]})
    sends = _capture_sends(monkeypatch)
    _fake_downloads(monkeypatch)

    run_feeds("feeds.json")

    assert len(sends) == 1
    assert sends[0]["voice_note"] is True
    assert sends[0]["text"].startswith("Ep")


def test_run_regular_feed_sends_no_preview(monkeypatch):
    cfg = FeedConfig(source="https://a", name="Blog")
    item = FeedItem(title="One", description="d1", link="https://a/1")
    _patch_feeds(monkeypatch, [cfg], {"https://a": [item]})
    sends = _capture_sends(monkeypatch)

    run_feeds("feeds.json")

    assert sends[0]["preview"] is None


def test_run_dry_run_describes_the_preview(monkeypatch, capsys):
    cfg = FeedConfig(source="https://a", name="Pod")
    _patch_feeds(monkeypatch, [cfg], {"https://a": [_EPISODE]})
    sends = _capture_sends(monkeypatch)

    run_feeds("feeds.json", dry_run=True)

    out = capsys.readouterr().out
    assert sends == []
    assert "preview: Ep <https://a/ep.mp3>" in out
    assert "preview image: /tmp/fake-ep.jpg" in out
    assert "voice note (second message, captioned 'Ep'): /tmp/fake-ep.mp3" in out


def test_run_sends_a_card_without_a_picture_when_the_item_has_none(monkeypatch):
    cfg = FeedConfig(source="https://a", name="Pod")
    item = dataclasses.replace(_EPISODE, image_url=None)
    _patch_feeds(monkeypatch, [cfg], {"https://a": [item]})
    sends = _capture_sends(monkeypatch)

    assert run_feeds("feeds.json") == 1
    assert sends[0]["preview"].image == ""
    assert sends[0]["preview"].title == "Ep"


def test_run_dry_run_sends_nothing(monkeypatch, capsys):
    cfg = FeedConfig(source="https://a", name="Blog")
    item = FeedItem(title="One", description="d1", link="https://a/1")
    _patch_feeds(monkeypatch, [cfg], {"https://a": [item]})
    sends = _capture_sends(monkeypatch)

    count = run_feeds("feeds.json", dry_run=True)

    assert count == 1
    assert sends == []
    assert "Blog" in capsys.readouterr().out


# --- one group per feed ----------------------------------------------------

_POST = FeedItem(title="One", description="d1", link="https://a/1")


def _blog(name="Blog", **kwargs):
    return FeedConfig(source="https://a", name=name, **kwargs)


def test_run_sends_to_the_group_named_after_the_feed(monkeypatch):
    existing = SignalGroup(id="book=", name="Blog")
    calls = _patch_feeds(
        monkeypatch, [_blog()], {"https://a": [_POST]}, groups=[existing]
    )
    sends = _capture_sends(monkeypatch)

    run_feeds("feeds.json")

    assert sends[0]["recipient"] == "group:book="
    assert calls["created"] == []


def test_run_matches_a_group_name_case_insensitively(monkeypatch):
    calls = _patch_feeds(
        monkeypatch,
        [_blog("blog")],
        {"https://a": [_POST]},
        groups=[SignalGroup(id="book=", name="  Blog  ")],
    )
    sends = _capture_sends(monkeypatch)

    run_feeds("feeds.json")

    assert sends[0]["recipient"] == "group:book="
    assert calls["created"] == []


def test_run_creates_the_group_when_it_is_missing(monkeypatch, capsys):
    calls = _patch_feeds(
        monkeypatch, [_blog()], {"https://a": [_POST]}, groups=[]
    )
    sends = _capture_sends(monkeypatch)

    run_feeds("feeds.json")

    assert calls["created"] == [
        {"name": "Blog", "description": None, "avatar": None, "announcement_only": True}
    ]
    assert sends[0]["recipient"] == "group:new="
    # Creating a group is loud: a typo in a feed's name shouldn't pass unseen.
    assert "Created group 'Blog'" in capsys.readouterr().out


def test_run_uses_the_feed_artwork_as_the_group_image(monkeypatch):
    calls = _patch_feeds(
        monkeypatch,
        [_blog()],
        {"https://a": [_POST]},
        image="/library/shows/Blog/poster.jpg",
        groups=[],
    )
    _capture_sends(monkeypatch)

    run_feeds("feeds.json")

    assert calls["created"][0]["avatar"] == "/library/shows/Blog/poster.jpg"


def _patch_refresh(monkeypatch):
    refreshed = []
    monkeypatch.setattr(
        run.artwork,
        "refresh",
        lambda feeds, groups, **kw: refreshed.append(
            ([f.name for f in feeds], [g.name for g in groups])
        )
        or 1,
    )
    return refreshed


def test_run_refreshes_group_images_after_sending(monkeypatch):
    _patch_feeds(monkeypatch, [_blog()], {"https://a": [_POST]})
    _capture_sends(monkeypatch)
    refreshed = _patch_refresh(monkeypatch)

    run_feeds("feeds.json")

    assert refreshed == [(["Blog"], ["Blog"])]


def test_run_refresh_includes_a_group_created_this_run(monkeypatch):
    _patch_feeds(monkeypatch, [_blog()], {"https://a": [_POST]}, groups=[])
    _capture_sends(monkeypatch)
    refreshed = _patch_refresh(monkeypatch)

    run_feeds("feeds.json")

    assert refreshed == [(["Blog"], ["Blog"])]


@pytest.mark.parametrize("kwargs", [{"dry_run": True}, {"to": "+31600000000"}])
def test_run_never_refreshes_on_a_dry_run_or_with_to(monkeypatch, kwargs):
    _patch_feeds(monkeypatch, [_blog()], {"https://a": [_POST]})
    _capture_sends(monkeypatch)
    refreshed = _patch_refresh(monkeypatch)

    run_feeds("feeds.json", **kwargs)

    assert refreshed == []


def test_a_failed_refresh_does_not_fail_the_run(monkeypatch, capsys):
    _patch_feeds(monkeypatch, [_blog()], {"https://a": [_POST]})
    sends = _capture_sends(monkeypatch)

    def boom(feeds, groups, **kw):
        raise SignalError("listGroups fell over")

    monkeypatch.setattr(run.artwork, "refresh", boom)

    assert run_feeds("feeds.json") == 1
    assert len(sends) == 1
    assert "group image refresh failed: listGroups fell over" in capsys.readouterr().err


def test_run_drains_the_queue_before_reading_the_group_list(monkeypatch):
    # listGroups reads local state on a linked device. Without a receive first,
    # a group you made on your phone is invisible and a group you *left* still
    # reads as active — and sending into one you left fails silently.
    calls = _patch_feeds(
        monkeypatch, [_blog()], {"https://a": [_POST]}, groups=[]
    )
    _capture_sends(monkeypatch)

    run_feeds("feeds.json")

    assert calls["receive"] == 1


def test_run_refreshes_even_when_a_stale_group_matches(monkeypatch):
    # The regression: refreshing only on a miss leaves a stale hit uncorrected.
    calls = _patch_feeds(
        monkeypatch,
        [_blog()],
        {"https://a": [_POST]},
        groups=[SignalGroup(id="book=", name="Blog")],
    )
    _capture_sends(monkeypatch)

    run_feeds("feeds.json")

    assert calls["receive"] == 1


def test_run_lists_groups_once_for_several_feeds(monkeypatch):
    feeds = [_blog("Blog"), FeedConfig(source="https://b", name="Other")]
    calls = _patch_feeds(
        monkeypatch,
        feeds,
        {"https://a": [_POST], "https://b": [_POST]},
        groups=[SignalGroup(id="a=", name="Blog"), SignalGroup(id="b=", name="Other")],
    )
    _capture_sends(monkeypatch)

    run_feeds("feeds.json")

    # Every signal-cli call pays a JVM start; N feeds must not cost N listings,
    # and one refresh covers the whole run.
    assert calls["list"] == 1
    assert calls["receive"] == 1


def test_run_creates_no_group_for_a_feed_with_nothing_to_send(monkeypatch):
    cfg = _blog(filters=(FeedFilter("title", "excludes", ("One",)),))
    calls = _patch_feeds(monkeypatch, [cfg], {"https://a": [_POST]}, groups=[])
    sends = _capture_sends(monkeypatch)

    count = run_feeds("feeds.json")

    assert count == 0
    assert sends == []
    # An unused feed shouldn't leave an empty group behind.
    assert calls["created"] == []


def test_run_dry_run_creates_nothing_and_says_so(monkeypatch, capsys):
    calls = _patch_feeds(
        monkeypatch, [_blog()], {"https://a": [_POST]}, groups=[]
    )
    sends = _capture_sends(monkeypatch)

    run_feeds("feeds.json", dry_run=True)

    assert calls["created"] == []
    assert sends == []
    assert "would be created" in capsys.readouterr().out


def test_run_dry_run_names_an_existing_group(monkeypatch, capsys):
    _patch_feeds(
        monkeypatch,
        [_blog()],
        {"https://a": [_POST]},
        groups=[SignalGroup(id="book=", name="Blog")],
    )
    _capture_sends(monkeypatch)

    run_feeds("feeds.json", dry_run=True)

    out = capsys.readouterr().out
    assert "group:book=" in out
    assert "would be created" not in out


def test_run_to_overrides_every_group(monkeypatch):
    calls = _patch_feeds(
        monkeypatch, [_blog()], {"https://a": [_POST]}, groups=[]
    )
    sends = _capture_sends(monkeypatch)

    run_feeds("feeds.json", to="+31611111111")

    assert sends[0]["recipient"] == "+31611111111"
    # A test send must not touch groups at all — not even to look.
    assert calls == {"list": 0, "receive": 0, "created": [], "updated": []}


def test_run_refuses_to_guess_between_two_groups_with_one_name(monkeypatch, capsys):
    _patch_feeds(
        monkeypatch,
        [_blog()],
        {"https://a": [_POST]},
        groups=[SignalGroup(id="a=", name="Blog"), SignalGroup(id="b=", name="Blog")],
    )
    sends = _capture_sends(monkeypatch)

    assert run_feeds("feeds.json") == 0
    assert sends == []
    assert "2 groups are called" in capsys.readouterr().err


def test_run_ignores_groups_you_have_left_or_blocked(monkeypatch):
    calls = _patch_feeds(
        monkeypatch,
        [_blog()],
        {"https://a": [_POST]},
        groups=[
            SignalGroup(id="old=", name="Blog", active=False),
            SignalGroup(id="bad=", name="Blog", blocked=True),
        ],
    )
    _capture_sends(monkeypatch)

    run_feeds("feeds.json")

    # Neither is a place to send, so a fresh group is the right answer.
    assert calls["created"] == [
        {"name": "Blog", "description": None, "avatar": None, "announcement_only": True}
    ]


def test_run_uses_the_feed_blurb_as_the_group_description(monkeypatch):
    calls = _patch_feeds(
        monkeypatch,
        [_blog()],
        {"https://a": [_POST]},
        blurb="Everything worth reading, daily.",
        groups=[],
    )
    _capture_sends(monkeypatch)

    run_feeds("feeds.json")

    assert calls["created"][0]["description"] == "Everything worth reading, daily."


def test_run_creates_the_group_without_a_description_when_the_feed_has_none(
    monkeypatch,
):
    calls = _patch_feeds(monkeypatch, [_blog()], {"https://a": [_POST]}, groups=[])
    _capture_sends(monkeypatch)

    run_feeds("feeds.json")

    assert calls["created"][0]["description"] is None


# --- watermarks -------------------------------------------------------------
#
# How far a feed got is remembered in its group's description, because Signal
# offers nowhere else to put it. Group names, ids and descriptions here are all
# invented, and nothing in these tests reaches signal-cli.


def _dated(title, when):
    return FeedItem(title=title, description="d", link=f"https://a/{title}", published=when)


OLDEST = _dated("Oldest", NOW - timedelta(days=2))
MIDDLE = _dated("Middle", NOW - timedelta(days=1))
LATEST = _dated("Latest", NOW)


def _group_at(when, *, name="Blog", blurb="A show."):
    """A group whose description says the feed got as far as ``when``."""
    description = blurb if when is None else f"{blurb}\n\n{format_watermark(when)}"
    return SignalGroup(id="blog=", name=name, description=description)


def test_run_sends_only_what_is_newer_than_the_watermark(monkeypatch):
    group = _group_at(MIDDLE.published)
    _patch_feeds(
        monkeypatch,
        [_blog()],
        {"https://a": [LATEST, MIDDLE, OLDEST]},
        groups=[group],
    )
    sends = _capture_sends(monkeypatch)

    count = run_feeds("feeds.json")

    # MIDDLE is the watermark itself, so it must not go again.
    assert count == 1
    assert [s["text"].splitlines()[0] for s in sends] == ["Latest"]


def test_run_sends_nothing_when_the_feed_has_not_moved(monkeypatch):
    calls = _patch_feeds(
        monkeypatch,
        [_blog()],
        {"https://a": [LATEST, MIDDLE]},
        groups=[_group_at(LATEST.published)],
    )
    sends = _capture_sends(monkeypatch)

    assert run_feeds("feeds.json") == 0
    assert sends == []
    # Nothing sent means nothing recorded, so the chat stays silent: no
    # "changed the group description" line for a run with no news.
    assert calls["updated"] == []


def test_run_without_a_watermark_sends_only_the_newest_item(monkeypatch):
    # A group that has never been used by rssignal must not disgorge the whole
    # back catalogue on its first run.
    _patch_feeds(
        monkeypatch,
        [_blog()],
        {"https://a": [LATEST, MIDDLE, OLDEST]},
        groups=[_group_at(None)],
    )
    sends = _capture_sends(monkeypatch)

    assert run_feeds("feeds.json") == 1
    assert sends[0]["text"].splitlines()[0] == "Latest"


def test_run_on_a_brand_new_group_sends_only_the_newest_item(monkeypatch):
    calls = _patch_feeds(
        monkeypatch, [_blog()], {"https://a": [LATEST, MIDDLE, OLDEST]}, groups=[]
    )
    sends = _capture_sends(monkeypatch)

    assert run_feeds("feeds.json") == 1
    assert len(calls["created"]) == 1
    assert sends[0]["text"].splitlines()[0] == "Latest"


def test_run_ignores_a_corrupt_watermark(monkeypatch):
    # Editing the description by hand should cost one duplicate, not a crash.
    group = SignalGroup(id="blog=", name="Blog", description="A show.\n\n[rssignal soon]")
    _patch_feeds(
        monkeypatch, [_blog()], {"https://a": [LATEST, MIDDLE]}, groups=[group]
    )
    sends = _capture_sends(monkeypatch)

    assert run_feeds("feeds.json") == 1
    assert sends[0]["text"].splitlines()[0] == "Latest"


def test_run_records_the_newest_item_it_sent(monkeypatch):
    calls = _patch_feeds(
        monkeypatch,
        [_blog()],
        {"https://a": [LATEST, MIDDLE, OLDEST]},
        groups=[_group_at(OLDEST.published)],
    )
    _capture_sends(monkeypatch)

    run_feeds("feeds.json")

    # One marker per item, since each goes up before its own messages.
    assert [c["id"] for c in calls["updated"]] == ["blog="] * 2
    # The stamp is the item's publication date, not the time of the run.
    assert [read_watermark(c["description"]) for c in calls["updated"]] == [
        MIDDLE.published,
        LATEST.published,
    ]


def test_run_records_an_item_before_it_sends_it(monkeypatch):
    # The group-detail line Signal adds to the chat should sit above the item it
    # belongs to, not after its messages.
    _patch_feeds(
        monkeypatch,
        [_blog()],
        {"https://a": [LATEST, MIDDLE]},
        groups=[_group_at(OLDEST.published)],
    )

    trace = []
    monkeypatch.setattr(
        run,
        "update_group",
        lambda group_id, *, description=None, avatar=None: trace.append(
            f"mark {read_watermark(description).isoformat()}"
        ),
    )
    monkeypatch.setattr(
        run,
        "send_msg",
        lambda text, **kwargs: trace.append(f"send {text.splitlines()[0]}"),
    )

    run_feeds("feeds.json")

    assert trace == [
        f"mark {MIDDLE.published.isoformat()}",
        "send Middle",
        f"mark {LATEST.published.isoformat()}",
        "send Latest",
    ]


def test_run_sends_oldest_first(monkeypatch):
    _patch_feeds(
        monkeypatch,
        [_blog()],
        {"https://a": [LATEST, MIDDLE, OLDEST]},
        groups=[_group_at(NOW - timedelta(days=10))],
    )
    sends = _capture_sends(monkeypatch)

    run_feeds("feeds.json")

    # Feeds list newest-first; sending in that order would strand the older
    # items behind the watermark if a send failed part-way.
    assert [s["text"].splitlines()[0] for s in sends] == ["Oldest", "Middle", "Latest"]


def test_run_rolls_the_watermark_back_when_a_send_fails_part_way(monkeypatch):
    calls = _patch_feeds(
        monkeypatch,
        [_blog()],
        {"https://a": [LATEST, MIDDLE, OLDEST]},
        groups=[_group_at(NOW - timedelta(days=10))],
    )

    sent = []

    def flaky_send(text, recipient=None, **kwargs):
        if text.startswith("Middle"):
            raise SignalError("no route to host")
        sent.append(text)

    monkeypatch.setattr(run, "send_msg", flaky_send)

    run_feeds("feeds.json")

    # Middle's marker went up before its messages, as designed; when the send
    # failed it was rolled back, so the run ends on Oldest and Middle and Latest
    # are both retried next time. Losing them would be the worse failure.
    assert [t.splitlines()[0] for t in sent] == ["Oldest"]
    assert [read_watermark(c["description"]) for c in calls["updated"]] == [
        OLDEST.published,
        MIDDLE.published,
        OLDEST.published,  # the rollback
    ]


def test_run_rolls_back_to_no_watermark_when_there_was_none(monkeypatch):
    # A group rssignal has never written to must be left exactly as it was, not
    # marked with an item that never arrived.
    blurb = "A blurb somebody typed themselves."
    calls = _patch_feeds(
        monkeypatch,
        [_blog()],
        {"https://a": [LATEST]},
        groups=[SignalGroup(id="blog=", name="Blog", description=blurb)],
    )

    def failing_send(text, recipient=None, **kwargs):
        raise SignalError("no route to host")

    monkeypatch.setattr(run, "send_msg", failing_send)

    run_feeds("feeds.json")

    assert calls["updated"][-1]["description"] == blurb
    assert read_watermark(calls["updated"][-1]["description"]) is None


def test_run_reports_a_rollback_that_itself_fails(monkeypatch, capsys):
    # Two failures in a row is the one case where an item really is lost. Say so
    # plainly, and point at the way to get it back.
    _patch_feeds(
        monkeypatch,
        [_blog()],
        {"https://a": [LATEST]},
        groups=[_group_at(OLDEST.published)],
    )

    updates = []

    def flaky_update(group_id, *, description=None, avatar=None):
        updates.append(description)
        if len(updates) > 1:  # the rollback
            raise SignalError("group update rejected")

    def failing_send(text, recipient=None, **kwargs):
        raise SignalError("no route to host")

    monkeypatch.setattr(run, "update_group", flaky_update)
    monkeypatch.setattr(run, "send_msg", failing_send)

    run_feeds("feeds.json")

    # Both are reported: the send failure ends the feed, and the rollback
    # failure is the reason the item is gone rather than merely delayed.
    err = capsys.readouterr().err
    assert "undoing its watermark failed" in err
    assert "--since" in err
    assert "no route to host" in err


def test_run_keeps_a_hand_edited_blurb_when_it_records(monkeypatch):
    mine = "My own words about this feed."
    group = SignalGroup(
        id="blog=", name="Blog", description=f"{mine}\n\n{format_watermark(OLDEST.published)}"
    )
    calls = _patch_feeds(
        monkeypatch,
        [_blog()],
        {"https://a": [LATEST]},
        blurb="The feed's own boilerplate.",
        groups=[group],
    )
    _capture_sends(monkeypatch)

    run_feeds("feeds.json")

    written = calls["updated"][0]["description"]
    assert written.startswith(mine)
    assert "boilerplate" not in written


def test_run_falls_back_to_the_feed_blurb_when_the_group_has_none(monkeypatch):
    calls = _patch_feeds(
        monkeypatch,
        [_blog()],
        {"https://a": [LATEST]},
        blurb="What the feed says about itself.",
        groups=[SignalGroup(id="blog=", name="Blog", description="")],
    )
    _capture_sends(monkeypatch)

    run_feeds("feeds.json")

    assert calls["updated"][0]["description"].startswith("What the feed says")


def test_run_since_overrides_the_stored_watermark(monkeypatch):
    _patch_feeds(
        monkeypatch,
        [_blog()],
        {"https://a": [LATEST, MIDDLE, OLDEST]},
        groups=[_group_at(LATEST.published)],
    )
    sends = _capture_sends(monkeypatch)

    count = run_feeds("feeds.json", since=NOW - timedelta(days=10))

    # The group says it is up to date; --since says replay anyway.
    assert count == 3
    assert [s["text"].splitlines()[0] for s in sends] == ["Oldest", "Middle", "Latest"]


def test_run_latest_sends_the_newest_item_again(monkeypatch):
    _patch_feeds(
        monkeypatch,
        [_blog()],
        {"https://a": [LATEST, MIDDLE, OLDEST]},
        groups=[_group_at(LATEST.published)],
    )
    sends = _capture_sends(monkeypatch)

    # Nothing is new, so a plain run sends nothing...
    assert run_feeds("feeds.json") == 0
    # ...and asked for the latest again, exactly that one goes out.
    assert run_feeds("feeds.json", latest=True) == 1
    assert [s["text"].splitlines()[0] for s in sends] == ["Latest"]


def test_run_to_reads_and_writes_no_watermark(monkeypatch):
    calls = _patch_feeds(
        monkeypatch,
        [_blog()],
        {"https://a": [LATEST, MIDDLE, OLDEST]},
        groups=[_group_at(NOW - timedelta(days=10))],
    )
    sends = _capture_sends(monkeypatch)

    run_feeds("feeds.json", to="+31611111111")

    # A test send has no effect on rssignal's idea of where the feed got to,
    # in either direction: it sends the newest item and records nothing.
    assert [s["text"].splitlines()[0] for s in sends] == ["Latest"]
    assert calls["updated"] == []
    assert calls["list"] == 0


def test_run_dry_run_records_nothing(monkeypatch, capsys):
    calls = _patch_feeds(
        monkeypatch,
        [_blog()],
        {"https://a": [LATEST, MIDDLE]},
        groups=[_group_at(MIDDLE.published)],
    )
    sends = _capture_sends(monkeypatch)

    count = run_feeds("feeds.json", dry_run=True)

    assert count == 1
    assert sends == []
    assert calls["updated"] == []
    assert "Latest" in capsys.readouterr().out


def test_run_recording_failure_does_not_fail_the_run(monkeypatch, capsys):
    # Sending the item is the point; a marker that didn't land only means it
    # goes out once more on the next run.
    _patch_feeds(
        monkeypatch,
        [_blog()],
        {"https://a": [LATEST]},
        groups=[_group_at(OLDEST.published)],
    )
    _capture_sends(monkeypatch)

    def failing_update(group_id, *, description=None, avatar=None):
        raise SignalError("group update rejected")

    monkeypatch.setattr(run, "update_group", failing_update)

    assert run_feeds("feeds.json") == 1
    assert "recording how far the feed got failed" in capsys.readouterr().err


# --- one bad feed does not take the others with it --------------------------
#
# A run is usually unattended — a scheduled job, an Apple Shortcut — so the
# interesting question about a feed that fails is what happens to the ones
# after it.

_BROKEN = FeedConfig(source="https://broken", name="Broken")
_FINE = FeedConfig(source="https://fine", name="Fine")


def _patch_two_feeds(monkeypatch, parse):
    """Configure Broken and Fine, in that order, parsed by ``parse``."""
    configs = [_BROKEN, _FINE]
    monkeypatch.setattr(run, "load_feeds", lambda path: configs)
    monkeypatch.setattr(run, "read_feed", parse)
    return _patch_groups(
        monkeypatch,
        [
            SignalGroup(id=f"{c.name}=", name=c.name, description=LONG_AGO)
            for c in configs
        ],
    )


def _one_item(cfg):
    return ParsedFeed(items=_stamp([FeedItem(title=cfg.name, description="d", link=f"{cfg.source}/1")]))


def test_run_carries_on_after_a_feed_fails_to_parse(monkeypatch, capsys):
    def parse(cfg):
        if cfg is _BROKEN:
            raise FeedError("could not read the feed")
        return _one_item(cfg)

    _patch_two_feeds(monkeypatch, parse)
    sends = _capture_sends(monkeypatch)

    assert run_feeds("feeds.json") == 1
    assert [s["text"].splitlines()[0] for s in sends] == ["Fine"]
    err = capsys.readouterr().err
    assert "[Broken] skipped: could not read the feed" in err
    assert "1 of 2 feed(s) failed" in err


def test_run_reports_a_feed_with_nothing_in_the_library_as_a_skip(
    monkeypatch, capsys, error_log
):
    # A feed fetchit hasn't filed anything for yet is not a fault: the other
    # feeds go, the line says why, and no traceback is written. The log itself
    # exists either way — every run marks its own start and end in it.
    def parse(cfg):
        if cfg is _BROKEN:
            raise SourceMissing("the library has nothing for 'Broken' yet")
        return _one_item(cfg)

    _patch_two_feeds(monkeypatch, parse)
    sends = _capture_sends(monkeypatch)

    assert run_feeds("feeds.json") == 1
    assert [s["text"].splitlines()[0] for s in sends] == ["Fine"]

    err = capsys.readouterr().err
    assert "[Broken] skipped: the library has nothing for 'Broken' yet" in err
    assert "1 of 2 feed(s) skipped: nothing in the library" in err
    assert "failed" not in err
    assert "Traceback" not in error_log.read_text()


def test_run_logs_which_feeds_had_nothing(monkeypatch, error_log):
    # A misspelled source looks exactly like a feed fetchit hasn't reached yet,
    # and waits for ever — so every run says so where somebody will look.
    def parse(cfg):
        if cfg is _BROKEN:
            raise SourceMissing("the library has nothing for 'Broken' yet")
        return _one_item(cfg)

    _patch_two_feeds(monkeypatch, parse)
    _capture_sends(monkeypatch)

    run_feeds("feeds.json")

    logged = error_log.read_text()
    assert "[Broken] skipped: the library has nothing for 'Broken' yet" in logged
    assert "Traceback" not in logged


def test_run_logs_the_traceback_of_a_failed_feed(monkeypatch, capsys, error_log):
    # stderr gets a line; the file gets what you actually need to debug it,
    # and is still there when the unattended run is long over.
    def parse(cfg):
        if cfg is _BROKEN:
            raise FeedError("could not read the feed")
        return _one_item(cfg)

    _patch_two_feeds(monkeypatch, parse)
    _capture_sends(monkeypatch)

    run_feeds("feeds.json")

    logged = error_log.read_text()
    assert "feed 'Broken'" in logged
    assert "Traceback (most recent call last)" in logged
    assert "FeedError: could not read the feed" in logged
    # And the summary says where to look.
    assert str(error_log) in capsys.readouterr().err


def test_run_appends_to_the_log_rather_than_replacing_it(monkeypatch, error_log):
    error_log.write_text("something from an earlier run\n")

    def parse(cfg):
        raise FeedError("could not read the feed")

    _patch_two_feeds(monkeypatch, parse)
    _capture_sends(monkeypatch)

    run_feeds("feeds.json")

    logged = error_log.read_text()
    assert logged.startswith("something from an earlier run")
    # Both feeds failed, and both are in there.
    assert "feed 'Broken'" in logged and "feed 'Fine'" in logged


def test_a_second_run_stands_aside(monkeypatch):
    # The duplicate this exists to prevent: both runs read the same watermark,
    # both decide the same items are new, both send them.
    _patch_two_feeds(monkeypatch, _one_item)
    sends = _capture_sends(monkeypatch)

    with single_run():
        with pytest.raises(AlreadyRunning):
            run_feeds("feeds.json")

    assert sends == []


def test_the_lock_is_released_when_the_run_ends(monkeypatch):
    _patch_two_feeds(monkeypatch, _one_item)
    _capture_sends(monkeypatch)

    assert run_feeds("feeds.json") == 2
    # Nothing is holding it now, so the next run gets straight in.
    with single_run():
        pass


def test_the_lock_is_released_when_the_run_fails(monkeypatch):
    # A run that died must not lock the next one out — the file descriptor
    # closing is what releases it, which happens however the block is left.
    _patch_two_feeds(monkeypatch, _one_item)

    def die(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(run, "_locked_run", die)

    with pytest.raises(RuntimeError):
        run_feeds("feeds.json")
    with single_run():
        pass


def test_a_dry_run_takes_no_lock(monkeypatch, capsys):
    # It sends nothing, so it can't collide with anything — and staying usable
    # while a real run is going is the whole point of a dry run.
    _patch_two_feeds(monkeypatch, _one_item)
    _capture_sends(monkeypatch)

    with single_run():
        assert run_feeds("feeds.json", dry_run=True) == 2
    capsys.readouterr()


def test_run_logs_its_start_and_end(monkeypatch, error_log):
    _patch_two_feeds(monkeypatch, _one_item)
    _capture_sends(monkeypatch)

    assert run_feeds("feeds.json") == 2

    logged = error_log.read_text()
    assert "run started: 2 feed(s)" in logged
    assert "run finished in" in logged
    assert "2 item(s) sent" in logged


def test_duration_reads_as_a_duration():
    assert run._duration(38) == "38s"
    assert run._duration(158) == "2m38s"
    assert run._duration(13020) == "3h37m"


def test_elapsed_says_nothing_about_sleep_when_the_clocks_agree(monkeypatch):
    monkeypatch.setattr(run.time, "monotonic", lambda: 100.0)
    monkeypatch.setattr(run.time, "time", lambda: 1000.0)

    assert run._elapsed(40.0, 940.0) == "1m00s"


def test_elapsed_reports_the_wall_time_of_a_run_that_slept(monkeypatch):
    # The case from 27-31 August 2026: 5m29s of work spread over 3h37m, which
    # the monotonic clock alone reports as a perfectly healthy run.
    monkeypatch.setattr(run.time, "monotonic", lambda: 329.0)
    monkeypatch.setattr(run.time, "time", lambda: 13020.0)

    assert run._elapsed(0.0, 0.0) == "5m29s awake, 3h37m wall"


def test_elapsed_without_a_wall_clock_is_the_plain_duration(monkeypatch):
    monkeypatch.setattr(run.time, "monotonic", lambda: 158.0)

    assert run._elapsed(0.0) == "2m38s"


def _slept_clocks(monkeypatch):
    """A run that was awake 1m00s of the 2h06m it took — 4 September 2026."""
    monkeypatch.setattr(run.time, "monotonic", lambda: 60.0)
    monkeypatch.setattr(run.time, "time", lambda: 7578.0)


def test_a_run_that_stayed_awake_gets_no_sleep_note(monkeypatch):
    monkeypatch.setattr(run.time, "monotonic", lambda: 100.0)
    monkeypatch.setattr(run.time, "time", lambda: 1000.0)

    assert run._sleep_note(40.0, 940.0, 0) == ""


def test_an_empty_run_that_slept_says_it_may_not_be_empty(monkeypatch):
    # The point of the whole thing: "0 item(s) sent" must not read as "there was
    # nothing to send" when the network died under it.
    _slept_clocks(monkeypatch)

    note = run._sleep_note(0.0, 0.0, 0)

    assert 'may be "not delivered" rather than "nothing to deliver"' in note
    assert "the next run that stays awake will send it" in note


def test_a_run_that_slept_but_sent_something_says_there_may_be_more(monkeypatch):
    _slept_clocks(monkeypatch)

    assert "more may have been due" in run._sleep_note(0.0, 0.0, 2)


def test_an_aborted_run_that_slept_blames_the_sleep(monkeypatch):
    # No count to interpret, so the note explains the failure rather than the
    # emptiness.
    _slept_clocks(monkeypatch)

    assert "very likely why" in run._sleep_note(0.0, 0.0)


def test_run_that_slept_explains_its_empty_result_in_the_log(
    monkeypatch, error_log
):
    _patch_two_feeds(monkeypatch, lambda cfg: ParsedFeed(items=[]))
    _capture_sends(monkeypatch)
    # Wall clock two hours ahead of the monotonic one, as a suspend leaves them.
    monkeypatch.setattr(run.time, "monotonic", lambda: 0.0)
    clock = iter([0.0] + [7200.0] * 20)
    monkeypatch.setattr(run.time, "time", lambda: next(clock, 7200.0))

    assert run_feeds("feeds.json") == 0

    logged = error_log.read_text()
    assert "0 item(s) sent" in logged
    assert 'rather than "nothing to deliver"' in logged


def test_run_killed_partway_leaves_a_start_with_no_end(monkeypatch, error_log):
    # The whole point of the pair. Nothing here can simulate a SIGKILL, so this
    # asserts the half that would survive one: the start line is written before
    # any work happens, not alongside the end.
    _patch_two_feeds(monkeypatch, _one_item)

    def die(*args, **kwargs):
        raise AssertionError("killed midway")

    monkeypatch.setattr(run, "_run_prepared", die)

    with pytest.raises(AssertionError):
        run_feeds("feeds.json")

    logged = error_log.read_text()
    assert "run started" in logged
    assert "run finished" not in logged
    # A run that died where we could see it says so; one that was killed
    # outright says nothing, and the missing line is the evidence.
    assert "run aborted after" in logged


def test_run_marks_a_dry_run_as_one(monkeypatch, error_log, capsys):
    _patch_two_feeds(monkeypatch, _one_item)
    _capture_sends(monkeypatch)

    run_feeds("feeds.json", dry_run=True)
    capsys.readouterr()

    assert "run started (dry run)" in error_log.read_text()


def test_run_survives_a_log_that_cannot_be_written(monkeypatch, capsys, tmp_path):
    # A log that can't be written must never be the reason a feed isn't sent.
    monkeypatch.setenv("RSSIGNAL_LOG", str(tmp_path / "nope" / "rssignal.log"))

    def parse(cfg):
        if cfg is _BROKEN:
            raise FeedError("could not read the feed")
        return _one_item(cfg)

    _patch_two_feeds(monkeypatch, parse)
    sends = _capture_sends(monkeypatch)

    assert run_feeds("feeds.json") == 1
    assert [s["text"].splitlines()[0] for s in sends] == ["Fine"]
    assert "could not write to" in capsys.readouterr().err


def test_run_carries_on_after_a_send_fails(monkeypatch, capsys):
    _patch_two_feeds(monkeypatch, _one_item)

    sent = []

    def flaky_send(text, recipient=None, **kwargs):
        if text.startswith("Broken"):
            raise SignalError("no route to host")
        sent.append(text)

    monkeypatch.setattr(run, "send_msg", flaky_send)

    assert run_feeds("feeds.json") == 1
    assert [t.splitlines()[0] for t in sent] == ["Fine"]
    assert "no route to host" in capsys.readouterr().err


def test_run_carries_on_after_a_feed_fails_unexpectedly(
    monkeypatch, capsys, error_log
):
    # Not every way a feed can fail is a FeedError — yt-dlp and the parsers can
    # still surprise us, and the run has to survive those too.
    def parse(cfg):
        if cfg is _BROKEN:
            raise KeyError("format_id")
        return _one_item(cfg)

    _patch_two_feeds(monkeypatch, parse)
    sends = _capture_sends(monkeypatch)

    assert run_feeds("feeds.json") == 1
    assert [s["text"].splitlines()[0] for s in sends] == ["Fine"]
    assert "[Broken] skipped" in capsys.readouterr().err
    # A bug, not a bad feed: the traceback is what makes it fixable.
    assert "KeyError" in error_log.read_text()


def test_run_leaves_a_failed_feed_where_it_was(monkeypatch):
    # Nothing was sent for Broken, so nothing may be recorded for it either:
    # the next run has to start from the same place.
    def parse(cfg):
        if cfg is _BROKEN:
            raise FeedError("could not read the feed")
        return _one_item(cfg)

    calls = _patch_two_feeds(monkeypatch, parse)
    _capture_sends(monkeypatch)

    run_feeds("feeds.json")

    assert [c["id"] for c in calls["updated"]] == ["Fine="]


def test_run_still_raises_when_the_config_cannot_be_read(monkeypatch):
    # No feeds at all means there is nothing to isolate one failure from.
    def failing_load(path):
        raise FeedError("feeds.json is not valid JSON")

    monkeypatch.setattr(run, "load_feeds", failing_load)

    with pytest.raises(FeedError):
        run_feeds("feeds.json")


# --- an item that got half-way out -----------------------------------------
#
# A podcast episode with a card is two messages, and the gap between them is the
# only place a run can leave an item neither sent nor unsent. The watermark
# rollback brings the item back, which is right; what it must not do any more is
# bring the card back with it.


def _half_failing_sends(monkeypatch, *, fail_voice_notes):
    """Capture sends, failing every voice note while ``fail_voice_notes`` is on.

    The list is mutable on purpose: a test flips it off between runs to model the
    upload working the second time round.
    """
    sends = []

    def fake_send(
        text, recipient=None, attachments=None, voice_note=False, preview=None, **kwargs
    ):
        if voice_note and fail_voice_notes[0]:
            raise SignalError("Connection reset (PushNetworkException)")
        sends.append(
            {
                "text": text,
                "recipient": recipient,
                "attachments": attachments,
                "voice_note": voice_note,
                "preview": preview,
            }
        )

    monkeypatch.setattr(run, "send_msg", fake_send)
    return sends


def test_run_sends_only_the_missing_half_after_a_failed_voice_note(monkeypatch):
    cfg = FeedConfig(source="https://a", name="Pod")
    _patch_feeds(monkeypatch, [cfg], {"https://a": [_EPISODE]})
    _fake_downloads(monkeypatch)
    failing = [True]
    sends = _half_failing_sends(monkeypatch, fail_voice_notes=failing)

    run_feeds("feeds.json")  # The card lands; the upload doesn't.
    assert [s["voice_note"] for s in sends] == [False]

    # Same episode, next run: the watermark was rolled back so it comes round
    # again, and it is the audio — not a second copy of the card — that goes out.
    failing[0] = False
    sends.clear()
    _patch_feeds(monkeypatch, [cfg], {"https://a": [_EPISODE]})

    assert run_feeds("feeds.json") == 1
    assert [s["voice_note"] for s in sends] == [True]
    assert sends[0]["attachments"] == ["/tmp/fake-ep.mp3"]


def test_run_says_it_is_finishing_a_half_sent_item(monkeypatch, capsys):
    cfg = FeedConfig(source="https://a", name="Pod")
    _patch_feeds(monkeypatch, [cfg], {"https://a": [_EPISODE]})
    _fake_downloads(monkeypatch)
    failing = [True]
    _half_failing_sends(monkeypatch, fail_voice_notes=failing)

    run_feeds("feeds.json")
    failing[0] = False
    _patch_feeds(monkeypatch, [cfg], {"https://a": [_EPISODE]})
    capsys.readouterr()

    run_feeds("feeds.json")

    assert "card already sent" in capsys.readouterr().err


def test_run_owes_nothing_once_both_halves_are_out(monkeypatch):
    # The note is cleared by the voice note landing, so an episode replayed with
    # --since gets its card again rather than arriving as a bare audio file.
    cfg = FeedConfig(source="https://a", name="Pod")
    _patch_feeds(monkeypatch, [cfg], {"https://a": [_EPISODE]})
    _fake_downloads(monkeypatch)
    sends = _half_failing_sends(monkeypatch, fail_voice_notes=[False])

    run_feeds("feeds.json")
    assert len(sends) == 2

    sends.clear()
    _patch_feeds(monkeypatch, [cfg], {"https://a": [_EPISODE]})
    run_feeds("feeds.json", since=NOW - timedelta(days=1))

    assert [s["voice_note"] for s in sends] == [False, True]


def test_run_owes_nothing_for_a_different_item(monkeypatch):
    # The note names one item in one group. Nothing else may inherit it.
    other = FeedItem(
        title="Ep 2",
        description="notes",
        link="https://a/ep2.mp3",
        enclosure_url="https://a/ep2.mp3",
        image_url="https://a/ep.jpg",
    )
    cfg = FeedConfig(source="https://a", name="Pod")
    _patch_feeds(monkeypatch, [cfg], {"https://a": [_EPISODE]})
    _fake_downloads(monkeypatch)
    failing = [True]
    sends = _half_failing_sends(monkeypatch, fail_voice_notes=failing)

    run_feeds("feeds.json")

    failing[0] = False
    sends.clear()
    _patch_feeds(monkeypatch, [cfg], {"https://a": [other]})
    run_feeds("feeds.json")

    assert [s["voice_note"] for s in sends] == [False, True]


def test_run_writes_off_a_debt_that_is_never_paid(monkeypatch):
    # An episode whose audio can never be sent would otherwise suppress its own
    # card for good. After the TTL the item is treated as new again.
    cfg = FeedConfig(source="https://a", name="Pod")
    _patch_feeds(monkeypatch, [cfg], {"https://a": [_EPISODE]})
    _fake_downloads(monkeypatch)
    failing = [True]
    sends = _half_failing_sends(monkeypatch, fail_voice_notes=failing)

    run_feeds("feeds.json")

    later = time.time() + pending.TTL + 1
    monkeypatch.setattr(pending.time, "time", lambda: later)
    failing[0] = False
    sends.clear()
    _patch_feeds(monkeypatch, [cfg], {"https://a": [_EPISODE]})
    run_feeds("feeds.json")

    assert [s["voice_note"] for s in sends] == [False, True]


def test_run_sends_normally_when_the_note_cannot_be_written(monkeypatch, tmp_path):
    # Everything here is best-effort: an unwritable note costs a duplicate card
    # one day and must never cost a send.
    # A real unwritable path rather than a patched one: the directory the note
    # would live in is already a file.
    blocked = tmp_path / "in-the-way"
    blocked.write_text("not a directory")
    monkeypatch.setenv(pending.PENDING_ENV, str(blocked / "pending.json"))
    cfg = FeedConfig(source="https://a", name="Pod")
    _patch_feeds(monkeypatch, [cfg], {"https://a": [_EPISODE]})
    _fake_downloads(monkeypatch)
    sends = _capture_sends(monkeypatch)

    assert run_feeds("feeds.json") == 1
    assert [s["voice_note"] for s in sends] == [False, True]


# --- sending in parts -------------------------------------------------------
#
# A file over Signal's limit goes out as the fewest parts that each fit (see
# rssignal.parts). These are about the messages that makes: how many, what each
# says, and that a retry after a failure half-way sends only what is missing.


def _patch_split(monkeypatch, pieces):
    """Make every download come out as ``pieces``, recording what was split."""
    split = []

    @contextmanager
    def fake_split(path, **kwargs):
        split.append(path)
        yield list(pieces)

    monkeypatch.setattr(run, "split_temp", fake_split)
    return split


def test_run_sends_a_video_in_parts(monkeypatch):
    cfg = FeedConfig(source="https://a", name="Arte")
    _patch_feeds(monkeypatch, [cfg], {"https://a": [_video()]})
    sends = _capture_sends(monkeypatch)
    split = _patch_split(monkeypatch, ["/tmp/p1.mp4", "/tmp/p2.mp4"])

    assert run_feeds("feeds.json") == 1

    assert split == ["/tmp/fake.mp4"]
    assert [(s["text"], s["attachments"]) for s in sends] == [
        (f"Le drapeau\n\nd\n\n{ARTE_LINK}", ["/tmp/p1.mp4"]),
        ("Le drapeau (2/2)", ["/tmp/p2.mp4"]),
    ]
    assert not any(s["voice_note"] for s in sends)


def test_run_sends_a_long_episode_as_several_voice_notes(monkeypatch):
    cfg = FeedConfig(source="https://a", name="Pod")
    _patch_feeds(monkeypatch, [cfg], {"https://a": [_EPISODE]})
    sends = _capture_sends(monkeypatch)
    _fake_downloads(monkeypatch)
    _patch_split(monkeypatch, ["/tmp/ep.part1.mp3", "/tmp/ep.part2.mp3", "/tmp/ep.part3.mp3"])

    run_feeds("feeds.json")

    # The card on its own, then every part captioned with where it falls.
    assert sends[0]["preview"] is not None
    assert sends[0]["attachments"] is None
    assert [(s["text"], s["attachments"], s["voice_note"]) for s in sends[1:]] == [
        ("Ep (1/3)", ["/tmp/ep.part1.mp3"], True),
        ("Ep (2/3)", ["/tmp/ep.part2.mp3"], True),
        ("Ep (3/3)", ["/tmp/ep.part3.mp3"], True),
    ]


def test_run_sends_parts_without_a_card_as_text_first(monkeypatch):
    cfg = FeedConfig(source="https://a", name="Pod", link_preview=False)
    _patch_feeds(monkeypatch, [cfg], {"https://a": [_EPISODE]})
    sends = _capture_sends(monkeypatch)
    _fake_downloads(monkeypatch)
    _patch_split(monkeypatch, ["/tmp/ep.part1.mp3", "/tmp/ep.part2.mp3"])

    run_feeds("feeds.json")

    assert [(s["attachments"], s["voice_note"]) for s in sends] == [
        (["/tmp/ep.part1.mp3"], True),
        (["/tmp/ep.part2.mp3"], True),
    ]
    assert sends[0]["text"].startswith("Ep")
    assert sends[1]["text"] == "Ep (2/2)"


def test_run_resends_only_the_parts_that_did_not_go_out(monkeypatch, capsys):
    cfg = FeedConfig(source="https://a", name="Arte")
    item = _video()
    calls = _patch_feeds(monkeypatch, [cfg], {"https://a": [item]})
    _patch_split(monkeypatch, ["/tmp/p1.mp4", "/tmp/p2.mp4", "/tmp/p3.mp4"])
    failing = [True]
    sends = []

    def flaky_send(text, recipient=None, attachments=None, voice_note=False, preview=None, **kwargs):
        if attachments == ["/tmp/p3.mp4"] and failing[0]:
            raise SignalError("Connection reset (PushNetworkException)")
        sends.append(attachments)

    monkeypatch.setattr(run, "send_msg", flaky_send)

    assert run_feeds("feeds.json") == 0
    assert sends == [["/tmp/p1.mp4"], ["/tmp/p2.mp4"]]
    # Not sent, so it comes round again.
    assert calls["updated"][-1]["description"] == LONG_AGO

    failing[0] = False
    sends.clear()
    _patch_feeds(monkeypatch, [cfg], {"https://a": [item]})
    capsys.readouterr()

    assert run_feeds("feeds.json") == 1
    assert sends == [["/tmp/p3.mp4"]]
    err = capsys.readouterr().err
    assert "message 1/3 already sent" in err
    assert "message 2/3 already sent" in err


def test_run_forgets_the_parts_once_all_are_out(monkeypatch):
    # Replayed with --since, the item goes out whole again rather than as
    # whatever a stale note says is missing.
    cfg = FeedConfig(source="https://a", name="Arte")
    item = _video()
    _patch_feeds(monkeypatch, [cfg], {"https://a": [item]})
    _patch_split(monkeypatch, ["/tmp/p1.mp4", "/tmp/p2.mp4"])
    sends = _capture_sends(monkeypatch)

    run_feeds("feeds.json")
    sends.clear()
    _patch_feeds(monkeypatch, [cfg], {"https://a": [item]})
    run_feeds("feeds.json")

    assert [s["attachments"] for s in sends] == [["/tmp/p1.mp4"], ["/tmp/p2.mp4"]]


def test_run_steps_over_an_episode_too_big_even_in_parts(monkeypatch, capsys):
    cfg = FeedConfig(source="https://a", name="Pod")
    calls = _patch_feeds(monkeypatch, [cfg], {"https://a": [_EPISODE]})
    sends = _capture_sends(monkeypatch)
    _fake_downloads(monkeypatch)

    @contextmanager
    def too_big(path, **kwargs):
        raise VideoTooBig("File is too big to send: 500 MB is over 4 parts of 95 MB")
        yield  # pragma: no cover

    monkeypatch.setattr(run, "split_temp", too_big)

    assert run_feeds("feeds.json") == 0
    assert sends == []
    assert "skipped: File is too big" in capsys.readouterr().err
    assert calls["updated"][-1]["description"] != LONG_AGO


def test_run_dry_run_reports_the_parts(monkeypatch, capsys, tmp_path):
    video = tmp_path / "ep.mp4"
    with open(video, "wb") as fh:
        fh.truncate(105 * 1024 * 1024)  # sparse: the size is what is read
    cfg = FeedConfig(source="https://a", name="Arte")
    _patch_feeds(monkeypatch, [cfg], {"https://a": [_video(media=str(video))]})

    run_feeds("feeds.json", dry_run=True)

    assert f"video: {video} (~105 MB, in 2 parts)" in capsys.readouterr().out


# --- a post with pictures in it ----------------------------------------------


def _post(body, title="Journée pHARe", link="https://ent/blog/post/1"):
    return FeedItem(title=title, description="all of its text", link=link, kind="text", body=tuple(body))


def _text(text, kind="text"):
    return {"type": kind, "text": text}


def _photo(name, kind="image"):
    return {"type": kind, "path": f"/tmp/{name}"}


def _send_post(monkeypatch, item, cfg=None):
    cfg = cfg or FeedConfig(source="https://a", name="Blog")
    _patch_feeds(monkeypatch, [cfg], {"https://a": [item]})
    monkeypatch.setattr(run, "split_temp", _whole)
    sends = _capture_sends(monkeypatch)
    count = run_feeds("feeds.json")
    return count, sends


@contextmanager
def _whole(path, **kwargs):
    yield [path]


def test_a_post_goes_out_as_its_text_with_the_photos_that_follow_it(monkeypatch):
    item = _post([
        _text("Dans le cadre du programme."),
        _text("Atelier 1", "heading"), _text("Un débat."), _photo("1.jpg"),
        _text("Atelier 2", "heading"), _text("Un arbre."), _photo("2.jpg"), _photo("3.jpg"),
        _text("À bientôt."),
    ])

    count, sends = _send_post(monkeypatch, item)

    assert count == 1  # one item, however many messages it took
    assert [(s["text"], s["attachments"]) for s in sends] == [
        ("Journée pHARe\n\nDans le cadre du programme.\n\nAtelier 1\n\nUn débat.", ["/tmp/1.jpg"]),
        ("Atelier 2\n\nUn arbre.", ["/tmp/2.jpg", "/tmp/3.jpg"]),
        ("À bientôt.\n\nhttps://ent/blog/post/1", None),
    ]
    assert all(s["preview"] is None and s["voice_note"] is False for s in sends)


def test_a_post_of_text_and_photos_at_its_end_is_one_message(monkeypatch):
    item = _post([_text("Le 2 octobre."), _photo("1.jpg"), _photo("2.jpg")])
    _count, sends = _send_post(monkeypatch, item)
    assert [(s["text"], s["attachments"]) for s in sends] == [
        ("Journée pHARe\n\nLe 2 octobre.\n\nhttps://ent/blog/post/1", ["/tmp/1.jpg", "/tmp/2.jpg"]),
    ]


def test_a_post_that_opens_with_a_photo_still_opens_with_its_title(monkeypatch):
    item = _post([_photo("1.jpg"), _text("Voilà.")], link=None)
    _count, sends = _send_post(monkeypatch, item)
    assert [(s["text"], s["attachments"]) for s in sends] == [
        ("Journée pHARe", ["/tmp/1.jpg"]),
        ("Voilà.", None),
    ]


def test_a_posts_layout_is_its_own_whatever_the_feed_asks_for(monkeypatch):
    cfg = FeedConfig(source="https://a", name="Blog", message_template="{title}!", link_preview=True)
    _count, sends = _send_post(monkeypatch, _post([_text("Un."), _photo("1.jpg")]), cfg)
    assert sends[0]["text"].startswith("Journée pHARe\n\nUn.")
    assert sends[0]["preview"] is None


def test_long_text_is_carried_over_not_cut(monkeypatch):
    paragraphs = [f"Paragraphe {n} " + "é" * 400 for n in range(4)]  # ~815 bytes each
    item = _post([*map(_text, paragraphs), _photo("1.jpg")], link=None)

    _count, sends = _send_post(monkeypatch, item)

    assert all(len(s["text"].encode()) <= run.MESSAGE_MAX_BYTES for s in sends)
    assert "\n\n".join(s["text"] for s in sends) == "Journée pHARe\n\n" + "\n\n".join(paragraphs)
    # The photo comes after the last of the text it follows.
    assert [s["attachments"] for s in sends] == [None, ["/tmp/1.jpg"]]


def test_one_paragraph_over_the_limit_is_cut_between_words():
    text = " ".join(["mot"] * 900)  # 3599 bytes
    pieces = run._chunks([text], run.MESSAGE_MAX_BYTES)
    assert len(pieces) == 2
    assert all(len(p.encode()) <= run.MESSAGE_MAX_BYTES for p in pieces)
    assert " ".join(pieces) == text


def test_more_photos_than_a_message_takes_go_on_in_the_next(monkeypatch):
    photos = [_photo(f"{n}.jpg") for n in range(run.MAX_ATTACHMENTS + 3)]
    _count, sends = _send_post(monkeypatch, _post([_text("La fête."), *photos], link=None))
    assert [(s["text"], len(s["attachments"])) for s in sends] == [
        ("Journée pHARe\n\nLa fête.", run.MAX_ATTACHMENTS),
        ("Journée pHARe", 3),
    ]


def test_a_video_too_big_to_send_is_left_out_of_its_post(monkeypatch, capsys):
    @contextmanager
    def picky(path, **kwargs):
        if path.endswith(".mp4"):
            raise VideoTooBig("the video is too big to send")
        yield [path]

    cfg = FeedConfig(source="https://a", name="Blog")
    item = _post([_text("Chant."), _photo("big.mp4", "video"), _photo("1.jpg")], link=None)
    _patch_feeds(monkeypatch, [cfg], {"https://a": [item]})
    monkeypatch.setattr(run, "split_temp", picky)
    sends = _capture_sends(monkeypatch)

    assert run_feeds("feeds.json") == 1
    assert [(s["text"], s["attachments"]) for s in sends] == [("Journée pHARe\n\nChant.", ["/tmp/1.jpg"])]
    assert "a file left out" in capsys.readouterr().err


def test_a_post_interrupted_part_way_is_finished_not_repeated(monkeypatch):
    cfg = FeedConfig(source="https://a", name="Blog")
    item = _post([_text("Un."), _photo("1.jpg"), _text("Deux."), _photo("2.jpg"), _text("Trois.")], link=None)
    _patch_feeds(monkeypatch, [cfg], {"https://a": [item]})
    monkeypatch.setattr(run, "split_temp", _whole)
    sent, fail = [], [True]

    def flaky_send(text, recipient=None, attachments=None, voice_note=False, preview=None, **kwargs):
        if text.startswith("Deux") and fail[0]:
            fail[0] = False
            raise SignalError("network went away")
        sent.append(text)

    monkeypatch.setattr(run, "send_msg", flaky_send)

    assert run_feeds("feeds.json") == 0  # the feed failed part-way
    assert run_feeds("feeds.json") == 1
    assert sent == ["Journée pHARe\n\nUn.", "Deux.", "Trois."]


def test_a_dry_run_describes_a_posts_messages(monkeypatch, capsys):
    cfg = FeedConfig(source="https://a", name="Blog")
    item = _post([_text("Un."), _photo("1.jpg"), _photo("2.jpg"), _text("Deux.")])
    _patch_feeds(monkeypatch, [cfg], {"https://a": [item]})
    sends = _capture_sends(monkeypatch)

    assert run_feeds("feeds.json", dry_run=True) == 1

    out = capsys.readouterr().out
    assert sends == []
    assert "Journée pHARe (2 message(s))" in out
    assert "[2 file(s)]" in out


# --- members of groups that already exist ----------------------------------


class _Found:
    def __init__(self, groups):
        self._groups = {g.name: g for g in groups}

    def find(self, name):
        return self._groups.get(name)


def _ensure(monkeypatch, tmp_path, groups, *, members="+31611111111", fail=False):
    monkeypatch.setenv("RSSIGNAL_ACCOUNT", "+31600000000")
    monkeypatch.setenv("RSSIGNAL_MEMBERS", members)
    monkeypatch.setenv("RSSIGNAL_LOG", str(tmp_path / "log"))
    updates = []

    def fake_update_group(group_id, *, members=()):
        updates.append((group_id, list(members)))
        if fail:
            raise run.SignalError("Unregistered user")

    monkeypatch.setattr(run, "update_group", fake_update_group)
    feeds = [FeedConfig(source="https://a", name=g.name) for g in groups] + [FeedConfig(source="https://b", name="No group yet")]
    run._ensure_members(feeds, _Found(groups))
    log = (tmp_path / "log").read_text() if (tmp_path / "log").exists() else ""
    return updates, log


def test_members_missing_from_a_feed_group_are_added(monkeypatch, tmp_path):
    groups = [
        SignalGroup(id="A=", name="Alone"),
        SignalGroup(id="B=", name="Has them", members=frozenset({"+31611111111"})),
        SignalGroup(id="C=", name="Asked already", invited=frozenset({"+31611111111"})),
        # In it, with a stale invitation still listed: not waiting on anything.
        SignalGroup(id="D=", name="Both", members=frozenset({"+31611111111"}), invited=frozenset({"+31611111111"})),
    ]

    updates, log = _ensure(monkeypatch, tmp_path, groups)

    assert updates == [("A=", ["+31611111111"])]
    assert "added +31611111111 to 1 group(s)" in log
    # The other way a phone stays silent, said where someone will look.
    assert "1 group invitation(s) not accepted yet" in log


def test_a_member_who_cannot_be_added_is_tried_once_and_reported(monkeypatch, tmp_path, capsys):
    groups = [SignalGroup(id="A=", name="One"), SignalGroup(id="B=", name="Two")]

    updates, log = _ensure(monkeypatch, tmp_path, groups, fail=True)

    assert len(updates) == 1
    assert "could not add +31611111111 to 'One': Unregistered user" in log
    assert "Could not add" in capsys.readouterr().err


def test_no_members_means_no_group_is_touched(monkeypatch, tmp_path):
    updates, log = _ensure(monkeypatch, tmp_path, [SignalGroup(id="A=", name="Alone")], members="")
    assert updates == [] and log == ""


def test_an_invitation_that_never_arrived_is_withdrawn_and_made_again(monkeypatch, tmp_path):
    monkeypatch.setenv("RSSIGNAL_ACCOUNT", "+31600000000")
    monkeypatch.setenv("RSSIGNAL_MEMBERS", "+31611111111")
    monkeypatch.setenv("RSSIGNAL_LOG", str(tmp_path / "log"))
    monkeypatch.setenv("RSSIGNAL_LOCK", str(tmp_path / "lock"))
    groups = [
        SignalGroup(id="A=", name="Waiting", invited=frozenset({"+31611111111"})),
        SignalGroup(id="B=", name="Joined", members=frozenset({"+31611111111"})),
        # Somebody else's open invitation is not rssignal's to touch.
        SignalGroup(id="C=", name="Stranger", invited=frozenset({"+31699999999"})),
    ]
    config = tmp_path / "feeds.json"
    config.write_text(__import__("json").dumps({"feeds": [{"group_name": g.name, "source": g.name} for g in groups]}))
    monkeypatch.setattr(run, "receive", lambda: None)
    monkeypatch.setattr(run, "list_groups", lambda: list(groups))
    calls = []
    monkeypatch.setattr(run, "update_group", lambda gid, **k: calls.append((gid, k)))

    assert run.reinvite_members(str(config)) == 1

    assert calls == [("A=", {"uninvite": ["+31611111111"]}), ("A=", {"members": ["+31611111111"]})]
    assert "1 invitation(s) made again" in (tmp_path / "log").read_text()


def test_members_in_a_group_are_made_its_admins(monkeypatch, tmp_path):
    monkeypatch.setenv("RSSIGNAL_ACCOUNT", "+31600000000")
    monkeypatch.setenv("RSSIGNAL_MEMBERS", "+31611111111")
    monkeypatch.setenv("RSSIGNAL_LOG", str(tmp_path / "log"))
    me = frozenset({"+31611111111"})
    groups = [
        SignalGroup(id="A=", name="Plain member", members=me),
        SignalGroup(id="B=", name="Admin already", members=me, admins=me),
        # An invitation cannot be made an admin; that waits until it is accepted.
        SignalGroup(id="C=", name="Only invited", invited=me),
    ]
    calls = []
    monkeypatch.setattr(run, "update_group", lambda gid, **k: calls.append((gid, k)))

    run._ensure_members([FeedConfig(source="https://a", name=g.name) for g in groups], _Found(groups))

    assert calls == [("A=", {"admins": ["+31611111111"]})]
    assert "made +31611111111 an admin of 1 group(s)" in (tmp_path / "log").read_text()


# --- Several feeds in one group ---------------------------------------------

T0 = datetime(2026, 11, 20, 8, 0, tzinfo=timezone.utc)


def _at(title, hours):
    return FeedItem(title=title, description="", published=T0 + timedelta(hours=hours))


def _shared_group(description):
    return SignalGroup(id="school=", name="School", description=description)


def _marks_written(calls):
    from rssignal.watermark import read_marks

    return read_marks(calls["updated"][-1]["description"])


def test_two_feeds_in_one_group_keep_a_watermark_each(monkeypatch):
    # The blog's last post is older than the menu's last day: one marker for
    # both would make the blog skip it, whichever came first in a run.
    blog = FeedConfig(source="Blog", name="School")
    menu = FeedConfig(source="Cantine", name="School")
    group = _shared_group(
        f"{format_watermark(T0, 'Blog')}\n{format_watermark(T0 + timedelta(hours=20), 'Cantine')}"
    )
    calls = _patch_feeds(
        monkeypatch,
        [menu, blog],
        {"Blog": [_at("post", 2)], "Cantine": [_at("lundi", 20), _at("mardi", 44)]},
        groups=[group],
    )
    sends = _capture_sends(monkeypatch)

    assert run_feeds("feeds.json") == 2
    assert [s["text"].splitlines()[0] for s in sends] == ["mardi", "post"]
    assert _marks_written(calls) == {
        "Cantine": T0 + timedelta(hours=44),
        "Blog": T0 + timedelta(hours=2),
    }


def test_the_second_feed_of_a_group_sees_what_the_first_wrote(monkeypatch):
    blog = FeedConfig(source="Blog", name="School")
    menu = FeedConfig(source="Cantine", name="School")
    group = _shared_group(
        f"{format_watermark(T0, 'Blog')}\n{format_watermark(T0, 'Cantine')}"
    )
    calls = _patch_feeds(
        monkeypatch,
        [blog, menu],
        {"Blog": [_at("post", 1)], "Cantine": [_at("lundi", 2)]},
        groups=[group],
    )
    _capture_sends(monkeypatch)

    run_feeds("feeds.json")

    # Writing the menu's marker must not put the blog's back where it was.
    assert _marks_written(calls) == {
        "Blog": T0 + timedelta(hours=1),
        "Cantine": T0 + timedelta(hours=2),
    }


def test_a_group_gaining_a_feed_carries_on_from_its_plain_watermark(monkeypatch):
    blog = FeedConfig(source="Blog", name="School")
    menu = FeedConfig(source="Cantine", name="School")
    group = _shared_group(f"Our school.\n\n{format_watermark(T0)}")
    calls = _patch_feeds(
        monkeypatch,
        [blog, menu],
        {"Blog": [_at("old post", -5)], "Cantine": [_at("lundi", 3)]},
        groups=[group],
    )
    sends = _capture_sends(monkeypatch)

    assert run_feeds("feeds.json") == 1
    assert [s["text"].splitlines()[0] for s in sends] == ["lundi"]
    description = calls["updated"][-1]["description"]
    assert description.startswith("Our school.\n\n")
    assert _marks_written(calls) == {"Blog": T0, "Cantine": T0 + timedelta(hours=3)}


def test_a_group_of_one_feed_keeps_its_plain_watermark(monkeypatch):
    calls = _patch_feeds(
        monkeypatch,
        [FeedConfig(source="Blog", name="School")],
        {"Blog": [_at("post", 1)]},
        groups=[_shared_group(format_watermark(T0))],
    )
    _capture_sends(monkeypatch)

    run_feeds("feeds.json")

    assert calls["updated"][-1]["description"] == format_watermark(T0 + timedelta(hours=1))


def test_members_are_added_once_to_a_group_two_feeds_share(monkeypatch):
    blog = FeedConfig(source="Blog", name="School")
    menu = FeedConfig(source="Cantine", name="School")
    monkeypatch.setenv("RSSIGNAL_MEMBERS", "+31600000001")
    monkeypatch.setattr(run, "get_members", lambda account="": ("+31600000001",))
    updated = []
    monkeypatch.setattr(run, "update_group", lambda gid, **kw: updated.append((gid, kw)))
    resolver = run._GroupResolver()
    monkeypatch.setattr(run, "receive", lambda: None)
    monkeypatch.setattr(run, "list_groups", lambda: [_shared_group("")])

    run._ensure_members([blog, menu], resolver)

    assert updated == [("school=", {"members": ["+31600000001"]})]
