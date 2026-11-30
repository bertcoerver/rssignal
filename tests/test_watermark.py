"""Tests for rssignal.watermark (pure string/datetime work — nothing shells out).

Every description here is invented. Real group descriptions carry real feed
names, and those don't belong in a tracked file.
"""

from datetime import datetime, timezone

from rssignal.watermark import (
    compose_description,
    format_watermark,
    read_watermark,
    shorten,
    strip_watermark,
)

WHEN = datetime(2026, 7, 23, 10, 3, 0, tzinfo=timezone.utc)
BLURB = "A made-up show about made-up things."


def test_compose_then_read_round_trips():
    description = compose_description(BLURB, WHEN, limit=480)
    assert read_watermark(description) == WHEN
    assert strip_watermark(description) == BLURB


def test_composed_description_keeps_the_blurb_readable():
    # The marker goes on its own line so the blurb still reads as a blurb.
    assert compose_description(BLURB, WHEN, limit=480) == (
        f"{BLURB}\n\n[rssignal 2026-07-23T10:03:00+00:00]"
    )


def test_compose_normalises_to_utc():
    from datetime import timedelta

    local = WHEN.astimezone(timezone(timedelta(hours=2)))
    assert format_watermark(local) == format_watermark(WHEN)


def test_read_watermark_of_a_plain_blurb_is_none():
    assert read_watermark(BLURB) is None
    assert read_watermark("") is None


def test_read_watermark_of_a_corrupt_marker_is_none():
    # Somebody editing the description by hand should cost one duplicate item,
    # not a crashed run.
    assert read_watermark(f"{BLURB}\n\n[rssignal yesterday]") is None


def test_read_watermark_takes_the_last_marker():
    # A blurb that quotes the marker must not beat the real one.
    decoy = "[rssignal 2001-01-01T00:00:00+00:00]"
    assert read_watermark(f"{decoy}\n\n{format_watermark(WHEN)}") == WHEN


def test_read_watermark_assumes_utc_when_the_stamp_has_no_zone():
    assert read_watermark("[rssignal 2026-07-23T10:03:00]") == WHEN


def test_strip_watermark_leaves_a_markerless_blurb_alone():
    assert strip_watermark(BLURB) == BLURB


def test_strip_watermark_of_only_a_marker_is_empty():
    assert strip_watermark(format_watermark(WHEN)) == ""


def test_compose_clips_the_blurb_but_never_the_marker():
    long_blurb = "word " * 300
    description = compose_description(long_blurb, WHEN, limit=200)

    assert len(description) <= 200
    # The whole point: the next run can still read where the feed got to.
    assert read_watermark(description) == WHEN
    assert description.endswith(format_watermark(WHEN))
    assert "…" in description


def test_compose_drops_the_blurb_entirely_when_there_is_no_room():
    description = compose_description("word " * 300, WHEN, limit=len(format_watermark(WHEN)))
    assert description == format_watermark(WHEN)


def test_compose_replaces_an_existing_marker_rather_than_stacking_them():
    first = compose_description(BLURB, WHEN, limit=480)
    later = WHEN.replace(hour=18)
    second = compose_description(first, later, limit=480)

    assert second.count("[rssignal") == 1
    assert read_watermark(second) == later


# --- the legacy pace marker, from when rssignal paced feeds ----------------


LEGACY = "[rssignal-paced 2026-08-08T09:12:44+00:00]"


def test_a_legacy_pace_marker_is_not_a_watermark():
    """The space after the name is what keeps them apart."""
    assert read_watermark(LEGACY) is None


def test_recomposing_drops_a_legacy_pace_marker():
    old = f"{BLURB}\n\n{format_watermark(WHEN)}\n{LEGACY}"
    assert strip_watermark(old) == BLURB
    later = compose_description(old, WHEN, limit=480)
    assert "[rssignal-paced" not in later
    assert read_watermark(later) == WHEN


def test_shorten_leaves_short_text_alone():
    assert shorten(BLURB, 480) == BLURB


def test_shorten_cuts_on_a_word_boundary():
    assert shorten("alpha beta gamma delta", 14) == "alpha beta…"


def test_shorten_hard_cuts_a_single_long_word():
    # No space to cut on, so it has to break the word rather than return nothing.
    assert shorten("a" * 40, 10) == "a" * 9 + "…"


# --- Markers named for a source, in a group several feeds share --------------

from rssignal.watermark import advance, read_marks

T = datetime(2026, 11, 30, 4, 0, tzinfo=timezone.utc)
U = datetime(2026, 11, 27, 16, 12, tzinfo=timezone.utc)


def test_a_named_marker_round_trips_with_spaces_in_the_name():
    text = compose_description("A school.", {"Les Acanthes": U, "Cantine": T}, limit=480)
    assert text == (
        "A school.\n\n"
        "[rssignal@Les Acanthes 2026-11-27T16:12:00+00:00]\n"
        "[rssignal@Cantine 2026-11-30T04:00:00+00:00]"
    )
    assert read_watermark(text, "les acanthes") == U
    assert read_watermark(text, "Cantine") == T
    assert strip_watermark(text) == "A school."


def test_a_source_without_its_own_marker_reads_the_plain_one():
    text = f"{format_watermark(U)}\n{format_watermark(T, 'Cantine')}"
    assert read_watermark(text, "Les Acanthes") == U
    assert read_watermark(text, "Cantine") == T
    assert read_watermark(text) == U


def test_advance_in_a_group_of_one_writes_the_plain_marker():
    text = format_watermark(U, "Cantine")
    assert advance(text, "Cantine", T, ("Cantine",)) == {None: T}


def test_advance_hands_the_plain_marker_to_every_feed_of_a_shared_group():
    marks = advance(format_watermark(U), "Cantine", T, ("Les Acanthes", "Cantine"))
    assert marks == {"Les Acanthes": U, "Cantine": T}


def test_advance_drops_the_marker_of_a_feed_that_left_the_group():
    text = f"{format_watermark(U, 'Old')}\n{format_watermark(U, 'Blog')}"
    assert advance(text, "Menu", T, ("Blog", "Menu")) == {"Blog": U, "Menu": T}


def test_a_feed_with_no_mark_yet_is_left_without_one():
    assert advance("", "Menu", T, ("Blog", "Menu")) == {"Menu": T}


def test_the_paced_marker_is_still_not_a_named_one():
    assert read_marks("[rssignal-paced 2026-01-01T00:00:00+00:00]") == {}
