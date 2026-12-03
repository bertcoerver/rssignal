"""Tests for rssignal.sent: the record of what went out, kept to edit or delete it."""

import json
import time

from rssignal import sent


def _record(timestamp, text="hello", recipient="group:G=", **kwargs):
    sent.record(timestamp=timestamp, recipient=recipient, text=text, **kwargs)


def test_a_send_is_remembered_newest_first():
    _record(1000, "one", via="feed")
    _record(2000, "two", via="api", tag="washer", attachments=1)

    newest, oldest = sent.recent()
    assert (newest["timestamp"], newest["text"], newest["via"], newest["tag"]) == (2000, "two", "api", "washer")
    assert newest["attachments"] == 1 and newest["edited"] is None and newest["deleted"] is None
    assert oldest["timestamp"] == 1000


def test_a_message_is_found_by_timestamp_or_by_its_newest_tag():
    _record(1000, "started", tag="washer")
    _record(2000, "started again", tag="washer")
    _record(3000, "elsewhere", recipient="+31611111111", tag="washer")

    assert sent.find(timestamp=1000)["text"] == "started"
    assert sent.find(tag="washer")["text"] == "elsewhere"
    assert sent.find(tag="washer", recipient="group:G=")["text"] == "started again"
    assert sent.find(timestamp=1000, recipient="+31611111111") is None
    assert sent.find(tag="dryer") is None


def test_a_tag_moves_past_a_deleted_message():
    _record(1000, "started", tag="washer")
    _record(2000, "started again", tag="washer")
    sent.mark_deleted(2000, "group:G=")

    assert sent.find(tag="washer")["timestamp"] == 1000
    # ...but its own id still finds it, to say that it is gone.
    assert sent.find(timestamp=2000)["deleted"]


def test_an_edit_replaces_the_text_and_is_counted():
    _record(1000, "runing")
    sent.mark_edited(1000, "group:G=", "running")
    sent.mark_edited(1000, "group:G=", "done")

    entry = sent.find(timestamp=1000)
    assert entry["text"] == "done" and entry["edits"] == 2 and entry["edited"]


def test_only_a_fresh_undeleted_message_with_a_timestamp_can_change(monkeypatch):
    _record(1000)
    _record(None, "no timestamp came back")
    fresh, = [e for e in sent.recent() if e["timestamp"]]
    nameless, = [e for e in sent.recent() if not e["timestamp"]]
    assert sent.changeable(fresh) and not sent.changeable(nameless)

    sent.mark_deleted(1000, "group:G=")
    assert not sent.changeable(sent.find(timestamp=1000))

    _record(2000)
    later = time.time() + sent.CHANGE_WINDOW + 60
    monkeypatch.setattr(sent.time, "time", lambda: later)
    assert not sent.changeable(sent.find(timestamp=2000))


def test_what_is_older_than_a_week_is_forgotten(monkeypatch):
    _record(1000, "old")
    later = time.time() + sent.KEEP_DAYS * 24 * 60 * 60 + 60
    monkeypatch.setattr(sent.time, "time", lambda: later)
    assert sent.recent() == []

    _record(2000, "new")
    with open(sent.path(), encoding="utf-8") as fh:
        assert [e["text"] for e in json.load(fh)] == ["new"]


def test_a_broken_file_is_an_empty_record_and_never_an_error(tmp_path, monkeypatch):
    with open(sent.path(), "w", encoding="utf-8") as fh:
        fh.write('[{"at": "yesterday"}, 7, {"at": 1, "attachments": "many"}')
    assert sent.recent() == []
    _record(1000)
    assert len(sent.recent()) == 1

    # Nowhere to write: the send that asked is not made to fail for it.
    blocker = tmp_path / "file"
    blocker.write_text("")
    monkeypatch.setenv(sent.SENT_ENV, str(blocker / "sent.json"))
    _record(2000)
    assert sent.recent() == []
