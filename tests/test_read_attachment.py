"""A file on a record comes back as something the model can use, or as a link.

Through `read` a file is base64: the model can neither look at it nor read it.
`read_attachment` gives the text of a text file, the text Odoo extracted from a
PDF or Office file, an image as an image, and a download link for the rest.
It never fetches content it will not return.
"""

import asyncio
import base64
import json

import pytest
from mcp.types import ImageContent

import odoo_fast_mcp.tools.files as files
from odoo_fast_mcp.connection import OdooConnectionManager

WEB = "https://odoo.example.test"
PNG = b"\x89PNG\r\n\x1a\n" + bytes(64)
JPEG = b"\xff\xd8\xff\xe0" + bytes(64)


class FakeManager:
    web_url = WEB

    def __init__(self, meta, content=b"", index=None):
        self.meta = {"name": "file", "type": "binary", "url": False,
                     "res_model": "project.task", "res_id": 42, **meta}
        self.meta.setdefault("file_size", len(content))
        self.content = content
        self.index = index
        self.fetched = 0
        self.indexed = 0

    def read_attachment(self, attachment_id, with_index=False):
        if with_index:
            self.indexed += 1
            return {**self.meta, "index_content": self.index}
        return dict(self.meta)

    def attachment_bytes(self, attachment_id):
        self.fetched += 1
        return self.content


def call(monkeypatch, manager, attachment_id=5):
    monkeypatch.setattr(files, "odoo_manager", manager)
    result = asyncio.run(files.read_attachment(attachment_id=attachment_id))
    info = json.loads(result.content[0].text)
    return info, result.content[1:]


def test_a_text_file_is_its_text(monkeypatch):
    info, extra = call(monkeypatch, FakeManager({"mimetype": "text/csv"}, "név;qty\nA;1\n".encode()))
    assert (info["kind"], info["text"], info["truncated"]) == ("text", "név;qty\nA;1\n", False)
    assert extra == []


def test_a_long_text_is_cut_and_says_so(monkeypatch):
    text = "x" * (files.READ_TEXT_MAX_CHARS + 10)
    info, _ = call(monkeypatch, FakeManager({"mimetype": "application/json"}, text.encode()))
    assert info["truncated"] is True
    assert len(info["text"]) == files.READ_TEXT_MAX_CHARS
    assert str(len(text)) in info["note"]


def test_a_large_text_file_is_a_link_and_is_never_fetched(monkeypatch):
    manager = FakeManager({"mimetype": "text/plain", "file_size": files.READ_TEXT_MAX_BYTES + 1})
    info, _ = call(monkeypatch, manager)
    assert info["kind"] == "link"
    assert manager.fetched == 0


def test_a_pdf_is_the_text_odoo_extracted(monkeypatch):
    manager = FakeManager({"mimetype": "application/pdf"}, index="Invoice INV/2026/0042\nTotal 120.00")
    info, _ = call(monkeypatch, manager)
    assert (info["kind"], info["text"]) == ("extracted_text", "Invoice INV/2026/0042\nTotal 120.00")
    assert manager.fetched == 0


@pytest.mark.parametrize("index", [False, "", "application"])
def test_a_pdf_odoo_extracted_nothing_from_is_a_link(monkeypatch, index):
    # Without attachment_indexation, Odoo 16 to 19 store the main type as the index.
    info, _ = call(monkeypatch, FakeManager({"mimetype": "application/pdf"}, index=index))
    assert info["kind"] == "link"
    assert "attachment_indexation" in info["note"]


def test_the_index_is_read_only_for_files_that_have_one(monkeypatch):
    manager = FakeManager({"mimetype": "text/plain"}, b"hello")
    call(monkeypatch, manager)
    assert manager.indexed == 0


def test_an_image_is_the_image(monkeypatch):
    info, (image,) = call(monkeypatch, FakeManager({"mimetype": "image/png"}, PNG))
    assert info["kind"] == "image"
    assert isinstance(image, ImageContent)
    assert image.mimeType == "image/png"
    assert base64.b64decode(image.data) == PNG


def test_the_image_type_comes_from_the_bytes(monkeypatch):
    # A model API refuses an image declared as one type and encoded as another.
    info, (image,) = call(monkeypatch, FakeManager({"mimetype": "image/png"}, JPEG))
    assert image.mimeType == info["mimetype"] == "image/jpeg"


def test_a_file_declared_an_image_that_is_not_one_is_a_link(monkeypatch):
    info, extra = call(monkeypatch, FakeManager({"mimetype": "image/png"}, b"<html>not found</html>"))
    assert info["kind"] == "link"
    assert extra == []


def test_a_large_image_is_a_link_and_is_never_fetched(monkeypatch):
    manager = FakeManager({"mimetype": "image/png", "file_size": files.READ_IMAGE_MAX_BYTES + 1})
    info, extra = call(monkeypatch, manager)
    assert (info["kind"], extra, manager.fetched) == ("link", [], 0)


def test_an_svg_is_its_text(monkeypatch):
    svg = b'<svg xmlns="http://www.w3.org/2000/svg"/>'
    info, extra = call(monkeypatch, FakeManager({"mimetype": "image/svg+xml"}, svg))
    assert (info["kind"], info["text"], extra) == ("text", svg.decode(), [])


@pytest.mark.parametrize("mimetype", ["image/tiff", "image/bmp", "application/zip", "video/mp4", ""])
def test_anything_else_is_a_link(monkeypatch, mimetype):
    manager = FakeManager({"mimetype": mimetype}, b"PK\x03\x04")
    info, extra = call(monkeypatch, manager)
    assert (info["kind"], extra, manager.fetched) == ("link", [], 0)
    assert info["download_url"] == f"{WEB}/web/content/5?download=true"


def test_a_url_attachment_is_its_url(monkeypatch):
    manager = FakeManager({"type": "url", "url": "https://example.test/spec", "mimetype": False})
    info, _ = call(monkeypatch, manager)
    assert (info["kind"], info["url"]) == ("url", "https://example.test/spec")


def test_the_answer_names_the_record_the_file_is_on(monkeypatch):
    info, _ = call(monkeypatch, FakeManager({"mimetype": "text/plain", "name": "notes.txt"}, b"x"))
    assert (info["id"], info["name"], info["res_model"], info["res_id"]) == (5, "notes.txt", "project.task", 42)


# --- What the manager asks Odoo for -------------------------------------------


class _Odoo:
    def __init__(self, version, row):
        self.version = version
        self.row = row
        self.calls = []

    def execute_kw(self, model, method, args, kwargs):
        self.calls.append((model, method, args))
        return [self.row]


@pytest.mark.parametrize(
    ("version", "row"),
    [
        ("16.0", {"datas": base64.b64encode(PNG).decode()}),
        ("20.0", {"raw": {"content": base64.b64encode(PNG).decode(), "size": len(PNG)}}),
    ],
)
def test_the_bytes_come_from_the_field_the_version_has(version, row):
    manager = OdooConnectionManager()
    manager._odoo = _Odoo(version, row)
    manager._connected = True
    assert manager.attachment_bytes(5) == PNG
    assert manager._odoo.calls == [("ir.attachment", "read", [[5], list(row)])]


def test_metadata_leaves_the_index_out_unless_asked():
    manager = OdooConnectionManager()
    manager._odoo = _Odoo("16.0", {})
    manager._connected = True
    manager.read_attachment(5)
    manager.read_attachment(5, with_index=True)
    (_, _, (_, plain)), (_, _, (_, indexed)) = manager._odoo.calls
    assert "index_content" not in plain
    assert "index_content" in indexed
