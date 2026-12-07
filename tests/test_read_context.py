"""Reads take a context of two keys: active_test and allowed_company_ids.

`active_test: false` includes archived records without rewriting the domain;
`allowed_company_ids` reads in some of the user's companies, the first being
the one company-dependent fields are read for. Nothing else is accepted on a
read, and writes keep refusing both.
"""

import asyncio
import json

import pytest

import odoo_fast_mcp.tools.crud as crud
from odoo_fast_mcp.connection import OdooConnectionManager

# --- parsing ------------------------------------------------------------------


@pytest.mark.parametrize("context", [None, "", "{}"])
def test_no_context_is_none(context):
    assert crud._read_context(context) is None


def test_both_keys_are_accepted():
    ctx = {"active_test": False, "allowed_company_ids": [3, 1]}
    assert crud._read_context(json.dumps(ctx)) == ctx


@pytest.mark.parametrize("key", ["lang", "default_user_id", "mail_notrack", "force_company", "uid"])
def test_any_other_key_is_refused_by_name(key):
    with pytest.raises(ValueError, match=key):
        crud._read_context(json.dumps({"active_test": False, key: 1}))


@pytest.mark.parametrize(
    "ctx",
    [{"active_test": "no"}, {"allowed_company_ids": []}, {"allowed_company_ids": [True]},
     {"allowed_company_ids": "1"}],
)
def test_bad_values_are_refused(ctx):
    with pytest.raises(ValueError):
        crud._read_context(json.dumps(ctx))


def test_writes_still_refuse_both():
    for key in crud.READ_CONTEXT_KEYS:
        with pytest.raises(ValueError, match=key):
            crud._quiet_context(json.dumps({key: [1] if key == "allowed_company_ids" else False}))


# --- the tools pass it on -----------------------------------------------------


class _FakeManager:
    web_url = "https://odoo.example.test"

    def __init__(self):
        self.calls = {}

    def search(self, **kw):
        self.calls["search"] = kw
        return []

    def read(self, **kw):
        self.calls["read"] = kw
        return []

    def search_read(self, **kw):
        self.calls["search_read"] = kw
        return []

    def search_count(self, **kw):
        self.calls["search_count"] = kw
        return 0

    def name_search(self, **kw):
        self.calls["name_search"] = kw
        return []

    def read_group(self, **kw):
        self.calls["read_group"] = kw
        return []


def test_every_read_tool_passes_the_context(monkeypatch):
    fake = _FakeManager()
    monkeypatch.setattr(crud, "odoo_manager", fake)
    ctx = '{"active_test": false}'
    asyncio.run(crud.search(model="res.users", context=ctx))
    asyncio.run(crud.read(model="res.users", ids="[1]", context=ctx))
    asyncio.run(crud.search_read(model="res.users", context=ctx))
    asyncio.run(crud.search_count(model="res.users", context=ctx))
    asyncio.run(crud.name_search(model="res.users", context=ctx))
    asyncio.run(crud.read_group(model="res.users", groupby='["share"]', context=ctx))
    tools = ["search", "read", "search_read", "search_count", "name_search", "read_group"]
    assert {name: kw["context"] for name, kw in fake.calls.items()} == {
        name: {"active_test": False} for name in tools
    }


# --- the manager sends it over /jsonrpc ---------------------------------------


class _Model:
    def __init__(self, calls, context):
        self._calls = calls
        self._context = context

    def with_context(self, **kwargs):
        return _Model(self._calls, {**self._context, **kwargs})

    def search_count(self, domain):
        self._calls.append(("search_count", self._context))
        return 4


class _Odoo:
    version = "16.0"

    def __init__(self):
        self.calls = []
        self.env = {"res.users": _Model(self.calls, {"lang": "en_US"})}

    def execute_kw(self, model, method, args, kwargs):
        self.calls.append((method, args, kwargs))
        return []

    def execute(self, model, method, *args):
        self.calls.append((method, args, None))
        return []


def _manager():
    m = OdooConnectionManager()
    m._odoo = _Odoo()
    m._connected = True
    return m


def test_a_count_merges_the_context_over_the_users():
    m = _manager()
    assert m.search_count("res.users", [], context={"active_test": False}) == 4
    assert m._odoo.calls == [("search_count", {"lang": "en_US", "active_test": False})]


def test_a_read_with_fields_sends_it_as_a_keyword():
    m = _manager()
    m.read("res.users", [1], ["name"], context={"active_test": False})
    assert m._odoo.calls == [("read", [[1], ["name"]], {"context": {"active_test": False}})]


def test_a_read_without_context_is_the_call_it_always_was():
    m = _manager()
    m.read("res.users", [1], ["name"])
    assert m._odoo.calls == [("read", ([1], ["name"]), None)]


def test_name_search_sends_it_as_a_keyword():
    m = _manager()
    m.name_search("res.users", "adm", context={"allowed_company_ids": [1]})
    assert m._odoo.calls == [
        ("name_search", ["adm", [], "ilike", 100], {"context": {"allowed_company_ids": [1]}}),
    ]
