"""Odoo's JSON-2 API: ``POST /json/2/<model>/<method>``, Odoo 19 and later.

Odoo 19 deprecated ``/jsonrpc`` and ``/xmlrpc``, and Odoo 20 logs a warning of
several lines for every call to them; they are due to be removed in Odoo 22.
JSON-2 takes a bearer API key (scope ``rpc``) instead of a session, the
database in ``X-Odoo-Database``, and named arguments only: the record ids go
in ``ids``, everything else by parameter name.

Errors come back as ``odoorpc.error.RPCError`` with the same ``info`` shape
odoorpc gives (``info["data"]["name"]`` is the exception class), so code that
handles an Odoo error over ``/jsonrpc`` handles it here too.
"""

from __future__ import annotations

import json
import logging
import urllib.error
import urllib.request
from typing import Any
from urllib.parse import quote

import odoorpc

logger = logging.getLogger(__name__)

# Parameter names of the methods the server calls with positional arguments,
# as Odoo 19 and 20 declare them: (takes ids first, names of the rest).
SIGNATURES: dict[str, tuple[bool, tuple[str, ...]]] = {
    "search": (False, ("domain", "offset", "limit", "order")),
    "search_read": (False, ("domain", "fields", "offset", "limit", "order")),
    "search_count": (False, ("domain", "limit")),
    "fields_get": (False, ("allfields", "attributes")),
    "create": (False, ("vals_list",)),
    "default_get": (False, ("fields",)),
    "name_search": (False, ("name", "domain", "operator", "limit")),
    "formatted_read_group": (
        False, ("domain", "groupby", "aggregates", "having", "offset", "limit", "order"),
    ),
    "context_get": (False, ()),
    "check": (False, ("mode", "values")),
    "read": (True, ("fields", "load")),
    "write": (True, ("vals",)),
    "unlink": (True, ()),
    "copy": (True, ("default",)),
    "message_post": (True, ()),
    "web_save_multi": (True, ("vals_list", "specification")),
}


class Json2Unavailable(ConnectionError):  # noqa: N818 - a ConnectionError, named for the case
    """This server, or this secret, cannot use JSON-2: no such route, or not an API key."""


def is_ids(value: Any) -> bool:
    """A record id or a non-empty list of ids. An empty list may as well be a domain."""
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return True
    return (
        isinstance(value, (list, tuple))
        and len(value) > 0
        and all(isinstance(item, int) and not isinstance(item, bool) for item in value)
    )


def named_arguments(
    method: str,
    args: list[Any],
    kwargs: dict[str, Any],
) -> tuple[list[int] | None, dict[str, Any]] | None:
    """``(ids, named)`` for an ``execute_kw(model, method, args, kwargs)`` call.

    None when the positional arguments cannot be named: a method outside
    :data:`SIGNATURES` with more than a leading list of ids. The caller then
    falls back to ``/jsonrpc`` for that one call.
    """
    named = dict(kwargs)
    rest = list(args)
    ids: list[int] | None = None
    signature = SIGNATURES.get(method)
    if signature is None:
        if rest and is_ids(rest[0]):
            first = rest.pop(0)
            ids = [first] if isinstance(first, int) else list(first)
        return None if rest else (ids, named)

    takes_ids, names = signature
    if takes_ids:
        if not rest:
            return None
        first = rest.pop(0)
        ids = [first] if isinstance(first, int) else list(first)
    if len(rest) > len(names):
        return None
    for name, value in zip(names, rest, strict=False):
        if name in named:
            return None
        named[name] = value
    return ids, named


class Json2Client:
    """Calls to one Odoo database as the user an API key belongs to."""

    def __init__(self, base_url: str, api_key: str, database: str, timeout: float) -> None:
        self.base_url = base_url.rstrip("/")
        self.database = database
        self.timeout = timeout
        self._api_key = api_key

    def call(self, model: str, method: str, ids: list[int] | None = None, **named: Any) -> Any:
        """``model.method`` on ``ids`` with ``named`` arguments, ``context`` included."""
        body = dict(named)
        if ids:
            body["ids"] = ids
        url = f"{self.base_url}/json/2/{quote(model, safe='')}/{quote(method, safe='')}"
        headers = {
            "Authorization": f"bearer {self._api_key}",
            "X-Odoo-Database": self.database,
            "Content-Type": "application/json; charset=utf-8",
            "Accept": "application/json",
        }
        status, data = self._post(url, body, headers)
        if status == 200:
            return json.loads(data) if data else None
        if status in (401, 403) and _error(data)[0] in ("", "werkzeug.exceptions.Unauthorized"):
            msg = f"Odoo refused the API key for JSON-2 (HTTP {status})"
            raise Json2Unavailable(msg)
        if status == 404 and not _error(data)[0]:
            msg = f"Odoo has no JSON-2 route at {self.base_url} (HTTP 404)"
            raise Json2Unavailable(msg)
        name, message, debug = _error(data)
        raise odoorpc.error.RPCError(
            message or f"HTTP {status} from {model}.{method}",
            {"code": status, "data": {"name": name, "message": message, "debug": debug}},
        )

    def execute_kw(
        self, uid: int, model: str, method: str, args: list[Any], kwargs: dict[str, Any],
    ) -> Any:
        """The same call over ``/jsonrpc``, for arguments JSON-2 cannot name.

        An API key works there as a password, outside a web session. Odoo logs
        its deprecation warning for this call only.
        """
        payload = {
            "jsonrpc": "2.0",
            "method": "call",
            "params": {
                "service": "object",
                "method": "execute_kw",
                "args": [self.database, uid, self._api_key, model, method, args, kwargs],
            },
        }
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        status, data = self._post(f"{self.base_url}/jsonrpc", payload, headers)
        answer = json.loads(data) if data else {}
        if status == 200 and "error" not in answer:
            return answer.get("result")
        error = answer.get("error") or {}
        raise odoorpc.error.RPCError(
            (error.get("data") or {}).get("message") or error.get("message") or f"HTTP {status}",
            error or {"code": status},
        )

    def _post(self, url: str, body: Any, headers: dict[str, str]) -> tuple[int, bytes]:
        request = urllib.request.Request(  # noqa: S310 - the URL is the configured Odoo
            url, data=json.dumps(body).encode(), headers=headers, method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:  # noqa: S310
                return response.status, response.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            msg = f"Odoo did not answer at {self.base_url}: {exc}"
            raise ConnectionError(msg) from exc


def _error(data: bytes) -> tuple[str, str, str]:
    """``(name, message, debug)`` of a JSON-2 error body, empty strings if none."""
    try:
        body = json.loads(data)
    except ValueError:
        return "", "", ""
    if not isinstance(body, dict):
        return "", "", ""
    return str(body.get("name") or ""), str(body.get("message") or ""), str(body.get("debug") or "")
