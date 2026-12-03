"""Odoo connection manager with thread-safe operations."""

import logging
import threading
import time
from collections.abc import Callable
from typing import Any, cast

import odoorpc

from odoo_fast_mcp.config import web_base_url

logger = logging.getLogger(__name__)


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
            return f"{self.odoo.env.db}@{self.web_url}"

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
        """
        with self._lock:
            try:
                new_odoo = odoorpc.ODOO(host, protocol, port)
                new_odoo.config["timeout"] = timeout

                if database and username and password:
                    new_odoo.login(database, username, password)
                    self._odoo = new_odoo
                    self._connected = True
                    self._web_url = web_base_url(host, port, protocol)
                    return {
                        "status": "connected",
                        "host": host,
                        "port": port,
                        "web_url": self._web_url,
                        "database": database,
                        "user": self.get_user_info()["name"],
                        "uid": self._odoo.env.uid,
                        "version": self._odoo.version,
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

    def get_user_info(self, with_company: bool = False) -> dict[str, Any]:
        """Read the authenticated user's name (and company) with an explicit field list.

        A bare ``env.user.name`` makes odoorpc read the whole res.users record,
        which fires every computed field on the model — restricted service
        accounts then hit AccessError on models they cannot read (e.g. a custom
        compute touching account.move.line without compute_sudo).
        """
        fields = ["name", "company_id"] if with_company else ["name"]
        rec = self.odoo.execute("res.users", "read", [self.odoo.env.uid], fields)[0]
        info: dict[str, Any] = {"name": rec["name"]}
        if with_company:
            info["company"] = rec["company_id"][1] if rec["company_id"] else None
        return info

    def disconnect(self) -> dict[str, str]:
        """Disconnect from Odoo server."""
        with self._lock:
            if self._odoo:
                self._odoo = None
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
    ) -> list[int]:
        """Search for record IDs matching the domain."""
        domain = domain or []
        return self.odoo.env[model].search(domain, offset=offset, limit=limit, order=order)

    def read(
        self,
        model: str,
        ids: list[int],
        fields: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Read records by IDs."""
        return self.odoo.execute(model, "read", ids, fields or [])

    def search_read(
        self,
        model: str,
        domain: list | None = None,
        fields: list[str] | None = None,
        offset: int = 0,
        limit: int | None = None,
        order: str | None = None,
    ) -> list[dict[str, Any]]:
        """Search and read records in a single call."""
        domain = domain or []
        return self.odoo.env[model].search_read(
            domain, fields=fields, offset=offset, limit=limit, order=order,
        )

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
    ) -> list[dict[str, Any]]:
        """Group records and aggregate each group, in one query.

        Through the model rather than bare ``execute_kw`` so the user context
        goes along, as with ``search_read``: group labels such as month names
        and selection values come back in the user's language.
        """
        return self.odoo.env[model].read_group(
            domain, fields, groupby,
            offset=offset, limit=limit, orderby=orderby or False, lazy=lazy,
        )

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
        if context:
            return self.odoo.execute_kw(model, "write", [ids, values], {"context": context})
        return self.odoo.execute(model, "write", ids, values)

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
        """
        kwargs: dict[str, Any] = {
            "body": body,
            "message_type": "comment",
            "subtype_xmlid": "mail.mt_note",
        }
        if attachment_ids:
            kwargs["attachment_ids"] = attachment_ids
        if context:
            kwargs["context"] = context
        return self.odoo.execute_kw(model, "message_post", [[res_id]], kwargs)

    def unlink(self, model: str, ids: list[int]) -> bool:
        """Delete records."""
        return self.odoo.execute(model, "unlink", ids)

    def search_count(self, model: str, domain: list | None = None) -> int:
        """Count records matching the domain."""
        domain = domain or []
        return self.odoo.env[model].search_count(domain)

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
        return self.odoo.execute(model, method, *args)

    def execute_kw(
        self,
        model: str,
        method: str,
        args: list | None = None,
        kwargs: dict | None = None,
    ) -> Any:
        """Execute method with explicit args and kwargs."""
        args = args or []
        kwargs = kwargs or {}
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
        """
        attributes = attributes or ["string", "type", "required", "readonly", "help", "relation"]
        return self.odoo.execute_kw(model, "fields_get", [], {"attributes": attributes})

    def list_models(self, filter_installed: bool = True) -> list[dict[str, Any]]:
        """List available models in the system."""
        domain: list[Any] = [("transient", "=", False)]
        if filter_installed:
            # Filter to only show models from installed modules
            # by checking if the model has any records in ir.model.access
            domain.append(("access_ids", "!=", False))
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
        report_model = self.odoo.env["ir.actions.report"]
        reports = report_model.search_read(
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
    ) -> list[tuple[int, str]]:
        """Search for records by name."""
        args = args or []
        return self.odoo.execute(model, "name_search", name, args, operator, limit)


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
