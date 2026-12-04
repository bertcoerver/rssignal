"""Commands: a /word in a received message, posted on to whoever listens."""

import io
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from rssignal import incoming, signal_cli

ACCOUNT = "+31600000000"


def group_message(text, **data):
    return {
        "envelope": {
            "source": "+31611111111",
            "sourceNumber": "+31611111111",
            "sourceName": "Anna",
            "timestamp": 1733222000000,
            "dataMessage": {
                "timestamp": 1733222000000,
                "message": text,
                "groupInfo": {"groupId": "AbC=", "groupName": "Home", "type": "DELIVER"},
                **data,
            },
        },
        "account": ACCOUNT,
    }


@pytest.mark.parametrize(
    "text, expected",
    [
        ("/garbage", ["garbage"]),
        ("hey /Garbage please", ["garbage"]),
        ("/garbage, and /laundry.", ["garbage", "laundry"]),
        ("/garbage /garbage", ["garbage"]),
        ("line one\n/garbage", ["garbage"]),
        ("and/or", []),
        ("https://example.com/garbage", []),
        ("/usr/bin/env", []),
        ("12/05", []),
        ("/ garbage", []),
        ("/1st", []),
        ("", []),
    ],
)
def test_what_counts_as_a_command(text, expected):
    assert incoming.commands(text) == expected


def test_a_group_message_is_answered_in_its_group():
    assert incoming.parse(group_message("/garbage")) == {
        "text": "/garbage",
        "from": "+31611111111",
        "from_name": "Anna",
        "to": "group:AbC=",
        "group": "Home",
        "timestamp": 1733222000000,
    }


def test_a_direct_message_is_answered_to_its_sender():
    params = group_message("/garbage")
    del params["envelope"]["dataMessage"]["groupInfo"]
    message = incoming.parse(params)
    assert message["to"] == "+31611111111"
    assert message["group"] == ""


def test_what_the_owner_writes_on_their_phone_counts():
    params = {
        "envelope": {
            "source": ACCOUNT,
            "sourceNumber": ACCOUNT,
            "sourceName": "Me",
            "timestamp": 5,
            "syncMessage": {
                "sentMessage": {
                    "destination": None,
                    "timestamp": 5,
                    "message": "/garbage",
                    "groupInfo": {"groupId": "AbC=", "type": "DELIVER"},
                }
            },
        }
    }
    message = incoming.parse(params, ACCOUNT)
    assert message["from"] == ACCOUNT
    assert message["to"] == "group:AbC="


def test_what_the_owner_writes_to_one_person_is_answered_there():
    params = {
        "envelope": {
            "sourceNumber": ACCOUNT,
            "syncMessage": {"sentMessage": {"destinationNumber": "+31622222222", "timestamp": 5, "message": "/x"}},
        }
    }
    assert incoming.parse(params, ACCOUNT)["to"] == "+31622222222"


def test_a_subscription_wraps_the_same_thing():
    assert incoming.parse({"subscription": 0, "result": group_message("/garbage")})["text"] == "/garbage"


@pytest.mark.parametrize(
    "envelope",
    [
        {"receiptMessage": {"isDelivery": True}},
        {"typingMessage": {"action": "STARTED"}},
        {"editMessage": {"targetSentTimestamp": 1, "dataMessage": {"message": "/garbage"}}},
        {"dataMessage": {"message": None, "reaction": {"emoji": "👍"}}},
        {"syncMessage": {"readMessages": []}},
        {"syncMessage": {}},
    ],
)
def test_what_is_not_a_text_is_nothing(envelope):
    assert incoming.parse({"envelope": {"sourceNumber": "+31611111111", **envelope}}) is None


@pytest.mark.parametrize("params", [None, [], "x", {}, {"envelope": None}])
def test_garbage_in_is_nothing(params):
    assert incoming.parse(params) is None


@pytest.fixture
def listener(monkeypatch):
    """A web server that notes what it is sent."""
    got = []
    arrived = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            got.append({"path": self.path, "auth": self.headers.get("Authorization"), "body": body})
            status = 404 if "missing" in self.path else 200
            self.send_response(status)
            self.end_headers()
            arrived.set()

        def log_message(self, *args):
            pass

    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    yield base, got, arrived
    httpd.shutdown()
    httpd.server_close()


def run(params, **kwargs):
    """handle(), waited for."""
    done = threading.Event()
    noted = []

    def note(*args):
        noted.append(args)
        if len(noted) == kwargs.get("expect", 1):
            done.set()

    incoming.handle(params, account=ACCOUNT, note=note)
    done.wait(5)
    return noted


def test_a_command_is_posted_with_where_to_answer(listener, monkeypatch):
    base, got, _ = listener
    monkeypatch.setenv(incoming.URL_ENV, base + "/events/rssignal_command")
    monkeypatch.setenv(incoming.TOKEN_ENV, "s3cret")

    noted = run(group_message("/garbage please"))

    assert got == [
        {
            "path": "/events/rssignal_command",
            "auth": "Bearer s3cret",
            "body": {
                "command": "garbage",
                "text": "/garbage please",
                "from": "+31611111111",
                "from_name": "Anna",
                "to": "group:AbC=",
                "group": "Home",
                "timestamp": 1733222000000,
            },
        }
    ]
    assert [(n[0], n[2], n[3]) for n in noted] == [("garbage", 200, "")]


def test_the_command_can_be_part_of_the_address(listener, monkeypatch):
    base, got, _ = listener
    monkeypatch.setenv(incoming.URL_ENV, base + "/webhook/rssignal_{command}")
    monkeypatch.delenv(incoming.TOKEN_ENV, raising=False)

    run(group_message("/garbage and /laundry"), expect=2)

    assert [g["path"] for g in got] == ["/webhook/rssignal_garbage", "/webhook/rssignal_laundry"]
    assert got[0]["auth"] is None


def test_a_refusal_is_reported_not_raised(listener, monkeypatch):
    base, _, _ = listener
    monkeypatch.setenv(incoming.URL_ENV, base + "/missing")
    assert run(group_message("/garbage"))[0][2] == 404


def test_nobody_listening_is_reported_not_raised(monkeypatch):
    monkeypatch.setenv(incoming.URL_ENV, "http://127.0.0.1:9/nothing")
    command, _, status, error = run(group_message("/garbage"))[0]
    assert (command, status) == ("garbage", None)
    assert error


def test_a_message_without_a_command_goes_nowhere(listener, monkeypatch):
    base, got, arrived = listener
    monkeypatch.setenv(incoming.URL_ENV, base)
    incoming.handle(group_message("what's for dinner? and/or lunch"), account=ACCOUNT)
    assert not arrived.wait(0.3)
    assert got == []


def test_without_a_url_nothing_is_even_parsed(monkeypatch):
    monkeypatch.delenv(incoming.URL_ENV, raising=False)
    monkeypatch.setattr(incoming, "parse", lambda *a: pytest.fail("parsed a message nobody asked for"))
    incoming.handle(group_message("/garbage"), account=ACCOUNT)


# the daemon's side: what it does with a notification


class FakeProc:
    def __init__(self, lines):
        self.stdout = io.StringIO("".join(json.dumps(line) + "\n" for line in lines))


def test_the_daemon_hands_notifications_to_whoever_asked(monkeypatch):
    seen = []
    monkeypatch.setattr(signal_cli, "on_receive", seen.append)
    rpc = signal_cli._JsonRpc(ACCOUNT)
    rpc._proc = FakeProc(
        [
            {"jsonrpc": "2.0", "method": "receive", "params": group_message("/garbage")},
            {"jsonrpc": "2.0", "id": "1", "result": {"timestamp": 1}},
            {"jsonrpc": "2.0", "method": "somethingElse", "params": {}},
        ]
    )
    rpc._read()
    assert seen == [group_message("/garbage")]
    assert "1" in rpc._pending  # replies still reach whoever waits for them


def test_a_hook_that_fails_does_not_stop_the_reader(monkeypatch):
    def broken(params):
        raise RuntimeError("no")

    monkeypatch.setattr(signal_cli, "on_receive", broken)
    rpc = signal_cli._JsonRpc(ACCOUNT)
    rpc._proc = FakeProc(
        [
            {"jsonrpc": "2.0", "method": "receive", "params": {}},
            {"jsonrpc": "2.0", "id": "1", "result": {}},
        ]
    )
    rpc._read()
    assert "1" in rpc._pending


def test_by_default_notifications_are_dropped():
    assert signal_cli.on_receive is None
