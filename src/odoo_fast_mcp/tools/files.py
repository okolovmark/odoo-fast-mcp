"""Files on records, read the way a model can use them: read_attachment.

`begin_upload` takes a file to Odoo. This is the way back. Through `read` the
only form a file has is its base64, which a model can neither look at nor
read, and which fills its context by the byte. So the file is turned into what
the model can take: its text, the text Odoo extracted from it, or the image
itself. Anything else is a link for the person.
"""

import base64
import json
from typing import Annotated, Any

from anyio import to_thread
from fastmcp.tools import ToolResult
from mcp.types import ImageContent, TextContent
from pydantic import Field

from odoo_fast_mcp.connection import odoo_manager
from odoo_fast_mcp.server import mcp

# A text file past this size is a link: read whole, it would fill the context.
READ_TEXT_MAX_BYTES = 1_000_000
READ_TEXT_MAX_CHARS = 100_000
# An image costs the model tokens by its pixels, but the base64 in the tool
# result is sent and held at full size; past this it is a link.
READ_IMAGE_MAX_BYTES = 256 * 1024
# The image types a model takes inline. SVG, TIFF and the rest are a link.
INLINE_IMAGE_MIMETYPES = {"image/png", "image/jpeg", "image/gif", "image/webp"}

TEXT_MIMETYPES = {
    "application/json",
    "application/xml",
    "application/javascript",
    "application/x-yaml",
    "application/yaml",
    "application/csv",
    "application/x-sh",
    "application/sql",
}
# Odoo keeps the text of these in index_content, with its attachment_indexation
# module installed. Without it, Odoo 16 to 19 store the main type ("application").
EXTRACTED_TEXT_MIMETYPES = (
    "application/pdf",
    "application/msword",
    "application/vnd.ms-",
    "application/vnd.openxmlformats-officedocument.",
    "application/vnd.oasis.opendocument.",
    "application/rtf",
)


def is_text_mimetype(mimetype: str) -> bool:
    return (
        mimetype.startswith("text/")
        or mimetype in TEXT_MIMETYPES
        or mimetype.endswith(("+json", "+xml"))
    )


def image_format(data: bytes) -> str | None:
    """The format the bytes are, of those a model takes inline: png, jpeg, gif, webp.

    Read from the bytes, not the declared mimetype: a model API refuses an
    image whose declared type does not match its content.
    """
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


def _result(info: dict[str, Any], *blocks: Any) -> ToolResult:
    text = TextContent(type="text", text=json.dumps(info, ensure_ascii=False, indent=2))
    return ToolResult(content=[text, *blocks])


def _link(info: dict[str, Any], why: str) -> ToolResult:
    return _result({**info, "kind": "link", "note": why})


@mcp.tool(
    annotations={
        "title": "Read Attachment",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
async def read_attachment(
    attachment_id: Annotated[
        int,
        Field(
            description="ir.attachment id. A record's files: search_read on ir.attachment "
            'with [["res_model", "=", model], ["res_id", "=", id]].',
            ge=1,
        ),
    ],
) -> ToolResult:
    """Read a file attached to a record: its text, or the image itself.

    - text files up to 1 MB: their text, up to 100,000 characters
    - PDF and Office files: the text Odoo extracted from them (only with
      Odoo's attachment_indexation module installed)
    - PNG, JPEG, GIF and WebP images up to 256 KB: the image, for you to look at
    - anything else, or larger: `download_url`, for a person signed in to Odoo

    The answer names the file, its `mimetype`, `size` and `kind`
    (text, extracted_text, image, url or link).
    """

    def _read() -> ToolResult:
        meta = odoo_manager.read_attachment(attachment_id)
        mimetype = meta.get("mimetype") or ""
        size = meta.get("file_size")
        info: dict[str, Any] = {
            "id": attachment_id,
            "name": meta.get("name"),
            "mimetype": mimetype,
            "size": size,
            "res_model": meta.get("res_model"),
            "res_id": meta.get("res_id"),
            "download_url": f"{odoo_manager.web_url}/web/content/{attachment_id}?download=true",
        }

        if meta.get("type") == "url":
            return _result({**info, "kind": "url", "url": meta.get("url")})

        if mimetype.startswith(EXTRACTED_TEXT_MIMETYPES):
            index = odoo_manager.read_attachment(attachment_id, with_index=True)
            text = (index.get("index_content") or "").strip()
            if text and text != mimetype.split("/")[0]:
                return _text(info, text, "extracted_text")
            return _link(
                info,
                "Odoo extracted no text from this file. It does so for PDF and Office "
                "files only with its attachment_indexation module.",
            )

        if is_text_mimetype(mimetype):
            if size is not None and size > READ_TEXT_MAX_BYTES:
                return _link(info, f"Text files over {READ_TEXT_MAX_BYTES} bytes are a link.")
            data = odoo_manager.attachment_bytes(attachment_id)
            return _text(info, data.decode("utf-8", errors="replace"), "text")

        if mimetype not in INLINE_IMAGE_MIMETYPES:
            return _link(info, f"{mimetype} files are a link." if mimetype else "Files of no known type are a link.")
        if size is not None and size > READ_IMAGE_MAX_BYTES:
            return _link(info, f"Images over {READ_IMAGE_MAX_BYTES // 1024} KB are a link.")

        data = odoo_manager.attachment_bytes(attachment_id)
        fmt = image_format(data)
        if fmt is None:
            return _link(info, f"The content is not a PNG, JPEG, GIF or WebP image ({mimetype}).")
        if len(data) > READ_IMAGE_MAX_BYTES:
            return _link(info, f"Images over {READ_IMAGE_MAX_BYTES // 1024} KB are a link.")
        image = ImageContent(
            type="image",
            data=base64.b64encode(data).decode("ascii"),
            mimeType=f"image/{fmt}",
        )
        return _result({**info, "mimetype": f"image/{fmt}", "kind": "image"}, image)

    return await to_thread.run_sync(_read)


def _text(info: dict[str, Any], text: str, kind: str) -> ToolResult:
    truncated = len(text) > READ_TEXT_MAX_CHARS
    body = {**info, "kind": kind, "truncated": truncated}
    if truncated:
        body["note"] = f"Cut at {READ_TEXT_MAX_CHARS} of {len(text)} characters."
    return _result({**body, "text": text[:READ_TEXT_MAX_CHARS]})
