"""Odoo connection manager with thread-safe operations."""

import base64
import logging
import re
import threading
import time
from collections.abc import Callable
from typing import Any, cast

import odoorpc

from odoo_fast_mcp.config import web_base_url
from odoo_fast_mcp.json2 import Json2Client, Json2Unavailable, named_arguments

logger = logging.getLogger(__name__)

# What get_model_fields returns per field unless asked for more. No `help`.
DEFAULT_FIELD_ATTRIBUTES = ("string", "type", "required", "readonly", "relation")

# What ir.attachment says about a file, short of its content.
ATTACHMENT_FIELDS = ["name", "mimetype", "file_size", "type", "url", "res_model", "res_id"]


def _is_binary_payload(value: Any) -> bool:
    """A populated binary as Odoo 20 reads it: ``{content, size[, filename]}``."""
    return (
        isinstance(value, dict)
        and isinstance(value.get("content"), str)
        and isinstance(value.get("size"), int)
        and value.keys() <= {"content", "size", "filename"}
    )


def _without_binary_payloads(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Each binary as its size and name, its base64 content left out.

    Up to Odoo 19 the ``bin_size`` context does this on the server, as a size
    such as ``"2.43 Kb"``. Odoo 20 ignores ``bin_size`` and sends every
    populated binary in full, so it is dropped here instead.
    """
    for record in records:
        for name, value in record.items():
            if _is_binary_payload(value):
                record[name] = {key: item for key, item in value.items() if key != "content"}
    return records


class OdooConnectionManager:
    """Manages OdooRPC connection with thread-safe operations.

    All state mutations and reads are guarded by a reentrant lock
    to prevent races when tool handlers run in concurrent worker threads.
    """

    def __init__(self):
        self._lock = threading.RLock()
        self._odoo: odoorpc.ODOO | None = None
        self._connected: bool = False
        self._web_url: str | None = None
        # Set when the session runs over JSON-2 (Odoo 19+ with an API key). The
        # odoorpc object then only knows the server version: it never logged in.
        self._json2: Json2Client | None = None
        self._json2_uid: int | None = None
        self._json2_context: dict[str, Any] = {}

    @property
    def transport(self) -> str:
        """``json2`` or ``jsonrpc``: how this session reaches Odoo."""
        return "json2" if self._json2 is not None else "jsonrpc"

    @property
    def uid(self) -> int:
        """The Odoo user this session acts as."""
        if self._json2 is not None:
            return cast("int", self._json2_uid)
        return self.odoo.env.uid

    @property
    def database(self) -> str:
        """The database this session is on."""
        if self._json2 is not None:
            return self._json2.database
        return self.odoo.env.db

    @property
    def user_context(self) -> dict[str, Any]:
        """The user's lang and tz, as Odoo's ``context_get`` gives them."""
        if self._json2 is not None:
            return dict(self._json2_context)
        return {key: self.odoo.env.context.get(key) for key in ("lang", "tz")}

    def _j2(
        self,
        model: str,
        method: str,
        ids: list[int] | None = None,
        context: dict[str, Any] | None = None,
        **named: Any,
    ) -> Any:
        """A call over JSON-2, in the user's lang and tz unless ``context`` says otherwise.

        JSON-2 replaces the context with the one sent, where ``/jsonrpc`` through
        an odoorpc model adds the user's: without it labels come back in English.
        """
        assert self._json2 is not None
        return self._json2.call(
            model, method, ids, context={**self._json2_context, **(context or {})}, **named,
        )

    def _j2_execute_kw(
        self, model: str, method: str, args: list[Any], kwargs: dict[str, Any],
    ) -> Any:
        """``execute_kw`` semantics over JSON-2: named where possible, else ``/jsonrpc``.

        JSON-2 gives a created or posted record as a list of ids where
        ``/jsonrpc`` gives its id; those two are brought back to an id.
        """
        assert self._json2 is not None
        mapped = named_arguments(method, args, kwargs)
        if mapped is None:
            return self._json2.execute_kw(cast("int", self._json2_uid), model, method, args, kwargs)
        ids, named = mapped
        context = named.pop("context", None)
        result = self._j2(model, method, ids, context=context, **named)
        single = (method == "create" and isinstance(named.get("vals_list"), dict)) or (
            method == "message_post"
        )
        if single and isinstance(result, list) and len(result) == 1:
            return result[0]
        return result

    @property
    def odoo(self) -> odoorpc.ODOO:
        """Get the current Odoo connection."""
        with self._lock:
            if not self._odoo or not self._connected:
                msg = "Not connected to Odoo. Use 'connect' tool first."
                raise ConnectionError(msg)
            return self._odoo

    @property
    def is_connected(self) -> bool:
        """Check if connected to Odoo."""
        with self._lock:
            return self._connected and self._odoo is not None

    @property
    def web_url(self) -> str:
        """Origin of the connected Odoo's web client — the base for links people open.

        Derived from the RPC connection, so it follows ``connect(env_profile=...)``
        between databases without any extra configuration.
        """
        with self._lock:
            if not self._connected or self._web_url is None:
                msg = "Not connected to Odoo. Use 'connect' tool first."
                raise ConnectionError(msg)
            return self._web_url

    @property
    def target(self) -> str:
        """The database this session is on, as ``<database>@<web_url>``.

        Changes when ``connect`` moves the session to another server or
        database, which is how work begun on one can refuse to finish on another.
        """
        with self._lock:
            return f"{self.database}@{self.web_url}"

    def connect(
        self,
        host: str,
        port: int = 8069,
        protocol: str = "jsonrpc",
        database: str | None = None,
        username: str | None = None,
        password: str | None = None,
        timeout: int = 30,
    ) -> dict[str, Any]:
        """Establish connection to Odoo server.

        The current session (if any) is swapped out only after the new login
        succeeds — a failed attempt must not clobber a working connection.

        On Odoo 19 and later the password is first tried as an API key over
        JSON-2, which Odoo 20 does not log a deprecation warning for on every
        call. A real password is refused there, and the session logs in over
        ``/jsonrpc`` as before.
        """
        with self._lock:
            try:
                new_odoo = odoorpc.ODOO(host, protocol, port)
                new_odoo.config["timeout"] = timeout

                if database and username and password:
                    web_url = web_base_url(host, port, protocol)
                    json2 = _open_json2(new_odoo.version, web_url, database, password, timeout)
                    if json2 is None:
                        new_odoo.login(database, username, password)
                    self._odoo = new_odoo
                    self._json2, self._json2_uid, self._json2_context = json2 or (None, None, {})
                    self._connected = True
                    self._web_url = web_url
                    return {
                        "status": "connected",
                        "host": host,
                        "port": port,
                        "web_url": self._web_url,
                        "database": database,
                        "user": self.get_user_info()["name"],
                        "uid": self.uid,
                        "version": self._odoo.version,
                        "transport": self.transport,
                    }

                # Reachability probe only — keep whatever session is active.
                return {
                    "status": "connected_no_auth",
                    "host": host,
                    "port": port,
                    "message": (
                        "Server reachable but not authenticated; any previous "
                        "session is kept. Re-run 'connect' with database, "
                        "username, and password to authenticate."
                    ),
                }

            except Exception as e:
                msg = f"Connection failed: {e}"
                raise ConnectionError(msg) from e

    def get_user_info(self) -> dict[str, Any]:
        """Read the authenticated user's name with an explicit field list.

        A bare ``env.user.name`` makes odoorpc read the whole res.users record,
        which fires every computed field on the model — restricted service
        accounts then hit AccessError on models they cannot read (e.g. a custom
        compute touching account.move.line without compute_sudo).
        """
        rec = self.read("res.users", [self.uid], ["name"])[0]
        return {"name": rec["name"]}

    def get_user_context(self) -> dict[str, Any]:
        """Who the session acts as, where, and in which timezone.

        What a model needs before it shows a person a datetime (Odoo's are UTC)
        or a figure that depends on the company. Read with explicit field lists
        for the reason :meth:`get_user_info` gives.
        """
        rec = self.read(
            "res.users", [self.uid], ["name", "login", "tz", "lang", "company_id", "company_ids"],
        )[0]
        companies = self.read("res.company", rec["company_ids"], ["name"])
        return {
            "user_id": rec["id"],
            "user_name": rec["name"],
            "login": rec["login"],
            "tz": rec["tz"] or None,
            "lang": rec["lang"] or None,
            "company": rec["company_id"][1] if rec["company_id"] else None,
            "companies": [company["name"] for company in companies],
        }

    @property
    def major_version(self) -> int | None:
        """Odoo's major version: 16 for ``16.0``, 19 for ``saas~19.2``, 20 for ``20.0``."""
        match = re.search(r"\d+", self.odoo.version or "")
        return int(match.group()) if match else None

    @property
    def attachment_content_field(self) -> str:
        """The ir.attachment field that takes and gives a file as base64 over RPC.

        ``datas`` up to Odoo 19. Odoo 20 dropped it: ``raw`` takes a base64
        string and reads back as ``{content, size, filename}``.
        """
        major = self.major_version
        return "raw" if major is not None and major >= 20 else "datas"

    def disconnect(self) -> dict[str, str]:
        """Disconnect from Odoo server."""
        with self._lock:
            if self._odoo:
                self._odoo = None
            self._json2, self._json2_uid, self._json2_context = None, None, {}
            self._connected = False
            self._web_url = None
            return {"status": "disconnected"}

    def list_databases(self, host: str, port: int = 8069, protocol: str = "jsonrpc") -> list[str]:
        """List available databases on the Odoo server."""
        temp_odoo = odoorpc.ODOO(host, protocol, port)
        return temp_odoo.db.list()

    def get_server_version(self) -> str:
        """Get Odoo server version."""
        return self.odoo.version

    def search(
        self,
        model: str,
        domain: list | None = None,
        offset: int = 0,
        limit: int | None = None,
        order: str | None = None,
        context: dict[str, Any] | None = None,
    ) -> list[int]:
        """Search for record IDs matching the domain."""
        domain = domain or []
        if self._json2 is not None:
            return self._j2(
                model, "search", domain=domain, offset=offset, limit=limit, order=order,
                context=context,
            )
        target = self.odoo.env[model]
        if context:
            target = target.with_context(**context)
        return target.search(domain, offset=offset, limit=limit, order=order)

    def read(
        self,
        model: str,
        ids: list[int],
        fields: list[str] | None = None,
        context: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Read records by IDs.

        Without a field list every field is read, and a binary would come back
        as its base64 content: twenty partners measured 273 KB, 154 KB of it
        avatars and images. Then each binary comes back as its size instead. A
        binary named in ``fields`` still comes back whole.
        """
        if self._json2 is not None:
            if fields:
                return self._j2(model, "read", ids, fields=fields, context=context)
            sized = {"bin_size": True, **(context or {})}
            return _without_binary_payloads(self._j2(model, "read", ids, context=sized))
        if fields:
            if context:
                return self.odoo.execute_kw(model, "read", [ids, fields], {"context": context})
            return self.odoo.execute(model, "read", ids, fields)
        records = self.odoo.execute_kw(
            model, "read", [ids, []], {"context": {"bin_size": True, **(context or {})}},
        )
        return _without_binary_payloads(records)

    def search_read(
        self,
        model: str,
        domain: list | None = None,
        fields: list[str] | None = None,
        offset: int = 0,
        limit: int | None = None,
        order: str | None = None,
        context: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Search and read records in a single call.

        Without a field list each binary comes back as its size, as in :meth:`read`.
        """
        domain = domain or []
        if self._json2 is not None:
            records = self._j2(
                model, "search_read", domain=domain, fields=fields or None,
                offset=offset, limit=limit, order=order,
                context=context if fields else {"bin_size": True, **(context or {})},
            )
            return records if fields else _without_binary_payloads(records)
        target = self.odoo.env[model]
        if context:
            target = target.with_context(**context)
        if fields:
            return target.search_read(
                domain, fields=fields, offset=offset, limit=limit, order=order,
            )
        records = target.with_context(bin_size=True).search_read(
            domain, fields=None, offset=offset, limit=limit, order=order,
        )
        return _without_binary_payloads(records)

    def read_attachment(self, attachment_id: int, with_index: bool = False) -> dict[str, Any]:
        """What ir.attachment says about a file, without its content.

        ``index_content`` is the text Odoo extracted from the file. It is read
        only when asked for: on a long PDF it is the whole document.
        """
        fields = [*ATTACHMENT_FIELDS, "index_content"] if with_index else ATTACHMENT_FIELDS
        return self.execute_kw("ir.attachment", "read", [[attachment_id], fields], {})[0]

    def attachment_bytes(self, attachment_id: int) -> bytes:
        """A file's content, as bytes."""
        field = self.attachment_content_field
        row = self.execute_kw("ir.attachment", "read", [[attachment_id], [field]], {})[0]
        value = row[field]
        if isinstance(value, dict):  # Odoo 20
            value = value.get("content")
        return base64.b64decode(value) if value else b""

    def read_group(
        self,
        model: str,
        domain: list,
        fields: list[str],
        groupby: list[str],
        offset: int = 0,
        limit: int | None = None,
        orderby: str | None = None,
        lazy: bool = True,
        context: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Group records and aggregate each group, in one query.

        Through the model rather than bare ``execute_kw`` so the user context
        goes along, as with ``search_read``: group labels such as month names
        and selection values come back in the user's language.

        Odoo 19 replaced ``read_group(domain, fields, groupby, ..., orderby,
        lazy)`` for RPC with ``formatted_read_group(domain, groupby,
        aggregates, ..., order)``; Odoo 20's ``read_group`` has that new
        signature and returns tuples. From 19 on the call goes there, and the
        rows come back in the shape ``read_group`` gave up to 18.
        """
        if (self.major_version or 0) >= 19:
            return self._formatted_read_group(
                model, domain, fields, groupby, offset, limit, orderby, lazy, context,
            )
        target = self.odoo.env[model]
        if context:
            target = target.with_context(**context)
        return target.read_group(
            domain, fields, groupby,
            offset=offset, limit=limit, orderby=orderby or False, lazy=lazy,
        )

    def _formatted_read_group(
        self,
        model: str,
        domain: list,
        fields: list[str],
        groupby: list[str],
        offset: int,
        limit: int | None,
        orderby: str | None,
        lazy: bool,
        context: dict[str, Any] | None,
    ) -> list[dict[str, Any]]:
        """``read_group`` for Odoo 19 and later, rows in the old shape.

        Each aggregate comes back under its field's name, as ``read_group``
        named it, unless two aggregates share a field. ``__domain`` is the
        group's whole domain again, and a lazy call groups by the first field
        only and counts under ``<field>_count``.
        """
        groups = list(groupby[:1] if lazy else groupby)
        aggregates, keys = self._aggregates(model, fields, groups)
        options = {"offset": offset, "limit": limit, "order": orderby or None}
        if self._json2 is not None:
            rows = self._j2(
                model, "formatted_read_group",
                domain=domain, groupby=groups, aggregates=aggregates, context=context, **options,
            )
        else:
            rows = self.odoo.execute_kw(
                model, "formatted_read_group", [domain, groups, aggregates],
                {**options, "context": {**dict(self.odoo.env.context), **(context or {})}},
            )
        shaped = []
        for row in rows:
            out: dict[str, Any] = {}
            for key, value in row.items():
                if key == "__extra_domain":
                    out["__domain"] = [*value, *domain]
                elif key != "__fold":
                    out[keys.get(key, key)] = value
            if lazy and groups:
                out[f"{groups[0].split(':')[0]}_count"] = row.get("__count")
            shaped.append(out)
        return shaped

    def _aggregates(
        self, model: str, fields: list[str], groups: list[str],
    ) -> tuple[list[str], dict[str, str]]:
        """``read_group`` fields as ``formatted_read_group`` aggregates, and the key of each.

        ``amount:sum`` stays as it is. A bare ``amount`` takes the field's own
        aggregator, as ``read_group`` did; a field that has none is refused by
        name rather than dropped. Fields grouped by are not aggregated.
        """
        grouped = {group.split(":")[0] for group in groups}
        aggregates: list[str] = []
        keys: dict[str, str] = {}
        bare: list[str] = []
        for spec in fields or ["__count"]:
            if spec == "__count":
                continue
            if "(" in spec:
                msg = f"'{spec}': on Odoo 19 and later name an aggregate as field:function"
                raise ValueError(msg)
            if ":" in spec:
                aggregates.append(spec)
                keys[spec] = spec.split(":")[0]
            elif spec not in grouped:
                bare.append(spec)
        if bare:
            info = self.get_model_fields(model, ["aggregator"])
            for name in bare:
                function = (info.get(name) or {}).get("aggregator")
                if not function:
                    msg = (
                        f"'{name}' has no aggregate of its own on {model}: "
                        f"name one, for example '{name}:sum' or '{name}:count_distinct'"
                    )
                    raise ValueError(msg)
                spec = f"{name}:{function}"
                aggregates.append(spec)
                keys[spec] = name
        aggregates.append("__count")
        shared = {field for field in keys.values() if list(keys.values()).count(field) > 1}
        return aggregates, {spec: field for spec, field in keys.items() if field not in shared}

    def create(
        self,
        model: str,
        values: dict[str, Any],
        context: dict[str, Any] | None = None,
    ) -> int:
        """Create a new record.

        odoorpc sends the user context (lang, tz) with every model call;
        ``context`` is merged over it rather than replacing it.
        """
        if self._json2 is not None:
            return self._j2_execute_kw(model, "create", [values], {"context": context or {}})
        target = self.odoo.env[model]
        if context:
            target = target.with_context(**context)
        return target.create(values)

    def write(
        self,
        model: str,
        ids: list[int],
        values: dict[str, Any],
        context: dict[str, Any] | None = None,
    ) -> bool:
        """Update existing records."""
        if self._json2 is not None:
            return self._j2(model, "write", ids, vals=values, context=context)
        if context:
            return self.odoo.execute_kw(model, "write", [ids, values], {"context": context})
        return self.odoo.execute(model, "write", ids, values)

    def write_each(
        self,
        model: str,
        updates: list[tuple[int, dict[str, Any]]],
        context: dict[str, Any] | None = None,
    ) -> list[int]:
        """Different values on each record, all in one transaction. Odoo 19 and later.

        Through ``web_save_multi``, which the web client saves a list's edited
        rows with: one call, so either every record is written or none.
        """
        major = self.major_version
        if major is None or major < 19:
            msg = (
                f"Different values per record in one call need Odoo 19 or later; this is "
                f"{self.odoo.version}. Call write once per record instead."
            )
            raise ValueError(msg)
        ids = [record_id for record_id, _ in updates]
        vals_list = [values for _, values in updates]
        if self._json2 is not None:
            rows = self._j2(
                model, "web_save_multi", ids, vals_list=vals_list, specification={},
                context=context,
            )
        else:
            rows = self.odoo.execute_kw(
                model, "web_save_multi", [ids, vals_list],
                {"specification": {}, "context": {**dict(self.odoo.env.context), **(context or {})}},
            )
        return [row["id"] for row in rows]

    def message_post(
        self,
        model: str,
        res_id: int,
        body: str,
        attachment_ids: list[int] | None = None,
        context: dict[str, Any] | None = None,
    ) -> int:
        """Log an internal note on one record. Returns the new mail.message id.

        What the chatter's *Log note* button posts: a comment with the note
        subtype. ``message_type`` defaults to ``notification`` over RPC, which
        Odoo treats as a system message, so it is set explicitly.

        From Odoo 17 ``message_post`` escapes a body that is not ``Markup``,
        and RPC cannot send one: the note would show its tags as text and lose
        its formatting. ``body_is_html`` is Odoo's switch for that; Odoo 20
        logs a warning for it on each call. Odoo 16 takes the string as HTML
        and has no such argument.
        """
        kwargs: dict[str, Any] = {
            "body": body,
            "message_type": "comment",
            "subtype_xmlid": "mail.mt_note",
        }
        if (self.major_version or 0) >= 17:
            kwargs["body_is_html"] = True
        if attachment_ids:
            kwargs["attachment_ids"] = attachment_ids
        if context:
            kwargs["context"] = context
        if self._json2 is not None:
            return self._j2_execute_kw(model, "message_post", [[res_id]], kwargs)
        message = self.odoo.execute_kw(model, "message_post", [[res_id]], kwargs)
        # Up to Odoo 19 the RPC layer gives the posted message as its id; Odoo 20
        # gives a list of one.
        if isinstance(message, list) and len(message) == 1:
            return message[0]
        return message

    def unlink(self, model: str, ids: list[int]) -> bool:
        """Delete records."""
        if self._json2 is not None:
            return self._j2(model, "unlink", ids)
        return self.odoo.execute(model, "unlink", ids)

    def search_count(
        self, model: str, domain: list | None = None, context: dict[str, Any] | None = None,
    ) -> int:
        """Count records matching the domain."""
        domain = domain or []
        if self._json2 is not None:
            return self._j2(model, "search_count", domain=domain, context=context)
        target = self.odoo.env[model]
        if context:
            target = target.with_context(**context)
        return target.search_count(domain)

    def execute(
        self,
        model: str,
        method: str,
        *args: Any,
    ) -> Any:
        """Execute any method on a model (positional args only).

        odoorpc's ``execute`` accepts no keyword arguments — passing any
        would TypeError. Use :meth:`execute_kw` when kwargs are needed.
        """
        if self._json2 is not None:
            return self._j2_execute_kw(model, method, list(args), {})
        return self.odoo.execute(model, method, *args)

    def execute_kw(
        self,
        model: str,
        method: str,
        args: list | None = None,
        kwargs: dict | None = None,
    ) -> Any:
        """Execute method with explicit args and kwargs.

        Over JSON-2 the positional arguments get their names where the method
        is known (record ids first); a call whose arguments cannot be named
        goes over ``/jsonrpc`` with the same API key instead.
        """
        args = args or []
        kwargs = kwargs or {}
        if self._json2 is not None:
            return self._j2_execute_kw(model, method, args, kwargs)
        return self.odoo.execute_kw(model, method, args, kwargs)

    def get_model_fields(
        self,
        model: str,
        attributes: list[str] | None = None,
    ) -> dict[str, Any]:
        """Get field definitions for a model.

        ``attributes`` is a keyword of ``fields_get``; through ``execute`` it would
        travel as the second positional argument, and Odoo would iterate the dict's
        keys as attribute names and return an empty map for every field.

        ``help`` is left out by default (:data:`DEFAULT_FIELD_ATTRIBUTES`); name
        it to get it.
        """
        attributes = attributes or list(DEFAULT_FIELD_ATTRIBUTES)
        if self._json2 is not None:
            return self._j2(model, "fields_get", attributes=attributes)
        return self.odoo.execute_kw(model, "fields_get", [], {"attributes": attributes})

    def list_models(self, filter_installed: bool = True) -> list[dict[str, Any]]:
        """List available models in the system."""
        domain: list[Any] = [("transient", "=", False)]
        if filter_installed:
            # Filter to only show models from installed modules
            # by checking if the model has any records in ir.model.access
            domain.append(("access_ids", "!=", False))
        if self._json2 is not None:
            return self._j2(
                "ir.model", "search_read", domain=domain, fields=["model", "name", "info"],
                order="model",
            )
        return self.odoo.env["ir.model"].search_read(
            domain,
            fields=["model", "name", "info"],
            order="model",
        )

    def get_report(
        self,
        report_name: str,
        record_ids: list[int],
    ) -> dict[str, Any]:
        """Look up an Odoo report and return its metadata.

        Note: Due to CSRF protection in Odoo 16+, direct report downloads
        via HTTP/RPC are not supported. This method returns the report metadata
        along with guidance on how to obtain the actual PDF.
        """
        # Try to find the report by name or report_name field
        reports = self.search_read(
            "ir.actions.report",
            ["|", ("report_name", "=", report_name), ("name", "ilike", report_name)],
            fields=["report_name", "name", "model", "report_type"],
            limit=1,
        )

        if not reports:
            msg = f"Report '{report_name}' not found"
            raise ValueError(msg)

        report_info = reports[0]
        return {
            "report_name": report_info["report_name"],
            "display_name": report_info["name"],
            "model": report_info["model"],
            "report_type": report_info["report_type"],
            "record_ids": record_ids,
            "download_supported": False,
            "guidance": (
                "Report download is not supported for Odoo 16+ due to CSRF protection. "
                "Use the Odoo web interface to download reports, or consider "
                "using scheduled actions for automated report generation."
            ),
        }

    def name_search(
        self,
        model: str,
        name: str = "",
        args: list | None = None,
        operator: str = "ilike",
        limit: int = 100,
        context: dict[str, Any] | None = None,
    ) -> list[tuple[int, str]]:
        """Search for records by name."""
        args = args or []
        if self._json2 is not None:
            return self._j2(
                model, "name_search", name=name, domain=args, operator=operator, limit=limit,
                context=context,
            )
        if context:
            return self.odoo.execute_kw(
                model, "name_search", [name, args, operator, limit], {"context": context},
            )
        return self.odoo.execute(model, "name_search", name, args, operator, limit)


def _open_json2(
    version: str | None, web_url: str, database: str, secret: str, timeout: float,
) -> tuple[Json2Client, int, dict[str, Any]] | None:
    """A JSON-2 session when Odoo has JSON-2 (19 and later) and ``secret`` is an API key.

    Returns the client, the key's user and that user's lang and tz, or None:
    an older Odoo, a password, or a JSON-2 that does not answer as it should.
    None means the caller logs in over ``/jsonrpc`` as before, so a session
    that worked keeps working.
    """
    match = re.search(r"\d+", version or "")
    if not match or int(match.group()) < 19:
        return None
    client = Json2Client(web_url, secret, database, timeout)
    try:
        context = client.call("res.users", "context_get")
    except (Json2Unavailable, odoorpc.error.RPCError) as exc:
        logger.info("Not using JSON-2 on %s: %s", database, exc)
        return None
    uid = context.get("uid") if isinstance(context, dict) else None
    if not isinstance(uid, int) or isinstance(uid, bool):
        logger.warning("JSON-2 named no user for the key on %s; using /jsonrpc", database)
        return None
    logger.info("Using JSON-2 on %s as uid %s", database, uid)
    return client, uid, {key: context[key] for key in ("lang", "tz") if context.get(key)}


DEFAULT_IDENTITY = "default"

# A shared deployment accumulates one Odoo session per person who ever called it;
# drop the ones nobody is using rather than hold them until restart.
IDLE_TIMEOUT_SECONDS = 30 * 60
IDLE_SWEEP_SECONDS = 5 * 60


class ConnectionRegistry:
    """One :class:`OdooConnectionManager` per caller identity.

    Over stdio the server belongs to a single person and one connection is the
    whole story. Over HTTP the same process serves the whole organisation, and a
    single shared connection would make every record land under whichever
    account the server was started with — the Odoo audit trail would name the
    server, not the person who asked. Keying by identity keeps each caller on
    their own Odoo session.
    """

    def __init__(
        self,
        idle_timeout_seconds: float = IDLE_TIMEOUT_SECONDS,
        sweep_interval_seconds: float = IDLE_SWEEP_SECONDS,
    ) -> None:
        self._lock = threading.RLock()
        self._managers: dict[str, OdooConnectionManager] = {}
        self._logins: dict[str, threading.Lock] = {}
        self._last_used: dict[str, float] = {}
        self._credentials: Callable[[str], dict[str, Any] | None] | None = None
        self._idle_timeout = idle_timeout_seconds
        self._sweep_interval = sweep_interval_seconds
        self._last_sweep = time.monotonic()

    def set_credential_provider(
        self,
        provider: Callable[[str], dict[str, Any] | None] | None,
    ) -> None:
        """Teach the registry how to log an identity in.

        The provider is handed an identity and returns connect() arguments, or
        None if that person has not linked an Odoo account yet. Registered by
        the auth layer at startup; without it the registry hands out
        unconnected managers and the ``connect`` tool remains the way in.
        """
        with self._lock:
            self._credentials = provider

    def get(self, identity: str) -> OdooConnectionManager:
        """Return this identity's manager, connecting it if it isn't yet.

        Reconnecting here — rather than once at login — is what makes an idle
        sweep, an expired Odoo session or a server restart invisible to the
        caller: the next tool call simply logs back in.
        """
        with self._lock:
            manager = self._managers.get(identity)
            if manager is None:
                manager = OdooConnectionManager()
                self._managers[identity] = manager
                self._logins[identity] = threading.Lock()
            login_lock = self._logins[identity]
            provider = self._credentials
            self._last_used[identity] = time.monotonic()
            self._sweep_if_due()

        if provider is None:
            return manager

        # Logging in is a network round trip measured in seconds. Held under the
        # registry lock it would stall every other caller's lookup, so each
        # identity serialises on its own lock instead.
        with login_lock:
            if not manager.is_connected:
                credentials = provider(identity)
                if credentials is not None:
                    manager.connect(**credentials)
                    logger.info("Opened Odoo session for %s", identity)
        return manager

    def _sweep_if_due(self) -> None:
        """Drop idle sessions on the way past, at most once per sweep interval.

        Done here rather than from a background task on purpose: a task started
        inside the server lifespan has to be torn down through a cancel scope,
        and getting that wrong turns any startup error into an unrelated
        traceback about cancel scopes. Sweeping opportunistically needs no task
        at all, and works the same under every transport.
        """
        now = time.monotonic()
        if now - self._last_sweep < self._sweep_interval:
            return
        self._last_sweep = now
        released = self.release_idle(self._idle_timeout)
        if released:
            logger.info("Released %d idle Odoo connection(s)", len(released))

    def release_idle(self, max_idle_seconds: float) -> list[str]:
        """Disconnect identities untouched for ``max_idle_seconds``.

        Long-lived sessions are the cost of a shared deployment: without this,
        everyone who ran one query in the morning still holds an Odoo session at
        midnight. ``DEFAULT_IDENTITY`` is exempt — it is the stdio/env-credential
        connection, and nothing would re-establish it.
        """
        cutoff = time.monotonic() - max_idle_seconds
        with self._lock:
            stale = [
                identity
                for identity, last_used in self._last_used.items()
                if last_used < cutoff and identity != DEFAULT_IDENTITY
            ]
            for identity in stale:
                self._managers.pop(identity).disconnect()
                self._logins.pop(identity, None)
                del self._last_used[identity]
            return stale

    def shutdown(self) -> None:
        """Disconnect every identity. Called once on server shutdown."""
        with self._lock:
            for manager in self._managers.values():
                manager.disconnect()
            self._managers.clear()
            self._logins.clear()
            self._last_used.clear()

    @property
    def identities(self) -> list[str]:
        with self._lock:
            return sorted(self._managers)


registry = ConnectionRegistry()


def current_identity() -> str:
    """Identity of the caller currently being served.

    Reads the authenticated subject from the access token when the server runs
    behind an auth provider. Everything else — stdio, an unauthenticated HTTP
    deployment, code called outside a request — shares ``DEFAULT_IDENTITY``, so
    the single-user behaviour is exactly what it was before identities existed.

    fastmcp is imported lazily: this module is otherwise transport-agnostic and
    stays importable (and testable) without a server context.

    A failure to *read* a token is deliberately not caught. Once auth is
    configured, falling back to the default identity would hand the caller the
    server's own env-credential connection — a broken token must fail the
    request, not quietly upgrade it.
    """
    try:
        from fastmcp.server.dependencies import get_access_token
    except ImportError:  # used as a library, without the server extras
        return DEFAULT_IDENTITY

    token = get_access_token()
    if token is None:  # no auth provider, or no request in flight
        return DEFAULT_IDENTITY
    return token.subject or token.client_id or DEFAULT_IDENTITY


class _CurrentManager:
    """Module-level stand-in that resolves to the calling identity's manager.

    Tool modules bind ``odoo_manager`` once at import time, so the object they
    hold must stay the same forever while the connection behind it changes from
    request to request. Forwarding attribute access keeps all ~40 call sites —
    and the stdio path — untouched by the move to per-identity connections.
    """

    def __getattr__(self, name: str) -> Any:
        return getattr(registry.get(current_identity()), name)

    def __repr__(self) -> str:
        return f"<odoo_manager identity={current_identity()!r}>"


# Global entry point: looks like one manager, resolves to the caller's own.
odoo_manager: OdooConnectionManager = cast("OdooConnectionManager", _CurrentManager())
