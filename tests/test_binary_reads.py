"""A read without a field list brings back each binary as its size, not its bytes.

Without `fields`, Odoo reads every field, and a binary as base64: twenty
partners measured 273 KB, 154 KB of it avatars and images, all of it in the
model's context for nothing. Up to Odoo 19 the `bin_size` context turns each
binary into a size such as "2.43 Kb". Odoo 20 ignores it and reads a binary as
{content, size, filename}, so the content is dropped after the read. A binary
named in `fields` is asked for, and still comes back whole.
"""

import pytest

from odoo_fast_mcp.connection import OdooConnectionManager

AVATAR_20 = {"content": "PHN2Zz4uLi48L3N2Zz4=", "size": 2489, "filename": "avatar_128"}


class _Model:
    """odoorpc model stand-in: records the context a search_read carries."""

    def __init__(self, odoo, context):
        self._odoo = odoo
        self._context = context

    def with_context(self, **kwargs):
        return _Model(self._odoo, {**self._context, **kwargs})

    def search_read(self, domain, fields=None, offset=0, limit=None, order=None):
        self._odoo.calls.append(("search_read", fields, self._context))
        return [dict(row) for row in self._odoo.rows]


class _Odoo:
    def __init__(self, rows, version="16.0"):
        self.rows = rows
        self.version = version
        self.calls = []
        self.env = {"res.partner": _Model(self, {"lang": "en_US", "tz": "Asia/Manila"})}

    def execute(self, model, method, *args):
        self.calls.append(("execute", model, method, args))
        return [dict(row) for row in self.rows]

    def execute_kw(self, model, method, args, kwargs):
        self.calls.append(("execute_kw", model, method, args, kwargs))
        return [dict(row) for row in self.rows]


def _manager(rows, version="16.0") -> OdooConnectionManager:
    manager = OdooConnectionManager()
    manager._odoo = _Odoo(rows, version)
    manager._connected = True
    return manager


def test_read_without_fields_asks_odoo_for_binary_sizes():
    manager = _manager([{"id": 7, "name": "Azure", "avatar_128": "2.43 Kb"}])
    records = manager.read("res.partner", [7])
    assert manager._odoo.calls == [
        ("execute_kw", "res.partner", "read", [[7], []], {"context": {"bin_size": True}}),
    ]
    assert records == [{"id": 7, "name": "Azure", "avatar_128": "2.43 Kb"}]


def test_read_with_fields_is_the_call_it_always_was():
    manager = _manager([{"id": 7, "image_1920": "iVBORw0KGgo="}])
    records = manager.read("res.partner", [7], ["image_1920"])
    assert manager._odoo.calls == [("execute", "res.partner", "read", ([7], ["image_1920"]))]
    assert records[0]["image_1920"] == "iVBORw0KGgo="


def test_search_read_without_fields_adds_bin_size_to_the_user_context():
    manager = _manager([{"id": 7, "avatar_128": "2.43 Kb"}])
    manager.search_read("res.partner", [])
    assert manager._odoo.calls == [
        ("search_read", None, {"lang": "en_US", "tz": "Asia/Manila", "bin_size": True}),
    ]


@pytest.mark.parametrize("fields", [None, []])
def test_an_empty_field_list_counts_as_none(fields):
    manager = _manager([{"id": 7}])
    manager.search_read("res.partner", [], fields=fields)
    ((_, _, context),) = manager._odoo.calls
    assert context["bin_size"] is True


def test_search_read_with_fields_keeps_the_user_context_alone():
    manager = _manager([{"id": 7, "name": "Azure"}])
    manager.search_read("res.partner", [], fields=["name"])
    assert manager._odoo.calls == [("search_read", ["name"], {"lang": "en_US", "tz": "Asia/Manila"})]


@pytest.mark.parametrize("call", ["read", "search_read"])
def test_on_odoo_20_the_content_is_dropped_and_the_size_kept(call):
    manager = _manager([{"id": 7, "avatar_128": dict(AVATAR_20), "image_1920": False}], "20.0")
    records = manager.read("res.partner", [7]) if call == "read" else manager.search_read("res.partner")
    assert records == [{"id": 7, "avatar_128": {"size": 2489, "filename": "avatar_128"}, "image_1920": False}]


def test_on_odoo_20_a_binary_named_in_fields_comes_back_whole():
    manager = _manager([{"id": 7, "avatar_128": dict(AVATAR_20)}], "20.0")
    assert manager.search_read("res.partner", [], fields=["avatar_128"])[0]["avatar_128"] == AVATAR_20


@pytest.mark.parametrize(
    "value",
    [
        {"content": "x", "size": 1, "mimetype": "text/plain"},  # a key a binary never has
        {"12": 100.0},  # an analytic distribution
        {"content": "x"},  # no size
    ],
)
def test_a_dict_that_is_not_a_binary_is_left_alone(value):
    manager = _manager([{"id": 7, "data": dict(value)}], "20.0")
    assert manager.search_read("res.partner")[0]["data"] == value


@pytest.mark.parametrize(
    ("version", "field"),
    [("16.0", "datas"), ("17.0", "datas"), ("saas~19.2", "datas"), ("20.0", "raw"), ("21.0", "raw")],
)
def test_the_attachment_content_field_follows_the_version(version, field):
    assert _manager([], version).attachment_content_field == field
