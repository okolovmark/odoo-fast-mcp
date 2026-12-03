"""A local server attaches files the way the signed-in one does.

Over stdio the server runs on the person's own machine, logged in as them from
its environment, and has no HTTP server. `begin_upload` there still answers
what it answers when signed in, a one-time link and the curl command that uses
it, so a skill attaches a demo video through either server the same way. The
link points at a listener on 127.0.0.1 that opens with the first one.

What has to hold beyond the hosted guarantees (tests/test_uploads.py): the
command works as handed out, the listener is on loopback only and only once
asked for, and nothing it does reaches stdout, which over stdio is the protocol
channel itself.
"""

import asyncio
import base64
import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import pytest
from fastmcp import FastMCP
from test_uploads import PNG, TARGET, FakeManager

import odoo_fast_mcp.uploads as uploads_module
from odoo_fast_mcp.connection import registry
from odoo_fast_mcp.uploads import (
    UPLOAD_PATH,
    LoopbackUploads,
    MemoryTickets,
    begin_upload,
    enable_uploads,
)

# A demo video is megabytes: the size base64 through a tool call cannot carry.
VIDEO = bytes(range(256)) * 12 * 1024

needs_curl = pytest.mark.skipif(shutil.which("curl") is None, reason="the command is curl")


@pytest.fixture
def odoo(monkeypatch):
    manager = FakeManager()
    monkeypatch.setattr(registry, "get", lambda identity: manager)
    return manager


@pytest.fixture
def local(monkeypatch):
    service = LoopbackUploads()
    monkeypatch.setattr(uploads_module, "_uploads", service)
    yield service
    service.close()


def post(url: str, body: bytes) -> tuple[int, dict]:
    request = urllib.request.Request(url, data=body, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def run(command: str, path) -> subprocess.CompletedProcess:
    """What the model does with the answer: FILE replaced by the path, in a shell."""
    return subprocess.run(
        command.replace("FILE", str(path)),
        shell=True, capture_output=True, text=True, timeout=30, check=False,
    )


# --- the tickets -------------------------------------------------------------


def test_a_ticket_in_memory_redeems_once():
    tickets = MemoryTickets()
    tickets.put_upload("t", {"subject": "s"}, expires_at=time.time() + 60)
    assert tickets.take_upload("t") == {"subject": "s"}
    assert tickets.take_upload("t") is None


def test_an_expired_ticket_in_memory_redeems_nothing():
    tickets = MemoryTickets()
    tickets.put_upload("t", {"subject": "s"}, expires_at=time.time() - 1)
    assert tickets.take_upload("t") is None


# --- the listener ------------------------------------------------------------


def test_nothing_listens_until_a_link_is_asked_for(local, odoo):
    # A session that never uploads opens no port.
    assert local._thread is None
    asyncio.run(begin_upload("project.task", 42, "demo.mp4"))
    assert local._thread.is_alive()


def test_the_link_points_at_loopback_only(local, odoo):
    result = asyncio.run(begin_upload("project.task", 42, "demo.mp4"))
    assert urlsplit(result["upload_url"]).hostname == "127.0.0.1"
    assert local._socket.getsockname()[0] == "127.0.0.1"


def test_the_answer_is_the_hosted_one(local, odoo):
    # Same keys, same command: a skill written for the signed-in server works here.
    result = asyncio.run(begin_upload("project.task", 42, "demo.mp4"))
    assert set(result) == {"record", "upload_url", "command", "expires_in", "max_bytes"}
    assert result["command"] == f"curl -sS --fail-with-body --data-binary @FILE '{result['upload_url']}'"
    assert result["record"] == "Fix the scrap report"
    assert (result["expires_in"], result["max_bytes"]) == (local.ttl_seconds, local.max_bytes)


@needs_curl
def test_the_command_handed_out_stores_the_file(local, odoo, tmp_path):
    video = tmp_path / "ARIEL-1_demo.mp4"
    video.write_bytes(VIDEO)
    result = asyncio.run(begin_upload("project.task", 42, video.name))

    done = run(result["command"], video)

    assert done.returncode == 0, done.stdout + done.stderr
    answer = json.loads(done.stdout)
    assert answer["checksum"] == hashlib.sha1(VIDEO).hexdigest()  # noqa: S324 - what Odoo stores
    assert (answer["res_model"], answer["res_id"]) == ("project.task", 42)
    stored = odoo.created[0]
    assert base64.b64decode(stored["datas"]) == VIDEO
    assert stored["name"] == "ARIEL-1_demo.mp4"


def test_one_listener_serves_every_link(local, odoo):
    first = asyncio.run(begin_upload("project.task", 42, "a.png"))
    second = asyncio.run(begin_upload("project.task", 42, "b.png"))
    assert urlsplit(first["upload_url"]).netloc == urlsplit(second["upload_url"]).netloc
    assert post(first["upload_url"], PNG)[0] == 201
    assert post(second["upload_url"], PNG)[0] == 201


def test_a_local_link_works_once(local, odoo):
    url = asyncio.run(begin_upload("project.task", 42, "a.png"))["upload_url"]
    assert post(url, PNG)[0] == 201
    assert post(url, PNG)[0] == 404
    assert len(odoo.created) == 1


def test_a_link_is_refused_once_connect_moved_the_server(local, odoo):
    url = asyncio.run(begin_upload("project.task", 42, "a.png"))["upload_url"]
    odoo.target = "prod@https://odoo.example.test"
    status, body = post(url, PNG)
    assert status == 409
    assert TARGET in body["error"]
    assert odoo.created == []


def test_a_disconnected_server_says_to_connect(local, odoo, monkeypatch):
    url = asyncio.run(begin_upload("project.task", 42, "a.png"))["upload_url"]

    class Disconnected:
        def __getattr__(self, name):
            msg = "Not connected to Odoo."
            raise ConnectionError(msg)

    monkeypatch.setattr(registry, "get", lambda identity: Disconnected())
    status, body = post(url, PNG)
    assert status == 401
    assert "`connect`" in body["error"]


def test_closing_stops_the_listener(local, odoo):
    url = asyncio.run(begin_upload("project.task", 42, "a.png"))["upload_url"]
    local.close()
    with pytest.raises(urllib.error.URLError):
        post(url, PNG)


def test_a_local_service_publishes_the_tool_without_a_route(monkeypatch):
    # Its links go to its own listener; the server's HTTP app, if any, is not involved.
    monkeypatch.setattr(uploads_module, "_uploads", None)
    server = FastMCP("t")
    enable_uploads(server, LoopbackUploads())
    assert asyncio.run(server.local_provider.get_tool("begin_upload")) is not None
    assert not [r for r in server._additional_http_routes if r.path.startswith(UPLOAD_PATH)]


# --- end to end, over stdio --------------------------------------------------


class FakeOdoo(ThreadingHTTPServer):
    """Just enough of Odoo's JSON-RPC for odoorpc to log in and attach a file."""

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _FakeOdooHandler)
        self.attachments: list[dict] = []

    def answer(self, path: str, params: dict):
        if path == "/web/webclient/version_info":
            return {"server_version": "17.0", "server_version_info": [17, 0, 0, "final", 0, ""]}
        service, method, args = params["service"], params["method"], params["args"]
        if (service, method) == ("common", "login"):
            return 2
        model, call = args[3], args[4]
        if (model, call) == ("res.users", "context_get"):
            return {"lang": "en_US", "tz": "UTC"}
        if (model, call) == ("res.users", "read"):
            return [{"id": 2, "name": "Mark"}]
        if (model, call) == ("project.task", "read"):
            return [{"id": 42, "display_name": "Fix the scrap report"}]
        if (model, call) == ("ir.attachment", "check"):
            return True
        if (model, call) == ("ir.attachment", "create"):
            self.attachments.append(args[5][0])
            return len(self.attachments)
        if (model, call) == ("ir.attachment", "read"):
            attachment_id = args[5][0]  # through `execute`: ids, then fields
            raw = base64.b64decode(self.attachments[attachment_id - 1]["datas"])
            return [{
                "id": attachment_id,
                "name": self.attachments[attachment_id - 1]["name"],
                "mimetype": "video/mp4",
                "file_size": len(raw),
                "checksum": hashlib.sha1(raw).hexdigest(),  # noqa: S324
            }]
        msg = f"FakeOdoo does not know {service}.{method} {model}.{call}"
        raise AssertionError(msg)


class _FakeOdooHandler(BaseHTTPRequestHandler):
    server: FakeOdoo

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        result = self.server.answer(self.path, request.get("params") or {})
        body = json.dumps({"jsonrpc": "2.0", "id": request.get("id"), "result": result}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def fake_odoo():
    server = FakeOdoo()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()


@needs_curl
def test_a_demo_video_goes_on_a_task_through_the_stdio_server(fake_odoo, tmp_path):
    # The server as ariel-odoo runs it: stdio, logged in from its environment.
    env = {k: v for k, v in os.environ.items() if not k.startswith(("MCP_", "ODOO_"))}
    env |= {
        "ODOO_URL": f"http://127.0.0.1:{fake_odoo.server_address[1]}",
        "ODOO_DATABASE": "db",
        "ODOO_USERNAME": "mark",
        "ODOO_PASSWORD": "secret",
    }
    process = subprocess.Popen(
        [sys.executable, "-m", "odoo_fast_mcp.server", "--transport", "stdio"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        text=True, bufsize=1, env=env, cwd=tmp_path,
    )
    watchdog = threading.Timer(60, process.kill)
    watchdog.start()

    def send(payload):
        process.stdin.write(json.dumps(payload) + "\n")
        process.stdin.flush()

    def answer_to(request_id):
        # Every line on stdout is protocol. A log line from the listener here
        # would break the client's stream, so anything else fails the test.
        while line := process.stdout.readline():
            message = json.loads(line)
            if message.get("id") == request_id:
                return message
        pytest.fail("the server closed stdout")

    try:
        send({"jsonrpc": "2.0", "id": 1, "method": "initialize",
              "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                         "clientInfo": {"name": "t", "version": "0"}}})
        assert "begin_upload" in answer_to(1)["result"]["instructions"]
        send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        send({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
            "name": "begin_upload",
            "arguments": {"model": "project.task", "res_id": 42, "filename": "ARIEL-1_demo.mp4"},
        }})
        result = answer_to(2)["result"]
        assert not result.get("isError"), result
        link = result["structuredContent"]

        video = tmp_path / "ARIEL-1_demo.mp4"
        video.write_bytes(VIDEO)
        done = run(link["command"], video)

        assert done.returncode == 0, done.stdout + done.stderr
        assert json.loads(done.stdout)["checksum"] == hashlib.sha1(VIDEO).hexdigest()  # noqa: S324
        assert base64.b64decode(fake_odoo.attachments[0]["datas"]) == VIDEO
        assert fake_odoo.attachments[0]["res_id"] == 42

        # Still a clean stream after the listener has served a request.
        send({"jsonrpc": "2.0", "id": 3, "method": "ping"})
        assert answer_to(3)["result"] == {}
    finally:
        watchdog.cancel()
        process.terminate()
        process.wait(timeout=15)
