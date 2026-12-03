"""Files into Odoo without passing them through the model.

A tool call carries JSON, so through the other tools the only way a file reaches
Odoo is base64 that the model types out in the call: hundreds of thousands of
characters for one screenshot, each a chance to corrupt it, all of it paid for
in context. Here the model asks for an upload link instead, and the shell it
runs in sends the bytes straight to this server, which stores them in Odoo as
the person who asked.

Two ways to serve the link, one contract. Signed in over HTTP, the link is a
route on the server itself, bound to the caller's stored credential: that is
what lets a request carrying no token act as them. Over stdio the server runs on
the person's own machine, logged in as them from its environment, and has no
HTTP server, so it opens a listener of its own on 127.0.0.1 for the links. The
model sees the same tool, the same answer and the same command either way.
"""

import base64
import logging
import socket
import threading
import time
from typing import Annotated, Any, Protocol

import odoorpc
import uvicorn
from anyio import to_thread
from fastmcp import FastMCP
from pydantic import Field
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from odoo_fast_mcp.auth.store import new_secret
from odoo_fast_mcp.connection import current_identity, odoo_manager, registry

logger = logging.getLogger(__name__)

UPLOAD_PATH = "/upload"
UPLOAD_TTL_SECONDS = 10 * 60
# Screenshots are well under 1 MB and a demo GIF runs 3-10 MB. The nginx vhost
# in front of the server allows the same on this path and 1 MB everywhere else.
MAX_UPLOAD_BYTES = 20 * 1024 * 1024
LOOPBACK_HOST = "127.0.0.1"


class TicketStore(Protocol):
    """Where an issued link waits for its file."""

    def put_upload(self, ticket: str, data: dict[str, Any], expires_at: float) -> None: ...

    def take_upload(self, ticket: str) -> dict[str, Any] | None: ...


class MemoryTickets:
    """Upload tickets held by this process.

    A local server has no state database and needs none: a link lives minutes,
    and dies with the server that issued it either way.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._tickets: dict[str, tuple[dict[str, Any], float]] = {}

    def put_upload(self, ticket: str, data: dict[str, Any], expires_at: float) -> None:
        now = time.time()
        with self._lock:
            # Swept on the way in, so links nobody used do not pile up.
            self._tickets = {key: entry for key, entry in self._tickets.items() if entry[1] >= now}
            self._tickets[ticket] = (data, expires_at)

    def take_upload(self, ticket: str) -> dict[str, Any] | None:
        """Redeem a ticket. Single-use, as in the state database: the first request burns it."""
        with self._lock:
            entry = self._tickets.pop(ticket, None)
        if entry is None or entry[1] < time.time():
            return None
        return entry[0]


class _Moved(Exception):
    """The session that would store the file is no longer on the database the link was for."""


class Uploads:
    """Issues one-time upload links and turns what arrives on them into attachments."""

    # The 401 a link answers when no Odoo session can be had for it.
    signed_out = "Not signed in to Odoo. Reconnect the connector and try again."

    def __init__(
        self,
        store: TicketStore,
        base_url: str,
        max_bytes: int = MAX_UPLOAD_BYTES,
        ttl_seconds: int = UPLOAD_TTL_SECONDS,
    ) -> None:
        self._store = store
        self._base_url = base_url.rstrip("/")
        self.max_bytes = max_bytes
        self.ttl_seconds = ttl_seconds

    def issue(
        self,
        identity: str,
        model: str,
        res_id: int,
        name: str,
        mimetype: str | None,
        target: str,
    ) -> str:
        """A link that stores one file on one record as ``identity``. Returns its URL.

        ``target`` is the database the record was checked on, as
        :attr:`OdooConnectionManager.target` gives it.
        """
        ticket = new_secret()
        self._store.put_upload(
            ticket,
            {
                "subject": identity,
                "target": target,
                "model": model,
                "res_id": res_id,
                "name": name,
                "mimetype": mimetype,
            },
            expires_at=time.time() + self.ttl_seconds,
        )
        return f"{self._origin()}{UPLOAD_PATH}/{ticket}"

    def _origin(self) -> str:
        """Scheme, host and port of the server the links point at."""
        return self._base_url

    async def receive(self, request: Request) -> Response:
        """``POST /upload/<ticket>`` with the raw file as the body."""
        # Burnt before anything else: a link that failed half-way is not left
        # lying around to be retried by whoever reads the log line.
        ticket = self._store.take_upload(request.path_params["ticket"])
        if ticket is None:
            return _error(404, "This upload link is unknown, used or expired. Ask for a new one.")

        declared = request.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > self.max_bytes:
            return _error(413, f"The file is larger than {self.max_bytes} bytes.")
        body = await _read_capped(request, self.max_bytes)
        if body is None:
            return _error(413, f"The file is larger than {self.max_bytes} bytes.")
        if not body:
            return _error(400, "The request had no body. Send the file with --data-binary @FILE.")

        try:
            attachment = await to_thread.run_sync(lambda: _store_in_odoo(ticket, body))
        except ConnectionError:
            # Signed in: no stored credential any more, signed out or the key
            # revoked. Local: the server was disconnected.
            return _error(401, self.signed_out)
        except _Moved as exc:
            return _error(409, str(exc))
        except odoorpc.error.RPCError as exc:
            info = exc.info if isinstance(exc.info, dict) else {}
            name = info.get("data", {}).get("name", "")
            return _error(403 if name.endswith("AccessError") else 400, str(exc))

        logger.info(
            "Stored %s (%d bytes) on %s,%s as attachment %s for %s",
            ticket["name"], len(body), ticket["model"], ticket["res_id"],
            attachment["id"], ticket["subject"],
        )
        return JSONResponse(attachment, status_code=201)


async def _read_capped(request: Request, limit: int) -> bytes | None:
    """The request body, or None as soon as it grows past ``limit``.

    Content-Length is only a claim, and a chunked body has none: the count that
    matters is the one taken while reading.
    """
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


def _store_in_odoo(ticket: dict[str, Any], body: bytes) -> dict[str, Any]:
    """Create the attachment as the person the ticket was issued to."""
    manager = registry.get(ticket["subject"])
    # A local server can be moved to another database with `connect` between
    # the link and the file. The same id there is another record, or none:
    # refuse rather than attach to whatever it is.
    if manager.target != ticket["target"]:
        msg = (
            f"This link was issued on {ticket['target']}, and the server is now connected "
            f"to {manager.target}. Ask for a new link."
        )
        raise _Moved(msg)
    values = {
        "name": ticket["name"],
        manager.attachment_content_field: base64.b64encode(body).decode(),
        "res_model": ticket["model"],
        "res_id": ticket["res_id"],
    }
    if ticket["mimetype"]:
        values["mimetype"] = ticket["mimetype"]
    # Odoo shrinks PNG/JPEG over 1920 px on the way in. A screenshot is evidence:
    # the bytes on the record are the bytes that were sent, and their checksum
    # matches the file on disk.
    attachment_id = manager.execute_kw(
        "ir.attachment", "create", [values], {"context": {"image_no_postprocess": True}},
    )
    row = manager.read("ir.attachment", [attachment_id], ["name", "mimetype", "file_size", "checksum"])
    return {**row[0], "res_model": ticket["model"], "res_id": ticket["res_id"]}


def _error(status: int, message: str) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status)


class LoopbackUploads(Uploads):
    """Upload links for a server on the person's own machine, over stdio.

    There is no HTTP server for a link to point at, so this opens one: on
    127.0.0.1 only, on a port the system picks, when the first link is asked
    for, so a session that never uploads listens on nothing. Everything past
    the address is the hosted service unchanged: one-time links, the same cap,
    the same answer, and the file stored by the session that asked for it,
    which over stdio is the person's own login from the environment.
    """

    signed_out = "Not connected to Odoo. Use `connect`, then ask for a new link."

    def __init__(
        self,
        max_bytes: int = MAX_UPLOAD_BYTES,
        ttl_seconds: int = UPLOAD_TTL_SECONDS,
    ) -> None:
        super().__init__(MemoryTickets(), "", max_bytes=max_bytes, ttl_seconds=ttl_seconds)
        self._lock = threading.Lock()
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None
        self._socket: socket.socket | None = None

    def _origin(self) -> str:
        """The listener's address, opening it on first use."""
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                self._listen()
            return self._base_url

    def _listen(self) -> None:
        if self._socket is not None:  # a listener that died: start over on a new port
            self._socket.close()
        # Bound here rather than by uvicorn, so the port is known, and accepting
        # into the backlog, before the link that names it is handed out.
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind((LOOPBACK_HOST, 0))
        sock.listen()
        app = Starlette(routes=[Route(f"{UPLOAD_PATH}/{{ticket}}", self.receive, methods=["POST"])])
        server = uvicorn.Server(
            uvicorn.Config(
                app,
                lifespan="off",
                ws="none",
                # Over stdio, stdout is the protocol channel, and uvicorn's own
                # logging config sends the access log there: one line of it
                # corrupts the stream. Its messages go wherever the server's
                # logging goes, and only from warnings up.
                log_config=None,
                access_log=False,
                log_level="warning",
            ),
        )
        # A thread with its own event loop, not a task in the server's: the
        # stdio loop's lifespan holds no background tasks (see server.lifespan),
        # and uvicorn installs signal handlers only on the main thread.
        thread = threading.Thread(
            target=server.run, kwargs={"sockets": [sock]}, name="odoo-mcp-uploads", daemon=True,
        )
        thread.start()
        self._server, self._thread, self._socket = server, thread, sock
        self._base_url = f"http://{LOOPBACK_HOST}:{sock.getsockname()[1]}"
        logger.info("Upload links point at %s", self._base_url)

    def close(self) -> None:
        """Stop listening. Links already handed out stop working."""
        with self._lock:
            server, thread, sock = self._server, self._thread, self._socket
            self._server = self._thread = self._socket = None
        if server is not None:
            server.should_exit = True
        if thread is not None:
            thread.join(timeout=5)
        if sock is not None:
            sock.close()


# =============================================================================
# The tool
# =============================================================================

_uploads: Uploads | None = None


async def begin_upload(
    model: Annotated[str, Field(description="Model of the record the file goes on, e.g. 'project.task'")],
    res_id: Annotated[int, Field(description="ID of that record", ge=1)],
    filename: Annotated[
        str, Field(description="Name the attachment gets in Odoo, e.g. 'KIO-1234_before.png'", min_length=1),
    ],
    mimetype: Annotated[
        str | None,
        Field(description="MIME type. Leave empty and Odoo infers it from the name and content."),
    ] = None,
) -> dict[str, Any]:
    """Get a one-time link that stores a local file on an Odoo record as an attachment.

    Use this instead of base64 `datas` (`raw` on Odoo 20) in `create` on
    ir.attachment: run the returned `command` in a shell with FILE replaced by
    the file's path. The bytes go straight to this server, never through the
    conversation, and are stored exactly as sent, as the Odoo user you are
    connected as.

    One link, one file, within `expires_in` seconds, up to `max_bytes`. The
    upload answers with the attachment's `id` and its sha1 `checksum`; compare
    it with `sha1sum FILE`. To show files in the chatter, post a note with
    `message_post` and `attachment_ids`: one note can carry several.

    Needs a shell that can reach this server. Without one, a small file can
    still go through `create` on ir.attachment with base64 `datas` (`raw` on
    Odoo 20).
    """
    if _uploads is None:
        msg = "Uploads are not enabled on this server."
        raise RuntimeError(msg)
    uploads = _uploads
    identity = current_identity()

    def check() -> tuple[str, str]:
        # Asked now rather than when the file arrives, so a record that is not
        # there, or not theirs to change, costs no upload.
        rows = odoo_manager.read(model, [res_id], ["display_name"])
        if not rows:
            msg = f"{model} {res_id} does not exist."
            raise ValueError(msg)
        # The question Odoo itself asks when the attachment is created: write
        # access to the record it is attached to. An @api.model method, so no ids.
        odoo_manager.execute_kw(
            "ir.attachment", "check", ["create"],
            {"values": {"res_model": model, "res_id": res_id}},
        )
        return rows[0]["display_name"], odoo_manager.target

    record, target = await to_thread.run_sync(check)
    url = uploads.issue(identity, model, res_id, filename, mimetype, target)
    return {
        "record": record,
        "upload_url": url,
        "command": f"curl -sS --fail-with-body --data-binary @FILE '{url}'",
        "expires_in": uploads.ttl_seconds,
        "max_bytes": uploads.max_bytes,
    }


def enable_uploads(mcp: FastMCP, uploads: Uploads) -> None:
    """Publish `begin_upload`, and the route its links point at. Safe to call twice.

    A :class:`LoopbackUploads` answers its links on its own listener and needs
    no route; over stdio there is no HTTP app to put one on anyway.
    """
    global _uploads  # noqa: PLW0603 - one service per process, set once at startup
    already = _uploads is not None
    _uploads = uploads
    if already:
        return
    mcp.tool(
        annotations={
            "title": "Upload a File",
            # Issues a link; the write happens when the file arrives on it.
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": False,
        },
    )(begin_upload)
    if not isinstance(uploads, LoopbackUploads):
        mcp.custom_route(f"{UPLOAD_PATH}/{{ticket}}", methods=["POST"])(_route)


async def _route(request: Request) -> Response:
    # Resolved per request rather than bound at registration, so the route
    # follows whatever service `enable_uploads` installed last.
    if _uploads is None:
        return _error(404, "Uploads are not enabled on this server.")
    return await _uploads.receive(request)
