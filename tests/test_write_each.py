"""write takes different values per record in one call, on Odoo 19 and later.

The same values on many records was always one call. Different values per
record go through web_save_multi, the method the web client saves a list's
edited rows with: one transaction, so either every record is written or none.
Older versions have no such method and are refused before anything is sent.
"""

import asyncio
import json

import pytest

import odoo_fast_mcp.tools.crud as crud
from odoo_fast_mcp.connection import OdooConnectionManager

UPDATES = [{"id": 42, "values": {"phone": "1"}}, {"id": 43, "values": {"phone": "2"}}]


class _FakeManager:
    def __init__(self):
        self.calls = []

    def write(self, model, ids, values, context=None):
        self.calls.append(("write", ids, values, context))
        return True

    def write_each(self, model, updates, context=None):
        self.calls.append(("write_each", updates, context))
        return [record_id for record_id, _ in updates]


@pytest.fixture
def fake(monkeypatch):
    manager = _FakeManager()
    monkeypatch.setattr(crud, "odoo_manager", manager)
    return manager


def test_updates_go_to_write_each_as_pairs(fake):
    assert asyncio.run(crud.write(
        model="res.partner", updates=json.dumps(UPDATES), context='{"mail_notrack": true}',
    )) is True
    assert fake.calls == [("write_each", [(42, {"phone": "1"}), (43, {"phone": "2"})],
                           {"mail_notrack": True})]


def test_ids_and_values_are_the_call_they_always_were(fake):
    asyncio.run(crud.write(model="res.partner", ids="[1, 2]", values='{"name": "x"}'))
    assert fake.calls == [("write", [1, 2], {"name": "x"}, None)]


@pytest.mark.parametrize(
    "arguments",
    [
        {"ids": "[1]", "values": "{}", "updates": json.dumps(UPDATES)},
        {"ids": "[1]"},
        {"values": "{}"},
        {},
    ],
)
def test_one_form_or_the_other(fake, arguments):
    with pytest.raises(ValueError, match="updates"):
        asyncio.run(crud.write(model="res.partner", **arguments))
    assert fake.calls == []


@pytest.mark.parametrize(
    ("updates", "error"),
    [
        ("{}", TypeError),
        ("[]", ValueError),
        ('[{"id": "42", "values": {}}]', TypeError),
        ('[{"id": 42, "values": []}]', TypeError),
        ('[{"id": true, "values": {}}]', TypeError),
        (json.dumps([*UPDATES, UPDATES[0]]), ValueError),
    ],
)
def test_malformed_updates_are_refused_before_odoo(fake, updates, error):
    with pytest.raises(error):
        asyncio.run(crud.write(model="res.partner", updates=updates))
    assert fake.calls == []


class _Env:
    context = {"lang": "en_US", "uid": 2}


class _Odoo:
    env = _Env()

    def __init__(self, version):
        self.version = version
        self.calls = []

    def execute_kw(self, model, method, args, kwargs):
        self.calls.append((model, method, args, kwargs))
        return [{"id": record_id} for record_id in args[0]]


def _manager(version):
    m = OdooConnectionManager()
    m._odoo = _Odoo(version)
    m._connected = True
    return m


def test_the_manager_calls_web_save_multi_in_the_users_context():
    m = _manager("20.0")
    assert m.write_each("res.partner", [(42, {"phone": "1"}), (43, {"phone": "2"})],
                        context={"mail_notrack": True}) == [42, 43]
    assert m._odoo.calls == [("res.partner", "web_save_multi",
                              [[42, 43], [{"phone": "1"}, {"phone": "2"}]],
                              {"specification": {},
                               "context": {"lang": "en_US", "uid": 2, "mail_notrack": True}})]


@pytest.mark.parametrize("version", ["16.0", "17.0", "18.0"])
def test_before_odoo_19_nothing_is_sent(version):
    m = _manager(version)
    with pytest.raises(ValueError, match="Odoo 19 or later"):
        m.write_each("res.partner", [(42, {"phone": "1"})])
    assert m._odoo.calls == []
