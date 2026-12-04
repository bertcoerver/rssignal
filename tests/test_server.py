"""Tests for rssignal.server (signal-cli and runs are faked; HTTP is real, on localhost)."""

import base64
import json
import threading
import time
from datetime import datetime, timedelta, timezone
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from rssignal import server
from rssignal.server import (
    SendRefused,
    Service,
    decode_attachment,
    next_slot,
    parse_schedule,
    resolve_recipient,
)
from rssignal.signal_cli import SignalGroup

GROUPS = [
    SignalGroup(id="AAAA1111+bbbb/cc=", name="Laundry"),
    SignalGroup(id="LEFT=", name="Old", active=False),
]
PNG = b"\x89PNG\r\n\x1a\n" + b"x" * 20


# --- recipients -------------------------------------------------------------


@pytest.mark.parametrize(
    "to, expected",
    [
        ("+31600000000", "+31600000000"),
        ("group:AAAA1111+bbbb/cc=", "group:AAAA1111+bbbb/cc="),
        ("laundry", "group:AAAA1111+bbbb/cc="),
        ("  Laundry ", "group:AAAA1111+bbbb/cc="),
        # signal-cli-rest-api's spelling: the id, base64'd once more.
        ("group." + base64.b64encode(b"AAAA1111+bbbb/cc=").decode(), "group:AAAA1111+bbbb/cc="),
        # ...or somebody pasted the plain id after "group.".
        ("group.AAAA1111+bbbb/cc=", "group:AAAA1111+bbbb/cc="),
    ],
)
def test_resolve_recipient(to, expected):
    assert resolve_recipient(to, GROUPS) == expected


def test_resolve_recipient_refuses_a_group_it_does_not_have():
    with pytest.raises(SendRefused, match="No group called 'Dishwasher'"):
        resolve_recipient("Dishwasher", GROUPS)


def test_resolve_recipient_never_picks_a_group_that_was_left():
    with pytest.raises(SendRefused):
        resolve_recipient("Old", GROUPS)


# --- attachments ------------------------------------------------------------


def test_decode_attachment_from_bare_base64_guesses_the_type():
    data, ext = decode_attachment(base64.b64encode(PNG).decode(), 0)
    assert data == PNG and ext == ".png"


def test_decode_attachment_from_a_data_uri_takes_its_filename():
    value = "data:image/jpeg;filename=door.jpeg;base64," + base64.b64encode(b"\xff\xd8\xffxx").decode()
    assert decode_attachment(value, 0) == (b"\xff\xd8\xffxx", ".jpeg")


def test_decode_attachment_refuses_nothing():
    with pytest.raises(SendRefused, match="empty"):
        decode_attachment("", 0)


# --- the schedule -----------------------------------------------------------


def test_parse_schedule_sorts_and_refuses_nonsense():
    assert parse_schedule("15:00, 01:30,06:30") == [(1, 30), (6, 30), (15, 0)]
    assert parse_schedule("") == []
    with pytest.raises(ValueError, match="25:00"):
        parse_schedule("25:00")


def test_next_slot_is_today_or_tomorrow():
    tz = timezone(timedelta(hours=1))
    slots = [(1, 30), (15, 0)]
    assert next_slot(slots, datetime(2026, 11, 7, 9, 0, tzinfo=tz)) == datetime(2026, 11, 7, 15, 0, tzinfo=tz)
    assert next_slot(slots, datetime(2026, 11, 7, 15, 0, tzinfo=tz)) == datetime(2026, 11, 8, 1, 30, tzinfo=tz)
    assert next_slot([], datetime(2026, 11, 7, tzinfo=tz)) is None


# --- over HTTP --------------------------------------------------------------


@pytest.fixture
def running(monkeypatch, tmp_path):
    """A real server on a free localhost port, with signal-cli faked out."""
    monkeypatch.setenv("RSSIGNAL_ACCOUNT", "+31600000000")
    sent = []

    def fake_send(text, recipient=None, attachments=None, timeout=None, **kwargs):
        files = [open(path, "rb").read() for path in attachments or []]
        sent.append({"text": text, "recipient": recipient, "files": files})
        # What the real one does besides: note the message, and hand back the
        # timestamp Signal knows it by.
        stamp = 1733222000000 + len(sent)
        server.sent.record(
            timestamp=stamp, recipient=recipient, text=text, attachments=len(files),
            via=kwargs.get("via", ""), tag=kwargs.get("tag", ""),
        )
        return stamp

    monkeypatch.setattr(server, "send_msg", fake_send)
    monkeypatch.setattr(server, "list_groups", lambda: list(GROUPS))
    monkeypatch.setattr(server, "list_accounts", lambda: ["+31600000000"])
    config = tmp_path / "feeds.json"
    config.write_text(json.dumps({"feeds": [{"group_name": "Laundry", "source": "Laundry"}]}))

    def start(**kwargs):
        service = Service(str(config), **kwargs)
        httpd = server.make_server(service, "127.0.0.1", 0)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        service.start()
        base = f"http://127.0.0.1:{httpd.server_address[1]}"
        started.append((httpd, service))
        return base, service

    started = []
    yield start, sent
    for httpd, service in started:
        httpd.shutdown()
        httpd.server_close()
        service.stop()


def _call(base, path, body=None, headers=None):
    data = json.dumps(body).encode() if body is not None else None
    request = Request(base + path, data=data, headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urlopen(request, timeout=10) as response:
            return response.status, json.loads(response.read() or b"{}")
    except HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"{}")


def test_home_assistants_signal_messenger_can_send(running):
    """What pysignalclirestapi does: GET /v1/about, then POST /v2/send, expecting 201."""
    start, sent = running
    base, _ = start()

    status, about = _call(base, "/v1/about")
    assert status == 200 and "v2" in about["versions"] and "mode" in about

    status, reply = _call(base, "/v2/send", {
        "message": "The washing machine is done.",
        "number": "+31600000000",
        "recipients": ["Laundry", "+31611111111"],
        "notify_self": True,
        "text_mode": "normal",
        "base64_attachments": [base64.b64encode(PNG).decode()],
    })
    assert status == 201 and "timestamp" in reply
    assert [(s["recipient"], s["text"]) for s in sent] == [
        ("group:AAAA1111+bbbb/cc=", "The washing machine is done."),
        ("+31611111111", "The washing machine is done."),
    ]
    assert sent[0]["files"] == [PNG]


def test_an_unknown_group_is_an_error_the_integration_can_show(running):
    start, sent = running
    base, _ = start()
    status, reply = _call(base, "/v2/send", {"message": "x", "recipients": ["Dishwasher"]})
    assert status == 400 and "No group called 'Dishwasher'" in reply["error"]
    assert sent == []


def test_api_send_takes_a_name_or_a_list(running):
    start, sent = running
    base, service = start()
    assert _call(base, "/api/send", {"message": "hi", "to": "Laundry"})[0] == 201
    assert _call(base, "/api/send", {"message": "hi", "to": ["+31611111111"]})[0] == 201
    assert len(sent) == 2
    assert service.activity[0]["kind"] == "send"


def test_sending_needs_an_allowed_address_or_the_token(running):
    start, sent = running
    base, service = start(gui_from="10.9.9.9", api_from="10.9.9.9", api_token="s3cret")

    status, reply = _call(base, "/api/send", {"message": "hi", "to": "Laundry"})
    assert status == 403 and "not open to 127.0.0.1" in reply["error"]
    assert _call(base, "/v1/about")[0] == 403

    headers = {"Authorization": "Bearer s3cret"}
    assert _call(base, "/api/send", {"message": "hi", "to": "Laundry"}, headers)[0] == 201
    assert len(sent) == 1
    assert service.activity[-1]["kind"] == "refused"


def test_the_gui_is_only_for_its_own_addresses(running):
    start, _ = running
    base, _ = start(gui_from="10.9.9.9", api_from="127.0.0.1")
    assert _call(base, "/api/status")[0] == 403
    # ...while sending from an API address still works.
    assert _call(base, "/api/send", {"message": "hi", "to": "Laundry"})[0] == 201


def test_the_gui_page_and_status(running):
    start, _ = running
    base, _ = start(schedule=[(6, 30)])
    with urlopen(base + "/", timeout=10) as response:
        page = response.read().decode()
    assert "<title>rssignal</title>" in page and 'fetch(path' in page
    status, info = _call(base, "/api/status")
    assert status == 200
    assert info["account"] == "+31600000000" and info["linked"] is True
    assert info["schedule"] == ["06:30"] and info["next_run"]
    assert info["members"] == []


def test_accounts_come_from_a_running_daemon_not_a_blocking_list_accounts(monkeypatch, tmp_path):
    # A one-shot `listAccounts` waits forever on the lock a live jsonRpc daemon
    # holds, which left the GUI's status card empty.
    class LiveProc:
        def poll(self):
            return None

    class Daemon:
        account = "+31600000000"
        _proc = LiveProc()

    def blocked():
        raise AssertionError("listAccounts must not run while the daemon is up")

    monkeypatch.setattr(server.signal_cli, "_daemon", Daemon())
    monkeypatch.setattr(server, "list_accounts", blocked)
    service = Service(str(tmp_path / "feeds.json"))
    assert service.accounts() == ["+31600000000"]
    assert service.accounts(refresh=True) == ["+31600000000"]


def test_a_run_from_the_gui_reports_what_it_printed(running, monkeypatch):
    start, _ = running

    def fake_run(config, *, dry_run=False):
        print("[Laundry] -> group:AAAA1111+bbbb/cc=: done")
        return 1

    monkeypatch.setattr(server, "run_feeds", fake_run)
    base, _ = start()
    status, job = _call(base, "/api/run", {"dry_run": True})
    assert status == 202
    for _ in range(100):
        status, job = _call(base, f"/api/jobs/{job['id']}")
        if not job["running"]:
            break
        time.sleep(0.05)
    assert job["ok"] is True
    assert job["result"] == "1 item(s) would be sent."
    assert "[Laundry] -> group:AAAA1111+bbbb/cc=: done" in job["output"]


def test_the_latest_items_can_be_sent_again_from_the_gui(running, monkeypatch):
    start, _ = running
    asked = []

    def fake_run(config, **kwargs):
        asked.append(kwargs)
        return 16

    monkeypatch.setattr(server, "run_feeds", fake_run)
    base, _ = start()
    status, job = _call(base, "/api/resend-latest", {})
    assert status == 202
    for _ in range(100):
        status, job = _call(base, f"/api/jobs/{job['id']}")
        if not job["running"]:
            break
        time.sleep(0.05)
    assert asked == [{"dry_run": False, "latest": True}]
    assert job["result"] == "16 latest item(s) sent again."


def test_feeds_overview_reads_the_library_and_the_groups(running, own_library):
    start, _ = running
    folder = own_library / "articles" / "Laundry"
    folder.mkdir(parents=True)
    (folder / "feed.json").write_text(json.dumps({"format": 1, "name": "Laundry"}))
    (folder / "a.json").write_text(json.dumps({"format": 1, "id": "a", "title": "Done", "kind": "text",
                                               "published": "2026-11-07T08:00:00+00:00"}))
    base, _ = start()
    status, reply = _call(base, "/api/feeds")
    assert status == 200
    (row,) = reply["feeds"]
    assert row["group"] == "group:AAAA1111+bbbb/cc="
    assert row["items"] == 1 and row["waiting"] == 1 and row["newest"] == "Done"


def test_fetchit_news_runs_only_for_our_feeds(running, monkeypatch):
    start, _ = running
    runs = []
    gate = threading.Event()

    def fake_run(config, *, dry_run=False):
        runs.append(time.time())
        gate.wait(5)
        return 0

    monkeypatch.setattr(server, "run_feeds", fake_run)
    base, service = start()

    status, reply = _call(base, "/api/fetched", {"feeds": ["Somebody Else's Show"]})
    assert status == 202 and reply["started"] is False and not runs

    status, reply = _call(base, "/api/fetched", {"feeds": ["laundry "]})
    assert status == 202 and reply["started"] is True
    for _ in range(100):
        if runs:
            break
        threading.Event().wait(0.02)
    assert len(runs) == 1

    # News during a run queues exactly one more, after it.
    for _ in range(3):
        assert _call(base, "/api/fetched", {"feeds": ["Laundry"]})[1]["started"] is True
    assert len(runs) == 1
    gate.set()
    for _ in range(300):
        if len(runs) == 2 and service.running() is None:
            break
        threading.Event().wait(0.02)
    threading.Event().wait(0.3)
    assert len(runs) == 2


def test_fetchit_news_needs_api_access(running):
    start, _ = running
    base, _ = start(gui_from="10.9.9.9", api_from="10.9.9.9", api_token="s3cret")
    assert _call(base, "/api/fetched", {"feeds": ["Laundry"]})[0] == 403
    status, reply = _call(base, "/api/fetched", {"feeds": ["Nope"]}, headers={"Authorization": "Bearer s3cret"})
    assert status == 202 and reply["started"] is False


# --- registering an account of its own --------------------------------------


@pytest.fixture
def unregistered(running, monkeypatch):
    """A server whose configured number signal-cli has never heard of."""
    start, _ = running
    known = []
    calls = []
    monkeypatch.setattr(server, "list_accounts", lambda: list(known))

    def fake_register(account, *, captcha=None, voice=False):
        calls.append(("register", account, captcha, voice))
        if not captcha:
            raise server.signal_cli.CaptchaRequired()
        # signal-cli lists the number from here on, long before it works.
        known.append(account)

    def fake_verify(account, code, *, pin=None):
        calls.append(("verify", account, code, pin))
        if code != "123456":
            raise server.signal_cli.SignalSendError("`signal-cli verify` failed: Invalid verification code")

    monkeypatch.setattr(server.signal_cli, "register", fake_register)
    monkeypatch.setattr(server.signal_cli, "verify", fake_verify)
    monkeypatch.setattr(server.signal_cli, "set_profile_name", lambda account, name: calls.append(("name", name)))
    monkeypatch.setattr(server.signal_cli, "set_pin", lambda account, pin: calls.append(("pin", pin)))
    base, service = start()
    return base, service, calls


def test_registering_a_number_from_the_gui(unregistered):
    base, _service, calls = unregistered
    assert _call(base, "/api/status")[1]["linked"] is False

    status, reply = _call(base, "/api/register", {})
    assert status == 200 and reply["state"] == "captcha"

    status, reply = _call(base, "/api/register", {"captcha": "signalcaptcha://tok"})
    assert status == 200 and reply == {"state": "code-sent", "account": "+31600000000", "voice": False}
    # Listed by signal-cli already, and still not an account that can send.
    assert _call(base, "/api/status")[1]["linked"] is False

    status, reply = _call(base, "/api/verify", {"code": "000000"})
    assert status == 502 and "Invalid verification code" in reply["error"]
    assert _call(base, "/api/status")[1]["link"]["state"] == "code-sent"

    status, reply = _call(base, "/api/verify", {"code": "123456", "pin": "4711"})
    assert status == 200 and reply["registered"] is True and reply["locked"] is True
    assert reply["warnings"] == []
    assert calls[-3:] == [("verify", "+31600000000", "123456", "4711"), ("name", "rssignal"), ("pin", "4711")]
    assert _call(base, "/api/status")[1]["linked"] is True


def test_a_registration_survives_a_lock_pin_that_could_not_be_set(unregistered, monkeypatch):
    base, _service, calls = unregistered

    def no_pin(account, pin):
        raise server.signal_cli.SignalSendError("`signal-cli setPin` failed: nope")

    monkeypatch.setattr(server.signal_cli, "set_pin", no_pin)
    _call(base, "/api/register", {"captcha": "tok"})

    status, reply = _call(base, "/api/verify", {"code": "123456", "pin": "4711"})

    assert status == 200 and reply["state"] == "linked" and reply["locked"] is False
    assert len(reply["warnings"]) == 1 and "PIN" in reply["warnings"][0]


def test_verifying_without_a_pin_sets_no_lock(unregistered):
    base, _service, calls = unregistered
    _call(base, "/api/register", {"captcha": "tok"})
    status, reply = _call(base, "/api/verify", {"code": "123456"})
    assert status == 200 and reply["locked"] is False
    assert not any(call[0] == "pin" for call in calls)


def test_registering_is_part_of_the_gui_not_the_send_api(running):
    start, _ = running
    base, _ = start(gui_from="10.9.9.9", api_from="127.0.0.1")
    assert _call(base, "/api/register", {})[0] == 403
    assert _call(base, "/api/verify", {"code": "123456"})[0] == 403


@pytest.mark.guarded
def test_the_send_api_cannot_reach_a_number_that_is_not_a_member(running, monkeypatch):
    start, sent = running
    monkeypatch.setenv("RSSIGNAL_MEMBERS", "+31611111111")
    monkeypatch.setattr(server.signal_cli, "list_groups", lambda *, account=None: list(GROUPS))
    base, service = start()

    status, reply = _call(base, "/v2/send", {"message": "hi", "recipients": ["Laundry", "+31699999999"]})
    assert status == 400 and "+31699999999 is not in RSSIGNAL_MEMBERS" in reply["error"]
    # Not even to the group that came before the stranger in the list.
    assert sent == []
    assert service.activity[-1]["kind"] == "refused"

    assert _call(base, "/api/send", {"message": "hi", "to": ["Laundry", "+31611111111"]})[0] == 201
    assert [s["recipient"] for s in sent] == ["group:AAAA1111+bbbb/cc=", "+31611111111"]

    # A group id nobody listed is no way round it.
    assert _call(base, "/api/send", {"message": "hi", "to": "group:NOT-MINE="})[0] == 400
    assert len(sent) == 2


def test_the_gui_shows_a_rate_limit_and_takes_the_captcha(running, monkeypatch):
    start, _ = running
    monkeypatch.setattr(server.signal_cli, "rate_limit", {"token": "chal-1", "retry_after": 86400, "to": "+31611111111", "at": time.time()})
    submitted = []

    def fake_submit(captcha):
        submitted.append(captcha)
        server.signal_cli.rate_limit = None

    monkeypatch.setattr(server.signal_cli, "submit_challenge", fake_submit)
    base, _ = start()

    shown = _call(base, "/api/status")[1]["rate_limit"]
    assert shown["captcha"] is True and shown["to"] == "+31611111111" and shown["until"]
    # The token stays on the server: the page has no use for it.
    assert "token" not in shown

    assert _call(base, "/api/challenge", {"captcha": "signalcaptcha://x"})[0] == 200
    assert submitted == ["signalcaptcha://x"]
    assert _call(base, "/api/status")[1]["rate_limit"] is None


def test_the_gui_can_rename_the_account(running, monkeypatch):
    start, _ = running
    named = []
    monkeypatch.setattr(server.signal_cli, "set_profile_name", lambda account, name: named.append((account, name)))
    base, _ = start()

    status, reply = _call(base, "/api/profile", {"name": " 📻 Radio "})

    assert status == 200 and reply == {"name": "📻 Radio"}
    assert named == [("+31600000000", " 📻 Radio ")]


def test_the_gui_can_create_a_group_for_notifications(running, monkeypatch):
    start, _ = running
    monkeypatch.setenv("RSSIGNAL_MEMBERS", "+31611111111")
    made = []

    def fake_create(name, *, members=()):
        made.append((name, tuple(members)))
        return SignalGroup(id="NEW=", name=name)

    monkeypatch.setattr(server.signal_cli, "create_group", fake_create)
    monkeypatch.setattr(server.signal_cli, "update_group", lambda gid, **k: made.append((gid, k)))
    base, _ = start()

    status, reply = _call(base, "/api/create-group", {"name": " Home "})
    assert status == 201 and reply["recipient"] == "group:NEW=" and reply["members"] == ["+31611111111"]
    assert made == [("Home", ("+31611111111",)), ("NEW=", {"admins": ("+31611111111",)})]

    # Not a second one beside a group that is already there, whatever its case.
    status, reply = _call(base, "/api/create-group", {"name": "laundry"})
    assert status == 400 and "already a group" in reply["error"]
    assert _call(base, "/api/create-group", {"name": "  "})[0] == 400
    assert len(made) == 2


# --- what was sent, and changing it -----------------------------------------


@pytest.fixture
def changes(monkeypatch):
    """signal-cli's edit and delete, faked: they note the change and are listed here."""
    made = []

    def fake_edit(text, recipient, timestamp, **kwargs):
        made.append(("edit", recipient, timestamp, text))
        server.sent.mark_edited(timestamp, recipient, text)
        return text

    def fake_delete(recipient, timestamp, **kwargs):
        made.append(("delete", recipient, timestamp))
        server.sent.mark_deleted(timestamp, recipient)

    monkeypatch.setattr(server.signal_cli, "edit_msg", fake_edit)
    monkeypatch.setattr(server.signal_cli, "delete_msg", fake_delete)
    return made


def test_a_send_answers_with_an_id_and_the_message_is_listed(running):
    start, _ = running
    base, _ = start()

    status, reply = _call(base, "/api/send", {"message": "The washer is running.", "to": "Laundry", "tag": "washer"})
    assert status == 201
    assert reply["sent"] == ["group:AAAA1111+bbbb/cc="]
    assert reply["messages"] == [{"id": "1733222000001", "to": "Laundry"}]

    status, listing = _call(base, "/api/messages")
    assert status == 200 and listing["days"] == 7 and listing["change_hours"] == 24
    message, = listing["messages"]
    assert message["id"] == "1733222000001" and message["text"] == "The washer is running."
    assert message["to"] == "group:AAAA1111+bbbb/cc=" and message["to_name"] == "Laundry"
    # The test's own address may use the panel, so that is what sent it.
    assert message["via"] == "gui" and message["tag"] == "washer"
    assert message["can_change"] is True and message["edited"] is None and message["deleted"] is None


def test_the_list_says_what_sent_each_message_and_can_be_narrowed(running):
    start, _ = running
    base, _ = start(gui_from="10.9.9.9", api_from="127.0.0.1")
    _call(base, "/api/send", {"message": "by request", "to": "Laundry"})
    _call(base, "/v2/send", {"message": "by home assistant", "recipients": ["+31611111111"]})
    server.sent.record(timestamp=5, recipient="group:AAAA1111+bbbb/cc=", text="an episode", via="feed")

    everything = _call(base, "/api/messages")[1]["messages"]
    assert [(m["text"], m["via"]) for m in everything] == [
        ("an episode", "feed"), ("by home assistant", "signal-cli-rest-api"), ("by request", "api"),
    ]
    assert [m["text"] for m in _call(base, "/api/messages?via=api")[1]["messages"]] == ["by request"]
    assert [m["text"] for m in _call(base, "/api/messages?to=laundry")[1]["messages"]] == ["an episode", "by request"]
    assert _call(base, "/api/messages?to=Dishwasher")[0] == 400


def test_the_signal_messenger_answer_carries_the_real_timestamp(running):
    start, _ = running
    base, _ = start()
    assert _call(base, "/v2/send", {"message": "x", "recipients": ["Laundry"]})[1] == {"timestamp": "1733222000001"}


def test_a_message_can_be_edited_by_id(running, changes):
    start, _ = running
    base, service = start()
    sent_id = _call(base, "/api/send", {"message": "The washer is runing.", "to": "Laundry"})[1]["messages"][0]["id"]

    status, reply = _call(base, "/api/edit", {"id": sent_id, "message": "The washer is running."})

    assert status == 200
    assert reply["message"]["text"] == "The washer is running." and reply["message"]["edited"]
    assert reply["message"]["id"] == sent_id and reply["message"]["to_name"] == "Laundry"
    assert changes == [("edit", "group:AAAA1111+bbbb/cc=", int(sent_id), "The washer is running.")]
    assert service.activity[0]["kind"] == "edit"
    assert _call(base, "/api/messages")[1]["messages"][0]["text"] == "The washer is running."


def test_a_message_can_be_edited_and_deleted_by_its_tag(running, changes):
    """What an automation does: it never saw an id, and knows what it called the message."""
    start, _ = running
    base, service = start()
    _call(base, "/api/send", {"message": "Washer: running", "to": "Laundry", "tag": "washer"})
    _call(base, "/api/send", {"message": "Someone is at the door", "to": "Laundry"})

    assert _call(base, "/api/edit", {"tag": "washer", "to": "Laundry", "message": "Washer: done"})[0] == 200
    status, reply = _call(base, "/api/delete", {"tag": "washer"})

    assert status == 200 and reply["message"]["deleted"] and reply["message"]["can_change"] is False
    assert [c[0] for c in changes] == ["edit", "delete"] and {c[2] for c in changes} == {1733222000001}
    assert service.activity[0]["kind"] == "delete"
    # Nothing is tagged "washer" any more.
    status, reply = _call(base, "/api/delete", {"tag": "washer"})
    assert status == 404 and "tagged 'washer'" in reply["error"]


def test_changing_a_message_is_refused_when_it_cannot_work(running, changes, monkeypatch):
    start, _ = running
    base, _ = start()
    sent_id = _call(base, "/api/send", {"message": "hi", "to": "Laundry"})[1]["messages"][0]["id"]

    assert _call(base, "/api/edit", {"message": "new"})[0] == 400
    assert _call(base, "/api/edit", {"id": "the last one", "message": "new"})[0] == 400
    assert _call(base, "/api/edit", {"id": sent_id, "message": "  "})[0] == 400
    assert _call(base, "/api/delete", {"id": "42"})[0] == 404
    # The right id in the wrong place is not that message.
    assert _call(base, "/api/delete", {"id": sent_id, "to": "+31611111111"})[0] == 404

    # A day on, Signal's apps would ignore the request: say so instead of sending it.
    later = time.time() + 25 * 60 * 60
    monkeypatch.setattr(server.sent.time, "time", lambda: later)
    status, reply = _call(base, "/api/delete", {"id": sent_id})
    assert status == 400 and "more than 24 hours ago" in reply["error"]
    assert _call(base, "/api/messages")[1]["messages"][0]["can_change"] is False
    assert changes == []


def test_a_deleted_message_cannot_be_changed_again(running, changes):
    start, _ = running
    base, _ = start()
    sent_id = _call(base, "/api/send", {"message": "hi", "to": "Laundry"})[1]["messages"][0]["id"]
    assert _call(base, "/api/delete", {"id": sent_id})[0] == 200

    status, reply = _call(base, "/api/edit", {"id": sent_id, "message": "new"})
    assert status == 400 and "already been deleted" in reply["error"]
    assert len(changes) == 1


def test_changing_messages_needs_what_sending_needs(running, changes):
    start, _ = running
    base, _ = start(gui_from="10.9.9.9", api_from="10.9.9.9", api_token="s3cret")
    headers = {"Authorization": "Bearer s3cret"}
    sent_id = _call(base, "/api/send", {"message": "hi", "to": "Laundry"}, headers)[1]["messages"][0]["id"]

    assert _call(base, "/api/messages")[0] == 403
    assert _call(base, "/api/edit", {"id": sent_id, "message": "new"})[0] == 403
    assert _call(base, "/api/delete", {"id": sent_id})[0] == 403
    assert changes == []

    assert _call(base, "/api/messages", headers=headers)[1]["messages"][0]["via"] == "api"
    assert _call(base, "/api/delete", {"id": sent_id}, headers)[0] == 200


def test_a_message_can_be_edited_ten_times_and_then_only_deleted(running, changes):
    start, _ = running
    base, _ = start()
    sent_id = _call(base, "/api/send", {"message": "0%", "to": "Laundry", "tag": "washer"})[1]["messages"][0]["id"]

    for count in range(1, 11):
        status, reply = _call(base, "/api/edit", {"tag": "washer", "message": f"{count * 10}%"})
        assert status == 200
        assert (reply["message"]["edits"], reply["message"]["edits_left"]) == (count, 10 - count)
    assert reply["message"]["can_edit"] is False and reply["message"]["can_change"] is True

    status, reply = _call(base, "/api/edit", {"id": sent_id, "message": "done"})
    assert status == 400 and "edited 10 times" in reply["error"]
    assert len(changes) == 10
    listed = _call(base, "/api/messages")[1]
    assert listed["max_edits"] == 10 and listed["messages"][0]["text"] == "100%"

    assert _call(base, "/api/delete", {"id": sent_id})[0] == 200


def test_a_command_from_signal_shows_in_the_activity(running, monkeypatch):
    posted = []
    monkeypatch.setenv(server.incoming.URL_ENV, "http://example.invalid/hook")
    monkeypatch.setattr(server.incoming, "post", lambda command, message: posted.append(command) or 200)
    start, _ = running
    base, service = start()
    assert server.signal_cli.on_receive == service._received
    assert _call(base, "/api/status")[1]["commands"] is True

    service._received({
        "envelope": {
            "sourceNumber": "+31611111111",
            "sourceName": "Anna",
            "dataMessage": {"timestamp": 1, "message": "/garbage", "groupInfo": {"groupId": "AbC=", "groupName": "Home"}},
        }
    })

    for _ in range(100):
        if service.activity:
            break
        time.sleep(0.02)
    assert posted == ["garbage"]
    assert service.activity[0]["kind"] == "command"
    assert service.activity[0]["text"] == "/garbage from Anna in Home"
    assert service.activity[0]["ok"] is True

    service.stop()
    assert server.signal_cli.on_receive is None


def test_without_a_command_url_nothing_listens(running, monkeypatch):
    monkeypatch.delenv(server.incoming.URL_ENV, raising=False)
    start, _ = running
    base, _service = start()
    assert server.signal_cli.on_receive is None
    assert _call(base, "/api/status")[1]["commands"] is False
