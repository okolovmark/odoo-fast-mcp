"""A session over JSON-2 does what a session over /jsonrpc does.

On Odoo 19+ with an API key every manager method goes over JSON-2: the user's
lang and tz ride along (JSON-2 replaces the context with the one sent), a read
without fields still asks for binary sizes, and a created record or a posted
message comes back as its id, as /jsonrpc gives it. Odoo 16 never gets here.
"""

import pytest

from odoo_fast_mcp import connection
from odoo_fast_mcp.connection import OdooConnectionManager

USER = {"lang": "fr_FR", "tz": "Asia/Manila"}


class FakeClient:
    """Json2Client stand-in: records calls, answers per method."""

    database = "db"

    def __init__(self, answers=None):
        self.calls = []
        self.legacy = []
        self.answers = answers or {}

    def call(self, model, method, ids=None, **named):
        self.calls.append((model, method, ids, named))
        return self.answers.get(method, [])

    def execute_kw(self, uid, model, method, args, kwargs):
        self.legacy.append((uid, model, method, args, kwargs))
        return "legacy"


class NoLogin:
    """odoorpc.ODOO stand-in that knows its version and must never log in."""

    version = "20.0"

    def __init__(self, *args):
        self.config = {}

    def login(self, *args):
        msg = "a JSON-2 session must not log in over /jsonrpc"
        raise AssertionError(msg)


def json2_manager(answers=None):
    manager = OdooConnectionManager()
    manager._odoo = NoLogin()
    manager._json2, manager._json2_uid, manager._json2_context = FakeClient(answers), 7, dict(USER)
    manager._connected = True
    manager._web_url = "https://odoo.example.test"
    return manager


def test_connect_uses_json2_and_never_logs_in(monkeypatch):
    client = FakeClient({"read": [{"id": 7, "name": "Mark"}]})
    monkeypatch.setattr(connection.odoorpc, "ODOO", NoLogin)
    monkeypatch.setattr(connection, "_open_json2", lambda *args: (client, 7, dict(USER)))
    manager = OdooConnectionManager()
    result = manager.connect("odoo.example.test", 443, "jsonrpc+ssl", "db", "mark", "key")
    assert (result["transport"], result["uid"], result["user"]) == ("json2", 7, "Mark")
    assert (manager.uid, manager.database, manager.target) == (7, "db", "db@https://odoo.example.test")


def test_disconnect_forgets_the_json2_session():
    manager = json2_manager()
    manager.disconnect()
    assert manager.transport == "jsonrpc"
    assert not manager.is_connected


def test_every_call_carries_the_users_lang_and_tz():
    manager = json2_manager()
    manager.search("res.partner", [["id", ">", 1]], limit=5, context={"active_test": False})
    ((_, method, _, named),) = manager._json2.calls
    assert method == "search"
    assert named["context"] == {**USER, "active_test": False}


def test_a_read_without_fields_asks_for_sizes_and_drops_payloads():
    payload = {"content": "PHN2Zz4=", "size": 305, "filename": "avatar_A.svg"}
    manager = json2_manager({"search_read": [{"id": 1, "avatar_128": dict(payload)}]})
    rows = manager.search_read("res.partner", [])
    assert rows == [{"id": 1, "avatar_128": {"size": 305, "filename": "avatar_A.svg"}}]
    ((_, _, _, named),) = manager._json2.calls
    assert named["context"]["bin_size"] is True
    assert named["fields"] is None


def test_a_read_with_fields_is_left_whole():
    payload = {"content": "PHN2Zz4=", "size": 305}
    manager = json2_manager({"read": [{"id": 1, "image_1920": dict(payload)}]})
    assert manager.read("res.partner", [1], ["image_1920"]) == [{"id": 1, "image_1920": payload}]
    assert manager._json2.calls[0][2] == [1]


def test_a_created_record_and_a_posted_message_are_ids():
    manager = json2_manager({"create": [42], "message_post": [99]})
    assert manager.create("res.partner", {"name": "x"}, context={"mail_create_nolog": True}) == 42
    assert manager.message_post("res.partner", 42, "<p>x</p>") == 99
    create, post = manager._json2.calls
    assert create[3]["vals_list"] == {"name": "x"}
    assert create[3]["context"] == {**USER, "mail_create_nolog": True}
    assert post[2] == [42]
    assert post[3]["subtype_xmlid"] == "mail.mt_note"
    assert post[3]["body_is_html"] is True


def test_write_unlink_and_count_name_their_arguments():
    manager = json2_manager({"write": True, "unlink": True, "search_count": 3})
    assert manager.write("res.partner", [1, 2], {"name": "x"}) is True
    assert manager.unlink("res.partner", [1]) is True
    assert manager.search_count("res.partner", [["id", "=", 1]]) == 3
    write, unlink, count = manager._json2.calls
    assert (write[2], write[3]["vals"]) == ([1, 2], {"name": "x"})
    assert unlink[2] == [1]
    assert count[3]["domain"] == [["id", "=", 1]]


def test_execute_names_what_it_can_and_sends_the_rest_over_jsonrpc():
    manager = json2_manager({"action_confirm": True})
    assert manager.execute_kw("sale.order", "action_confirm", [[5]], {}) is True
    assert manager.execute("sale.order", "action_send", [5], "positional") == "legacy"
    assert manager._json2.calls[0][:3] == ("sale.order", "action_confirm", [5])
    assert manager._json2.legacy == [(7, "sale.order", "action_send", [[5], "positional"], {})]


def test_fields_get_leaves_help_out_by_default():
    manager = json2_manager({"fields_get": {}})
    manager.get_model_fields("res.partner")
    assert "help" not in manager._json2.calls[0][3]["attributes"]


def test_the_status_names_the_transport_and_the_user():
    manager = json2_manager({"read": [{
        "id": 7, "name": "Mark", "login": "mark", "tz": "Asia/Manila", "lang": "fr_FR",
        "company_id": [1, "Main"], "company_ids": [1],
    }]})
    context = manager.get_user_context()
    assert (manager.transport, context["user_id"], context["tz"]) == ("json2", 7, "Asia/Manila")


@pytest.mark.parametrize("major", ["16.0", "17.0"])
def test_odoo_16_and_17_stay_on_jsonrpc(monkeypatch, major):
    class Old(NoLogin):
        version = major

        def login(self, *args):
            self.env = type("Env", (), {"uid": 2, "db": "db", "context": {}})()

        def execute(self, model, method, ids, fields):
            return [{"id": 2, "name": "Admin"}]

    tried = []
    monkeypatch.setattr(connection.odoorpc, "ODOO", Old)
    monkeypatch.setattr(connection.Json2Client, "call", lambda *a, **k: tried.append(a))
    result = OdooConnectionManager().connect("h", 8069, "jsonrpc", "db", "admin", "admin")
    assert result["transport"] == "jsonrpc"
    assert tried == []
