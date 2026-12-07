"""JSON-2: Odoo 19+'s RPC that Odoo 20 does not log a deprecation warning for.

Odoo 20 writes a warning of several lines into its log for every /jsonrpc
call. JSON-2 takes an API key and named arguments only, so the client names
positional arguments where it knows the method, falls back to /jsonrpc where
it cannot, and turns Odoo's errors into the RPCError odoorpc raises, so the
rest of the server handles both transports alike.
"""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import odoorpc
import pytest

from odoo_fast_mcp import connection
from odoo_fast_mcp.json2 import Json2Client, Json2Unavailable, named_arguments

# --- naming positional arguments ----------------------------------------------


def test_known_methods_get_their_parameter_names():
    assert named_arguments("search_read", [[["id", ">", 1]], ["name"]], {"limit": 5}) == (
        None, {"domain": [["id", ">", 1]], "fields": ["name"], "limit": 5},
    )
    assert named_arguments("write", [[7, 8], {"name": "x"}], {}) == ([7, 8], {"vals": {"name": "x"}})
    assert named_arguments("check", ["create"], {"values": {}}) == (None, {"mode": "create", "values": {}})


def test_a_single_id_is_a_list_of_one():
    assert named_arguments("unlink", [7], {}) == ([7], {})


def test_an_unknown_method_takes_leading_ids_and_keywords():
    assert named_arguments("action_confirm", [[3]], {"context": {"a": 1}}) == ([3], {"context": {"a": 1}})
    assert named_arguments("action_confirm", [], {"x": 1}) == (None, {"x": 1})


@pytest.mark.parametrize(
    ("method", "args"),
    [
        ("action_send", [[3], "positional"]),  # unknown method, more than ids
        ("button_draft", [[["state", "=", "x"]]]),  # a domain is not ids
        ("action_x", [[]]),  # an empty list may be a domain
        ("search", [[], 0, 10, "id", "extra"]),  # more than search takes
    ],
)
def test_what_cannot_be_named_goes_to_jsonrpc(method, args):
    assert named_arguments(method, args, {}) is None


def test_a_name_given_twice_goes_to_jsonrpc():
    assert named_arguments("search", [[]], {"domain": []}) is None


# --- the HTTP client against a stand-in Odoo ----------------------------------


class FakeOdoo(ThreadingHTTPServer):
    """Answers /json/2 and /jsonrpc as Odoo 20 does, recording what it was sent."""

    KEY = "k" * 40

    def __init__(self):
        super().__init__(("127.0.0.1", 0), _Handler)
        self.requests = []

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server_address[1]}"


class _Handler(BaseHTTPRequestHandler):
    server: FakeOdoo

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.requests.append((self.path, dict(self.headers), body))
        if self.path == "/jsonrpc":
            args = body["params"]["args"]
            if args[2] != FakeOdoo.KEY:
                return self._send(200, {"jsonrpc": "2.0", "error": {
                    "message": "Odoo Server Error",
                    "data": {"name": "odoo.exceptions.AccessDenied", "message": "Access Denied"}}})
            return self._send(200, {"jsonrpc": "2.0", "result": ["legacy", args[3], args[4], args[5]]})
        if self.headers.get("Authorization") != f"bearer {FakeOdoo.KEY}":
            return self._send(401, {"name": "werkzeug.exceptions.Unauthorized", "message": "Invalid apikey"})
        if self.path == "/json/2/res.users/context_get":
            return self._send(200, {"lang": "en_US", "tz": "Asia/Manila", "uid": 7})
        if self.path == "/json/2/res.partner/write":
            return self._send(422, {"name": "odoo.exceptions.MissingError",
                                    "message": "Record does not exist", "debug": "Traceback"})
        if self.path.startswith("/json/2/no.model/"):
            return self._send(404, {"name": "werkzeug.exceptions.NotFound",
                                    "message": "the model 'no.model' does not exist"})
        return self._send(200, [3, 4])

    def _send(self, status, payload):
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


@pytest.fixture
def odoo():
    server = FakeOdoo()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()


def test_a_call_sends_the_key_the_database_and_named_arguments(odoo):
    client = Json2Client(odoo.url, FakeOdoo.KEY, "db", 5)
    assert client.call("res.partner", "search", domain=[["id", ">", 1]], limit=2) == [3, 4]
    path, headers, body = odoo.requests[-1]
    assert path == "/json/2/res.partner/search"
    assert headers["Authorization"] == f"bearer {FakeOdoo.KEY}"
    assert headers["X-Odoo-Database"] == "db"
    assert body == {"domain": [["id", ">", 1]], "limit": 2}


def test_ids_travel_in_ids(odoo):
    Json2Client(odoo.url, FakeOdoo.KEY, "db", 5).call("res.partner", "unlink", [3])
    assert odoo.requests[-1][2] == {"ids": [3]}


def test_a_password_is_not_a_key(odoo):
    with pytest.raises(Json2Unavailable):
        Json2Client(odoo.url, "a password", "db", 5).call("res.users", "context_get")


def test_an_odoo_error_is_the_rpc_error_odoorpc_raises(odoo):
    # uploads.py tells a 403 from a 400 by info["data"]["name"], as over /jsonrpc
    with pytest.raises(odoorpc.error.RPCError) as caught:
        Json2Client(odoo.url, FakeOdoo.KEY, "db", 5).call("res.partner", "write", [9], vals={})
    assert caught.value.info["data"]["name"] == "odoo.exceptions.MissingError"
    assert "Record does not exist" in str(caught.value)


def test_a_missing_model_is_an_error_not_a_missing_json2(odoo):
    with pytest.raises(odoorpc.error.RPCError):
        Json2Client(odoo.url, FakeOdoo.KEY, "db", 5).call("no.model", "search")


def test_the_jsonrpc_fallback_uses_the_key_as_password(odoo):
    client = Json2Client(odoo.url, FakeOdoo.KEY, "db", 5)
    assert client.execute_kw(7, "res.partner", "action_x", [[3], "y"], {}) == [
        "legacy", "res.partner", "action_x", [[3], "y"],
    ]
    assert odoo.requests[-1][2]["params"]["args"][:3] == ["db", 7, FakeOdoo.KEY]


def test_no_answer_is_a_connection_error():
    with pytest.raises(ConnectionError):
        Json2Client("http://127.0.0.1:9", FakeOdoo.KEY, "db", 1).call("res.users", "context_get")


# --- choosing the transport on connect ----------------------------------------


@pytest.mark.parametrize("version", ["16.0", "17.0", "saas~18.4", None])
def test_before_odoo_19_json2_is_not_tried(odoo, version):
    assert connection._open_json2(version, odoo.url, "db", FakeOdoo.KEY, 5) is None
    assert odoo.requests == []


def test_odoo_19_and_later_with_a_key_use_json2(odoo):
    client, uid, context = connection._open_json2("20.0", odoo.url, "db", FakeOdoo.KEY, 5)
    assert (uid, context) == (7, {"lang": "en_US", "tz": "Asia/Manila"})
    assert client.database == "db"


def test_a_password_on_odoo_20_falls_back_to_jsonrpc(odoo):
    assert connection._open_json2("20.0", odoo.url, "db", "a password", 5) is None
