"""read_group on Odoo 19 and later goes through formatted_read_group.

Odoo 19 deprecated read_group(domain, fields, groupby, ..., orderby, lazy) over
RPC, and Odoo 20's read_group has another signature and returns tuples: the
old call fails there. The tool keeps its arguments and its answer: aggregates
are named as formatted_read_group wants them, and each row comes back under
the old keys, `__domain` the group's whole domain again.
"""

import pytest

from odoo_fast_mcp.connection import OdooConnectionManager


class _Env:
    uid = 2
    db = "db"
    context = {"lang": "en_US", "tz": "Asia/Manila", "uid": 2}


class _Odoo:
    version = "20.0"
    env = _Env()

    def __init__(self, rows, aggregators=None):
        self.rows = rows
        self.aggregators = aggregators or {}
        self.calls = []

    def execute_kw(self, model, method, args, kwargs):
        self.calls.append((model, method, args, kwargs))
        if method == "fields_get":
            return {name: {"aggregator": agg} for name, agg in self.aggregators.items()}
        return [dict(row) for row in self.rows]


def manager(rows, aggregators=None):
    m = OdooConnectionManager()
    m._odoo = _Odoo(rows, aggregators)
    m._connected = True
    return m


ROW = {"stage_id": [3, "Done"], "__count": 4, "__extra_domain": [["stage_id", "=", 3]], "__fold": False}


def test_the_call_goes_to_formatted_read_group_with_aggregates():
    m = manager([ROW])
    m.read_group("project.task", [["active", "=", True]], ["__count"], ["stage_id"], limit=5, lazy=False)
    ((model, method, args, kwargs),) = m._odoo.calls
    assert (model, method) == ("project.task", "formatted_read_group")
    assert args == [[["active", "=", True]], ["stage_id"], ["__count"]]
    assert kwargs["limit"] == 5
    assert kwargs["order"] is None
    assert kwargs["context"]["lang"] == "en_US"


def test_rows_come_back_in_the_old_shape():
    m = manager([{**ROW, "effective_hours:sum": 12.5}])
    (row,) = m.read_group(
        "project.task", [["active", "=", True]], ["effective_hours:sum"], ["stage_id"], lazy=False,
    )
    assert row == {
        "stage_id": [3, "Done"],
        "__count": 4,
        "effective_hours": 12.5,
        "__domain": [["stage_id", "=", 3], ["active", "=", True]],
    }


def test_a_bare_field_takes_its_own_aggregator():
    m = manager([{**ROW, "effective_hours:sum": 12.5}], {"effective_hours": "sum"})
    (row,) = m.read_group("project.task", [], ["effective_hours"], ["stage_id"], lazy=False)
    assert row["effective_hours"] == 12.5
    fields_get, group = m._odoo.calls
    assert fields_get[1] == "fields_get"
    assert group[2][2] == ["effective_hours:sum", "__count"]


def test_a_bare_field_without_an_aggregator_is_refused_by_name():
    m = manager([ROW], {"name": None})
    with pytest.raises(ValueError, match="'name' has no aggregate"):
        m.read_group("project.task", [], ["name"], ["stage_id"], lazy=False)


def test_the_old_alias_syntax_is_refused():
    with pytest.raises(ValueError, match="field:function"):
        manager([ROW]).read_group("project.task", [], ["total:sum(amount)"], ["stage_id"])


def test_a_grouped_field_is_not_aggregated():
    m = manager([ROW])
    m.read_group("project.task", [], ["stage_id"], ["stage_id"], lazy=False)
    assert m._odoo.calls[-1][2][2] == ["__count"]


def test_two_aggregates_of_one_field_keep_their_specs():
    m = manager([{**ROW, "hours:sum": 10, "hours:max": 4}])
    (row,) = m.read_group("project.task", [], ["hours:sum", "hours:max"], ["stage_id"], lazy=False)
    assert (row["hours:sum"], row["hours:max"]) == (10, 4)


def test_lazy_groups_by_the_first_field_and_counts_under_its_name():
    m = manager([ROW])
    (row,) = m.read_group("project.task", [], ["__count"], ["stage_id", "user_ids"], lazy=True)
    assert m._odoo.calls[-1][2][1] == ["stage_id"]
    assert row["stage_id_count"] == 4


def test_odoo_18_keeps_read_group():
    class Old(_Odoo):
        version = "18.0"

    m = OdooConnectionManager()
    calls = []

    class Model:
        def read_group(self, *args, **kwargs):
            calls.append((args, kwargs))
            return []

    m._odoo = Old([])
    m._odoo.env = type("Env", (), {"__getitem__": lambda self, k: Model()})()
    m._connected = True
    m.read_group("project.task", [], ["__count"], ["stage_id"], orderby="stage_id", lazy=False)
    assert calls == [(([], ["__count"], ["stage_id"]),
                      {"offset": 0, "limit": None, "orderby": "stage_id", "lazy": False})]
