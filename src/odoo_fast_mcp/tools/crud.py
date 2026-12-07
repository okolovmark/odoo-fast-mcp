"""CRUD tools: search, read, search_read, search_count, name_search, read_group,
create, write, unlink, and message_post for chatter notes."""

import json
from typing import Annotated, Any, Literal

from anyio import to_thread
from pydantic import Field

from odoo_fast_mcp.connection import odoo_manager
from odoo_fast_mcp.server import mcp

# =============================================================================
# Record links
# =============================================================================


def _record_url(base: str, model: str, record_id: int) -> str:
    """Form view of one record in the Odoo web client.

    The hash-router form Odoo 16 uses; 17+ redirects it to ``/odoo/<model>/<id>``.
    """
    return f"{base}/web#id={record_id}&model={model}&view_type=form"


def _with_urls(records: list[dict[str, Any]], model: str) -> list[dict[str, Any]]:
    """Attach ``_url`` to every record.

    The agent reads the fields; the person who asked opens the link. A record
    they can look at in Odoo beats a paraphrase they have to trust, and it costs
    one short string per row. ``_url`` sits outside the field namespace: no
    Odoo model declares a field with a leading underscore (that prefix is the
    ORM's own, cf. ``__last_update``), and custom fields must start with ``x_``.
    """
    base = odoo_manager.web_url  # one identity lookup, not one per record
    for record in records:
        record["_url"] = _record_url(base, model, record["id"])
    return records


# Context keys a read may carry. `active_test: false` takes archived records in
# without rewriting the domain; `allowed_company_ids` reads in those of the
# user's companies (the first is the active one, which company-dependent fields
# such as standard_price are read for). Odoo refuses a company the user is not
# in. Writes keep refusing both: a write in another company goes through
# `execute`, which is confirmed every time.
READ_CONTEXT_KEYS = frozenset({"active_test", "allowed_company_ids"})

READ_CONTEXT_DESCRIPTION = (
    "JSON object, e.g. '{\"active_test\": false}' to include archived records, or "
    "'{\"allowed_company_ids\": [3, 1]}' to read in those of your companies, the first "
    "being the active one. Accepted keys: active_test, allowed_company_ids."
)


def _read_context(context: str | None) -> dict[str, Any] | None:
    """Parse a read tool's ``context`` argument, refusing every key but the two."""
    if not context:
        return None
    parsed = json.loads(context)
    if not isinstance(parsed, dict):
        msg = "context must be a JSON object"
        raise TypeError(msg)
    if not parsed:
        return None
    refused = sorted(set(parsed) - READ_CONTEXT_KEYS)
    if refused:
        msg = (
            f"Context key(s) {', '.join(refused)} are not accepted on reads. "
            f"Accepted: {', '.join(sorted(READ_CONTEXT_KEYS))}."
        )
        raise ValueError(msg)
    if "active_test" in parsed and not isinstance(parsed["active_test"], bool):
        msg = "active_test must be true or false"
        raise ValueError(msg)
    if "allowed_company_ids" in parsed:
        companies = parsed["allowed_company_ids"]
        if not (
            isinstance(companies, list)
            and companies
            and all(isinstance(c, int) and not isinstance(c, bool) for c in companies)
        ):
            msg = "allowed_company_ids must be a non-empty list of company ids"
            raise ValueError(msg)
    return parsed


WITH_URL_DESCRIPTION = (
    "Attach `_url` — the record's form view in the Odoo web client — to each "
    "record. Turn off for bulk pulls nobody will click."
)


# =============================================================================
# Read Tools
# =============================================================================


@mcp.tool(
    annotations={
        "title": "Search Records",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
async def search(
    model: Annotated[str, Field(description="Model name (e.g., 'res.partner', 'sale.order')")],
    domain: Annotated[
        str,
        Field(
            description="Search domain as JSON string, e.g., '[[\"active\", \"=\", true]]'. "
            "Use empty list '[]' for no filter.",
        ),
    ] = "[]",
    offset: Annotated[int, Field(description="Number of records to skip", ge=0)] = 0,
    limit: Annotated[
        int | None, Field(description="Maximum number of records to return (None for all)"),
    ] = 100,
    order: Annotated[
        str | None, Field(description="Sort order, e.g., 'name asc, id desc'"),
    ] = None,
    context: Annotated[str | None, Field(description=READ_CONTEXT_DESCRIPTION)] = None,
) -> list[int]:
    """Search for record IDs matching a domain filter.

    Returns a list of record IDs that can be used with the 'read' tool.
    Use search_read for better performance when you need both IDs and data.
    """
    parsed_domain = json.loads(domain)
    return await to_thread.run_sync(
        lambda: odoo_manager.search(
            model=model,
            domain=parsed_domain,
            offset=offset,
            limit=limit,
            order=order,
            context=_read_context(context),
        ),
    )


@mcp.tool(
    annotations={
        "title": "Read Records",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
async def read(
    model: Annotated[str, Field(description="Model name (e.g., 'res.partner')")],
    ids: Annotated[str, Field(description="JSON array of record IDs to read, e.g., '[1, 2, 3]'")],
    fields: Annotated[
        str | None,
        Field(
            description="JSON array of field names to read, e.g., '[\"name\", \"email\"]'. "
            "None returns all fields, each binary as its size: name a binary "
            "field to get its content, or use read_attachment for a file.",
        ),
    ] = None,
    with_url: Annotated[bool, Field(description=WITH_URL_DESCRIPTION)] = True,
    context: Annotated[str | None, Field(description=READ_CONTEXT_DESCRIPTION)] = None,
) -> list[dict[str, Any]]:
    """Read specific records by their IDs.

    Returns full record data for the specified IDs. Each record carries `_url`,
    its form view in the Odoo web client — quote it so the person can open the
    record and check for themselves.
    """
    parsed_ids = json.loads(ids)
    parsed_fields = json.loads(fields) if fields else None
    parsed_context = _read_context(context)
    records = await to_thread.run_sync(
        lambda: odoo_manager.read(
            model=model, ids=parsed_ids, fields=parsed_fields, context=parsed_context,
        ),
    )
    return _with_urls(records, model) if with_url else records


@mcp.tool(
    annotations={
        "title": "Search and Read Records",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
async def search_read(
    model: Annotated[str, Field(description="Model name (e.g., 'res.partner', 'sale.order')")],
    domain: Annotated[
        str,
        Field(
            description="Search domain as JSON string. Examples:\n"
            "- '[]' for all records\n"
            "- '[[\"active\", \"=\", true]]'\n"
            "- '[[\"name\", \"ilike\", \"john\"], [\"country_id\", \"=\", 1]]'",
        ),
    ] = "[]",
    fields: Annotated[
        str | None,
        Field(
            description="JSON array of field names, e.g., '[\"name\", \"email\", \"phone\"]'. "
            "None returns all fields, each binary as its size: name a binary "
            "field to get its content, or use read_attachment for a file.",
        ),
    ] = None,
    offset: Annotated[int, Field(description="Number of records to skip", ge=0)] = 0,
    limit: Annotated[
        int | None, Field(description="Maximum number of records (None for all, use carefully)"),
    ] = 100,
    order: Annotated[
        str | None, Field(description="Sort order, e.g., 'create_date desc'"),
    ] = None,
    with_url: Annotated[bool, Field(description=WITH_URL_DESCRIPTION)] = True,
    context: Annotated[str | None, Field(description=READ_CONTEXT_DESCRIPTION)] = None,
) -> list[dict[str, Any]]:
    """Search for records and return their data in a single operation.

    This is the most efficient way to query Odoo data. Combines search and read
    into one RPC call. Each record carries `_url`, its form view in the Odoo web
    client — quote it so the person can open the record and check for themselves.

    ## Domain Examples:
    - All active partners: [["active", "=", true]]
    - Partners in specific country: [["country_id", "=", 1]]
    - Orders this month: [["date_order", ">=", "2024-01-01"]]
    - Combine conditions: [["active", "=", true], ["customer_rank", ">", 0]]
    """
    parsed_domain = json.loads(domain)
    parsed_fields = json.loads(fields) if fields else None
    parsed_context = _read_context(context)
    records = await to_thread.run_sync(
        lambda: odoo_manager.search_read(
            model=model,
            domain=parsed_domain,
            fields=parsed_fields,
            offset=offset,
            limit=limit,
            order=order,
            context=parsed_context,
        ),
    )
    return _with_urls(records, model) if with_url else records


@mcp.tool(
    annotations={
        "title": "Count Records",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
async def search_count(
    model: Annotated[str, Field(description="Model name (e.g., 'res.partner')")],
    domain: Annotated[
        str,
        Field(description="Search domain as JSON string, e.g., '[[\"active\", \"=\", true]]'"),
    ] = "[]",
    context: Annotated[str | None, Field(description=READ_CONTEXT_DESCRIPTION)] = None,
) -> int:
    """Count the number of records matching a domain.

    Useful for pagination or checking if records exist without fetching data.
    """
    parsed_domain = json.loads(domain)
    parsed_context = _read_context(context)
    return await to_thread.run_sync(
        lambda: odoo_manager.search_count(
            model=model, domain=parsed_domain, context=parsed_context,
        ),
    )


@mcp.tool(
    annotations={
        "title": "Search by Name",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
async def name_search(
    model: Annotated[str, Field(description="Model name (e.g., 'res.partner')")],
    name: Annotated[str, Field(description="Name to search for")] = "",
    domain: Annotated[
        str,
        Field(description="Additional domain filter as JSON string"),
    ] = "[]",
    operator: Annotated[
        Literal["ilike", "like", "=", "!=", "=like", "=ilike"],
        Field(description="Comparison operator for name matching"),
    ] = "ilike",
    limit: Annotated[int, Field(description="Maximum results to return", ge=1)] = 100,
    context: Annotated[str | None, Field(description=READ_CONTEXT_DESCRIPTION)] = None,
) -> list[dict[str, Any]]:
    """Search for records by name with fuzzy matching.

    Returns a list of {id, name} pairs for records matching the search term.
    Useful for autocomplete and quick lookups.
    """
    parsed_domain = json.loads(domain)
    results = await to_thread.run_sync(
        lambda: odoo_manager.name_search(
            model=model,
            name=name,
            args=parsed_domain,
            operator=operator,
            limit=limit,
            context=_read_context(context),
        ),
    )
    return [{"id": r[0], "name": r[1]} for r in results]


@mcp.tool(
    annotations={
        "title": "Group and Aggregate Records",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
async def read_group(
    model: Annotated[str, Field(description="Model name (e.g., 'sale.order')")],
    groupby: Annotated[
        str,
        Field(
            description="JSON array of fields to group by, e.g. '[\"department_id\"]' or "
            "'[\"date_order:month\", \"user_id\"]'. Date fields take :day, :week, :month, "
            ":quarter or :year.",
        ),
    ],
    fields: Annotated[
        str,
        Field(
            description="JSON array of aggregates per group, e.g. "
            "'[\"amount_total:sum\", \"product_uom_qty:avg\"]'. Each is 'field' (its "
            "default aggregate), 'field:agg', or 'name:agg(field)'; agg is a PostgreSQL "
            "aggregate or count_distinct. The default '[\"__count\"]' counts records only; "
            "'[]' makes Odoo aggregate every numeric field, ids and sequences included.",
        ),
    ] = '["__count"]',
    domain: Annotated[
        str,
        Field(description="Search domain as JSON string, e.g. '[[\"active\", \"=\", true]]'"),
    ] = "[]",
    lazy: Annotated[
        bool,
        Field(
            description="False groups by every field in `groupby` at once and counts each "
            "group in `__count`. True groups by the first field only, as the list view "
            "does, and names the count `<field>_count`.",
        ),
    ] = False,
    orderby: Annotated[
        str | None, Field(description="Sort order of the groups, e.g. 'amount_total desc'"),
    ] = None,
    offset: Annotated[int, Field(description="Number of groups to skip", ge=0)] = 0,
    limit: Annotated[
        int | None, Field(description="Maximum number of groups to return (None for all)"),
    ] = None,
    context: Annotated[str | None, Field(description=READ_CONTEXT_DESCRIPTION)] = None,
) -> list[dict[str, Any]]:
    """Count and total records per group in one query, without fetching the records.

    Use it for "how many per department", "revenue per month", "stock per
    location": the database does the grouping, so the answer does not depend on
    how many records fit through `search_read`. Each group carries the values
    it was grouped by, the requested aggregates, its count and `__domain`, the
    domain to pass to `search_read` to list the records behind it.
    """
    parsed_domain = json.loads(domain)
    parsed_fields = json.loads(fields)
    parsed_groupby = json.loads(groupby)
    parsed_context = _read_context(context)
    return await to_thread.run_sync(
        lambda: odoo_manager.read_group(
            model=model,
            domain=parsed_domain,
            fields=parsed_fields,
            groupby=parsed_groupby,
            offset=offset,
            limit=limit,
            orderby=orderby,
            lazy=lazy,
            context=parsed_context,
        ),
    )


# =============================================================================
# Write Tools
# =============================================================================

# Context keys a write may carry without going through `execute`. Each one only
# quiets the chatter around the write (the "created" log line, the follower it
# adds, the mail to a new assignee, the tracking values) or names the language
# and timezone the values are taken in. None changes which records are written
# or what goes into them, so they can ride on tools a client lets run without
# asking every time. Keys that do change behaviour — `default_*` leaking into
# the records a create makes along the way, `active_test`, company switches, a
# module's own flags — stay with `execute`, which is flagged and confirmed.
QUIET_CONTEXT_KEYS = frozenset({
    "mail_create_nolog",
    "mail_create_nosubscribe",
    "mail_auto_subscribe_no_notify",
    "mail_notrack",
    "tracking_disable",
    "lang",
    "tz",
})

CONTEXT_DESCRIPTION = (
    "JSON object of context keys that keep the write out of the chatter, e.g. "
    "'{\"mail_create_nolog\": true, \"mail_auto_subscribe_no_notify\": true}'. "
    f"Accepted keys: {', '.join(sorted(QUIET_CONTEXT_KEYS))}. "
    "Any other key is refused: call the method through `execute` instead."
)


def _quiet_context(context: str | None) -> dict[str, Any] | None:
    """Parse a tool's ``context`` argument, refusing keys outside the quiet set.

    Refused before anything reaches Odoo, and loudly: dropping an unknown key
    and writing anyway would carry out a different call from the one asked for.
    """
    if not context:
        return None
    parsed = json.loads(context)
    if not isinstance(parsed, dict):
        msg = "context must be a JSON object, e.g. '{\"mail_notrack\": true}'."
        raise TypeError(msg)
    refused = sorted(set(parsed) - QUIET_CONTEXT_KEYS)
    if refused:
        msg = (
            f"context key(s) {', '.join(refused)} not accepted here. This tool takes "
            f"only {', '.join(sorted(QUIET_CONTEXT_KEYS))}; call the method through "
            "`execute` to pass anything else."
        )
        raise ValueError(msg)
    return parsed or None


@mcp.tool(
    annotations={
        "title": "Create Record",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
async def create(
    model: Annotated[str, Field(description="Model name (e.g., 'res.partner')")],
    values: Annotated[
        str,
        Field(
            description="JSON object of field values, e.g., "
            "'{\"name\": \"John Doe\", \"email\": \"john@example.com\"}'",
        ),
    ],
    context: Annotated[str | None, Field(description=CONTEXT_DESCRIPTION)] = None,
) -> dict[str, Any]:
    """Create a new record in the specified model.

    Returns the new record's `id` and `_url` (its form view in the Odoo web
    client) — show the link so the person can see what was created.

    ## Value Examples:
    - Partner: {"name": "John", "email": "john@example.com", "is_company": false}
    - Product: {"name": "Widget", "list_price": 99.99, "type": "product"}
    """
    parsed_values = json.loads(values)
    parsed_context = _quiet_context(context)
    record_id = await to_thread.run_sync(
        lambda: odoo_manager.create(model=model, values=parsed_values, context=parsed_context),
    )
    return {"id": record_id, "_url": _record_url(odoo_manager.web_url, model, record_id)}


@mcp.tool(
    annotations={
        "title": "Update Records",
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
async def write(
    model: Annotated[str, Field(description="Model name (e.g., 'res.partner')")],
    ids: Annotated[
        str | None,
        Field(description="JSON array of record IDs to update, e.g., '[1, 2, 3]'"),
    ] = None,
    values: Annotated[
        str | None,
        Field(
            description="JSON object of field values to set on every record in `ids`, e.g., "
            "'{\"name\": \"Updated Name\"}'",
        ),
    ] = None,
    context: Annotated[str | None, Field(description=CONTEXT_DESCRIPTION)] = None,
    updates: Annotated[
        str | None,
        Field(
            description="Instead of `ids` and `values`: different values per record, as a "
            "JSON array of {\"id\": <record id>, \"values\": {...}}, e.g. "
            "'[{\"id\": 42, \"values\": {\"phone\": \"+1 555 0100\"}}, "
            "{\"id\": 43, \"values\": {\"phone\": \"+1 555 0101\"}}]'. One transaction: "
            "every record is written or none. Odoo 19 and later.",
        ),
    ] = None,
) -> bool:
    """Update existing records with new values.

    Either the same `values` on every record in `ids`, or `updates` with
    different values per record (Odoo 19 and later). Returns True on success.

    The old value is gone — no undo — so confirm before overwriting a field
    the person did not ask you to change, and read the record first if you
    need to know what you are replacing.

    Not safe to retry blindly: x2many values are command lists, and
    `{"order_line": [[0, 0, {...}]]}` appends another line on every call.
    """
    parsed_context = _quiet_context(context)
    if updates is not None:
        if ids is not None or values is not None:
            msg = "Pass either `updates`, or `ids` with `values`, not both."
            raise ValueError(msg)
        parsed_updates = _updates(updates)
        await to_thread.run_sync(
            lambda: odoo_manager.write_each(
                model=model, updates=parsed_updates, context=parsed_context,
            ),
        )
        return True
    if ids is None or values is None:
        msg = "Pass `ids` and `values`, or `updates` for different values per record."
        raise ValueError(msg)
    parsed_ids = json.loads(ids)
    parsed_values = json.loads(values)
    return await to_thread.run_sync(
        lambda: odoo_manager.write(
            model=model, ids=parsed_ids, values=parsed_values, context=parsed_context,
        ),
    )


def _updates(updates: str) -> list[tuple[int, dict[str, Any]]]:
    """Parse `updates` into (id, values) pairs: each id once, each values an object."""
    parsed = json.loads(updates)
    if not isinstance(parsed, list):
        msg = "updates must be a JSON array of {\"id\": ..., \"values\": {...}}"
        raise TypeError(msg)
    if not parsed:
        msg = "updates is empty: nothing to write"
        raise ValueError(msg)
    pairs: list[tuple[int, dict[str, Any]]] = []
    for item in parsed:
        record_id = item.get("id") if isinstance(item, dict) else None
        record_values = item.get("values") if isinstance(item, dict) else None
        if not isinstance(record_id, int) or isinstance(record_id, bool) or not isinstance(
            record_values, dict,
        ):
            msg = f"Each update needs an integer id and a values object, got {item!r}"
            raise TypeError(msg)
        pairs.append((record_id, record_values))
    seen = [record_id for record_id, _ in pairs]
    repeated = sorted({record_id for record_id in seen if seen.count(record_id) > 1})
    if repeated:
        msg = f"Record id(s) {repeated} appear more than once in updates"
        raise ValueError(msg)
    return pairs


@mcp.tool(
    annotations={
        "title": "Delete Records",
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
async def unlink(
    model: Annotated[str, Field(description="Model name (e.g., 'res.partner')")],
    ids: Annotated[
        str, Field(description="JSON array of record IDs to delete, e.g., '[1, 2, 3]'"),
    ],
) -> bool:
    """Delete records from the database.

    WARNING: This permanently removes records. Some models may prevent deletion
    if records are referenced elsewhere.

    Note: Some models (like res.partner) may have many triggers and hooks
    that can cause slow deletion times. If timeouts occur, consider increasing
    the connection timeout or checking for server-side issues.
    """
    parsed_ids = json.loads(ids)
    return await to_thread.run_sync(
        lambda: odoo_manager.unlink(model=model, ids=parsed_ids),
    )


# =============================================================================
# Chatter
# =============================================================================


@mcp.tool(
    annotations={
        "title": "Log Note",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
async def message_post(
    model: Annotated[str, Field(description="Model of the record, e.g. 'project.task'")],
    res_id: Annotated[int, Field(description="ID of the record the note goes on", ge=1)],
    body: Annotated[
        str,
        Field(
            description="The note as HTML, e.g. '<p><b>Progress</b> — tests pass</p>'",
            min_length=1,
        ),
    ],
    attachment_ids: Annotated[
        str | None,
        Field(
            description="JSON array of ir.attachment IDs to show in the note, e.g. '[12, 13]' "
            "— typically files stored on the record with `begin_upload`",
        ),
    ] = None,
    context: Annotated[str | None, Field(description=CONTEXT_DESCRIPTION)] = None,
) -> dict[str, Any]:
    """Log an internal note in a record's chatter, as the signed-in user.

    Posts what the chatter's *Log note* button posts: a note internal users
    see on the record, which mails nobody unless they chose to follow notes.
    It mentions no one and its author is always whoever is connected. A message
    to followers, a mention, or anything else `message_post` takes goes through
    `execute`.

    Pass `{"mail_create_nosubscribe": true}` as `context` to post without
    becoming a follower of the record.

    Returns the new message's `id` and `_url`, the record the note is on.
    """
    parsed_attachments = json.loads(attachment_ids) if attachment_ids else None
    parsed_context = _quiet_context(context)
    message_id = await to_thread.run_sync(
        lambda: odoo_manager.message_post(
            model=model,
            res_id=res_id,
            body=body,
            attachment_ids=parsed_attachments,
            context=parsed_context,
        ),
    )
    return {"id": message_id, "_url": _record_url(odoo_manager.web_url, model, res_id)}
