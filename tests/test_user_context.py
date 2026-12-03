"""`get_connection_status` names the timezone and the companies, not only the user.

Odoo's datetimes are UTC, and the instructions are the same for every caller,
so the zone a time is shown in comes from here. The user is read with an
explicit field list: a bare read fires every computed field on res.users.
"""

import asyncio

import pytest

import odoo_fast_mcp.tools.connection as connection_tools
from odoo_fast_mcp.connection import OdooConnectionManager


class _Env:
    uid = 7
    db = "db"


class _Odoo:
    version = "16.0"
    env = _Env()

    def __init__(self, tz="Asia/Manila"):
        self.tz = tz
        self.calls = []

    def execute(self, model, method, ids, fields):
        self.calls.append((model, ids, fields))
        if model == "res.users":
            return [{
                "id": 7, "name": "Mark", "login": "mark", "tz": self.tz, "lang": "en_US",
                "company_id": [1, "Main"], "company_ids": [1, 3],
            }]
        return [{"id": 1, "name": "Main"}, {"id": 3, "name": "Branch"}]


def _manager(tz="Asia/Manila"):
    manager = OdooConnectionManager()
    manager._odoo = _Odoo(tz)
    manager._connected = True
    return manager


def test_the_context_names_the_zone_and_the_companies():
    manager = _manager()
    assert manager.get_user_context() == {
        "user_id": 7, "user_name": "Mark", "login": "mark", "tz": "Asia/Manila",
        "lang": "en_US", "company": "Main", "companies": ["Main", "Branch"],
    }
    (_, _, user_fields), (company_model, company_ids, _) = manager._odoo.calls
    assert user_fields == ["name", "login", "tz", "lang", "company_id", "company_ids"]
    assert (company_model, company_ids) == ("res.company", [1, 3])


def test_no_zone_set_is_none_not_false():
    assert _manager(tz=False).get_user_context()["tz"] is None


@pytest.mark.parametrize("connected", [True, False])
def test_the_status_tool_carries_the_context(monkeypatch, connected):
    manager = _manager()
    manager._connected = connected
    monkeypatch.setattr(connection_tools, "odoo_manager", manager)
    status = asyncio.run(connection_tools.get_connection_status())
    if not connected:
        assert status == {"connected": False}
        return
    assert status["tz"] == "Asia/Manila"
    assert (status["database"], status["version"], status["companies"]) == ("db", "16.0", ["Main", "Branch"])
