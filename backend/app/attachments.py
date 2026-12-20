"""Chat attachments: files you attach to a message, and files agents send back.

* You attach files in the chat (button, drag and drop, or paste). They are stored in the
  database with their extracted text, then linked to your message when you send it.
* The agent's turn starts with a short manifest of the files (name, kind, size, ID and,
  for documents, the first lines). It reads them with `read_attachment`, asks its vision
  model about images with `look_at_attachment`, copies them to its workbench with
  `attachment_to_workbench`, and passes them on with `delegate(..., attachment_ids=[...])`.
* Agents whose own model is multimodal can be set to see images directly
  (AgentDef.sees_images): the images then go into the turn itself. They are taken out of
  the saved history afterwards, so the checkpoint doesn't grow by megabytes per picture.
* Agents send files back with `create_file` (text they write), `send_from_workbench`
  (a file from their workbench, e.g. a chart a script made) and `send_from_desktop` (a file
  on their desktop, e.g. one the browser downloaded; `list_desktop_files` finds it).
* `attachment_to_desktop` puts a file in the desktop's ~/Uploads, so the agent can upload it
  to a website (Playwright MCP's browser_file_upload, or the file dialog). Files made during a turn
  appear on the agent's reply; files made by a delegate appear on its delegation card
  and are listed in its result, so the delegator can pick them up. What happens on the way
  (launch check, names, bundling) is in app/deliveries.py; a README is compared with the
  files it comes with in app/readme_check.py.

Every agent working in a conversation can read every file in it, which is what lets a
supervisor pass your PDF on to a teammate: delegates work in the same conversation.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import logging
import mimetypes
import re
from pathlib import PurePosixPath
from typing import Any

from PIL import Image, UnidentifiedImageError
from pydantic_ai import BinaryContent
from pydantic_ai.messages import ModelMessage, ModelRequest, ToolReturnPart, UserPromptPart
from sqlalchemy.orm import defer
from sqlmodel import select

from . import db
from .config import settings
from .models import Attachment, Message

log = logging.getLogger("agent_hq.attachments")

IMAGE_FORMATS = {"PNG": "image/png", "JPEG": "image/jpeg", "GIF": "image/gif",
                 "WEBP": "image/webp", "BMP": "image/bmp"}
# The longest side an image is sent to a model at (bigger costs tokens, adds little).
MODEL_IMAGE_SIDE = 1568
PREVIEW_CHARS = 1200
READ_CHARS = 8000
MAX_READ_CHARS = 30000

def rules(files_here: bool, workbench: bool, desktop: bool, can_see: bool = False,
          can_watch: bool = False) -> str:
    """What the agent is told about files, for the tools it actually has."""
    lines = ["Files:"]
    if files_here:
        lines += [
            "- Files the user attached are listed with your task, each with an ID like att_ab12cd34ef56.",
            "  Read documents and text with `read_attachment` (in pages; follow next_offset). Ask about",
            "  images with `look_at_attachment`. Never guess at a file's contents you haven't read.",
            "- When you delegate work that needs a file, pass its ID: delegate(..., attachment_ids=[...]).",
        ]
        if workbench:
            lines.append("- To work on a file with code, copy it to your workbench with `attachment_to_workbench`.")
        if desktop:
            lines += [
                "- To upload a file to a website, first copy it to your desktop with `attachment_to_desktop`;",
                "  it returns the file's path there. Then click the page's upload button or file field and,",
                "  when a file chooser is waiting, call `browser_file_upload` with that path (no dialog to",
                "  click through). Without browser tools, type the path into the file dialog (ctrl+l, the",
                "  path, Return).",
            ]
    if can_see and (workbench or desktop):
        lines.append("- To see a picture or PDF page you made or downloaded, use `look_at_file`. Anything judged by how "
                     "it looks has to be looked at: a file that exists, or the right colours in it, isn't that.")
    if can_watch and (files_here or workbench or desktop):
        lines.append("- To watch a video or animation (attached, or on your workbench or desktop), use `watch_video`. "
                     "You get no sound. For something that moves, one picture of it doesn't show that it works.")
    send = ["`create_file` for text you write (Markdown, CSV, JSON, code)"]
    if workbench:
        send.append("`send_from_workbench` for a file on your workbench")
    if desktop:
        send.append("`send_from_desktop` for a file on your desktop (e.g. one the browser downloaded; "
                    "`list_desktop_files` shows the newest)")
    lines += ["- To give the user a file, use " + "; or ".join(send) + ".",
              "  It appears with your reply; say what it is, but don't paste its whole content into the",
              "  reply as well. Don't link to files by path (sandbox:/..., file:/..., /work/...): the",
              "  user can't open those links, only files you send."]
    return "\n".join(lines)


class AttachmentError(ValueError):
    """A file that can't be stored (too big, empty, ...). The message is user-facing."""


# --------------------------------------------------------------------------- storing


def _safe_name(name: str) -> str:
    name = PurePosixPath((name or "file").replace("\\", "/")).name.strip() or "file"
    name = re.sub(r"[\x00-\x1f\x7f/]", "_", name)
    return name[:200]


def _image_info(data: bytes) -> tuple[str, int, int] | None:
    """(mime, width, height) when the bytes are an image we can show and send to models."""
    try:
        with Image.open(io.BytesIO(data)) as im:
            if im.format not in IMAGE_FORMATS:
                return None
            return IMAGE_FORMATS[im.format], im.size[0], im.size[1]
    except (UnidentifiedImageError, OSError, ValueError):
        return None


def _video_info(name: str, data: bytes, mime: str | None = None):
    """video.Info when the file is a video: going by its name or type first, so no other
    upload is opened as one."""
    if not any((t or "").startswith("video/") for t in (mimetypes.guess_type(name)[0], mime)):
        return None
    from . import video

    return video.info(data)


def _extract(name: str, data: bytes) -> tuple[str | None, str, str]:
    """(text, error, kind) for a non-image file."""
    from .knowledge import CONVERT_EXT, TEXT_EXT, to_markdown

    ext = PurePosixPath(name.lower()).suffix
    code_like = ext in {".py", ".js", ".ts", ".sh", ".ps1", ".sql", ".xml", ".ini", ".toml",
                        ".conf", ".cfg", ".env", ".html", ".htm", ".css", ".yaml", ".yml"}
    if ext in CONVERT_EXT:
        try:
            return to_markdown(name, data), "", "document"
        except Exception as e:  # a damaged PDF must not stop the upload
            log.info("attachment %s: no text (%s)", name, e)
            return None, f"couldn't read the text: {e}"[:300], "document"
    if ext in TEXT_EXT or code_like or not ext or _looks_like_text(data):
        if b"\x00" in data[:4096]:
            return None, "binary file", "file"
        for enc in ("utf-8", "utf-16", "latin-1"):
            try:
                return data.decode(enc), "", "text"
            except UnicodeDecodeError:
                continue
    return None, "no text to read in this kind of file", "file"


def _looks_like_text(data: bytes) -> bool:
    head = data[:4096]
    if not head or b"\x00" in head:
        return False
    try:
        head.decode("utf-8")
        return True
    except UnicodeDecodeError:
        return False


def store(thread_id: str, name: str, data: bytes, *, source: str = "user",
          agent_id: str | None = None, job_id: str | None = None,
          message_id: str | None = None, mime: str | None = None, path: str = "",
          launch: dict | None = None, bundle: list | None = None) -> Attachment:
    """Validate, extract text and save one file. Raises AttachmentError."""
    from . import video

    if not data:
        raise AttachmentError(f"{name or 'file'} is empty")
    if len(data) > settings.attachment_max_bytes:
        raise AttachmentError(f"{name} is larger than {settings.attachment_max_bytes // (1024 * 1024)} MB")
    name = _safe_name(name)
    img = _image_info(data)
    film = None if img else _video_info(name, data, mime)
    if img:
        mime, width, height = img
        text, error, kind = None, "", "image"
    elif film:
        mime = mimetypes.guess_type(name)[0] or mime
        width, height = film.width, film.height
        text, kind = None, "video"
        error = f"a video, {video.clock(film.seconds)} long" if film.seconds else "a video"
    else:
        width = height = 0
        text, error, kind = _extract(name, data)
        guessed = mimetypes.guess_type(name)[0]
        mime = mime if mime and mime != "application/octet-stream" else guessed
        if not mime or mime.startswith("image/"):  # an "image" PIL can't open (SVG, HEIC)
            mime = guessed if guessed and not guessed.startswith("image/") else "application/octet-stream"
            if kind == "text":
                mime = "text/plain"
    row = Attachment(thread_id=thread_id, message_id=message_id, source=source, agent_id=agent_id,
                     job_id=job_id, name=name, mime=mime, kind=kind, size=len(data),
                     sha256=hashlib.sha256(data).hexdigest(), width=width, height=height,
                     data=data, text=text, text_error=error, path=path, launch=launch, bundle=bundle)
    with db.session() as s:
        s.add(row)
        s.commit()
        s.refresh(row)
    return row


# --------------------------------------------------------------------------- reading


def ref(att_id: str) -> str:
    return f"att_{att_id}"


def unref(value: str) -> str:
    v = (value or "").strip().strip("`'\"")
    return v[4:] if v.startswith("att_") else v


def get(att_id: str) -> Attachment | None:
    with db.session() as s:
        return s.get(Attachment, unref(att_id))


def in_thread(thread_id: str, ids: list[str]) -> list[Attachment]:
    """The given files, if all of them belong to this conversation (else AttachmentError)."""
    out = []
    for i in dict.fromkeys(unref(x) for x in ids or []):
        a = get(i)
        if a is None or a.thread_id != thread_id:
            raise AttachmentError(f"{ref(i)} is not a file in this conversation")
        out.append(a)
    return out


def for_thread(thread_id: str) -> list[Attachment]:
    """Every file in the conversation, without its bytes: get() one to read it."""
    with db.session() as s:
        # A conversation may hold hundreds of megabytes of video.
        return list(s.exec(select(Attachment).options(defer(Attachment.data)).where(Attachment.thread_id == thread_id)
                           .order_by(Attachment.created_at)).all())


def has_any(thread_id: str) -> bool:
    with db.session() as s:
        return s.exec(select(Attachment.id).where(Attachment.thread_id == thread_id)).first() is not None


def summary(a: Attachment) -> dict[str, Any]:
    """What the UI and message metadata carry (never the bytes)."""
    return {"id": a.id, "ref": ref(a.id), "name": a.name, "mime": a.mime, "kind": a.kind,
            "size": a.size, "width": a.width, "height": a.height, "source": a.source,
            "agent_id": a.agent_id, "has_text": a.text is not None, "launch": a.launch,
            "readme": a.readme,
            "contents": [m["inside"] for m in a.bundle] if a.bundle else None,
            "message_id": a.message_id, "created_at": a.created_at.isoformat() if a.created_at else None}


def human_size(n: int) -> str:
    for unit in ("bytes", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n} {unit}" if unit == "bytes" else f"{n:.1f} {unit}"
        n /= 1024
    return str(n)


def manifest(atts: list[Attachment], *, preview: bool = True, sees_images: bool = False,
             heading: str = "Attached files") -> str:
    """The block added to a turn or task that tells the agent what it was given."""
    if not atts:
        return ""
    lines = [f"[{heading}]"]
    for a in atts:
        desc = f"- {ref(a.id)}: {a.name} ({a.kind}, {human_size(a.size)}"
        if a.kind == "image":
            desc += f", {a.width}x{a.height}"
        if a.kind == "video":
            desc += f", {a.width}x{a.height}" + a.text_error.removeprefix("a video")
        desc += ")"
        if a.kind == "video":
            desc += " (ask about it with watch_video; without that tool you can't see it, so say so)"
        elif a.kind == "image":
            desc += (" (shown to you with this message)" if sees_images
                     else " (ask about it with look_at_attachment)")
        elif a.text is not None:
            words = len(a.text.split())
            desc += f", {words} words of text"
            if preview and a.text.strip():
                head = a.text.strip()[:PREVIEW_CHARS]
                more = len(a.text.strip()) > PREVIEW_CHARS
                desc += ". Starts:\n    " + head.replace("\n", "\n    ") + (" …" if more else "")
        elif a.text_error:
            desc += f" ({a.text_error})"
        lines.append(desc)
    return "\n".join(lines)


def read_text(a: Attachment, offset: int = 0, max_chars: int = READ_CHARS) -> dict[str, Any]:
    if a.kind == "image":
        return {"error": f"{a.name} is an image; ask about it with look_at_attachment."}
    if a.kind == "video":
        return {"error": f"{a.name} is a video; ask about it with watch_video. If you don't have that tool, tell the user "
                "that none of your models takes video."}
    if a.text is None:
        return {"error": f"{a.name} has no readable text ({a.text_error or 'binary file'}). "
                "Copy it to your workbench with attachment_to_workbench to work on it with code."}
    max_chars = max(500, min(int(max_chars or READ_CHARS), MAX_READ_CHARS))
    offset = max(0, int(offset or 0))
    chunk = a.text[offset:offset + max_chars]
    end = offset + len(chunk)
    out = {"attachment": ref(a.id), "name": a.name, "offset": offset, "total_chars": len(a.text),
           "text": chunk}
    if end < len(a.text):
        out["next_offset"] = end
    return out


def model_image(a: Attachment) -> BinaryContent:
    """An image ready for a model: at most MODEL_IMAGE_SIDE px, PNG or JPEG."""
    with Image.open(io.BytesIO(a.data)) as im:
        im.seek(0)
        frame = im.convert("RGBA") if im.mode in ("RGBA", "LA", "P") else im.convert("RGB")
        frame.thumbnail((MODEL_IMAGE_SIDE, MODEL_IMAGE_SIDE))
        buf = io.BytesIO()
        if frame.mode == "RGBA":
            frame.save(buf, format="PNG")
            media = "image/png"
        else:
            frame.save(buf, format="JPEG", quality=88)
            media = "image/jpeg"
    return BinaryContent(data=buf.getvalue(), media_type=media, identifier=ref(a.id))


def picture(name: str, data: bytes, page: int = 1) -> Attachment:
    """A file that isn't in the conversation, as an image to look at (a PDF: one page of it)."""
    if data[:5] == b"%PDF-":
        import pypdfium2 as pdfium

        pdf = pdfium.PdfDocument(data)
        try:
            if not 1 <= page <= len(pdf):
                raise AttachmentError(f"{name} has {len(pdf)} pages")
            buf = io.BytesIO()
            pdf[page - 1].render(scale=1.6).to_pil().convert("RGB").save(buf, format="PNG")
            data = buf.getvalue()
        finally:
            pdf.close()
    try:
        with Image.open(io.BytesIO(data)) as im:
            im.verify()
    except Exception:
        if _video_info(name, data):
            raise AttachmentError(f"{name} is a video: watch it with watch_video, if you have that tool.") from None
        raise AttachmentError(f"{name} isn't a picture or a PDF. Turn it into a PNG first (a web page, chart, "
                              "document or drawing can be rendered to one), then look at that.") from None
    return Attachment(name=name, data=data, thread_id="")


def image_png(a: Attachment) -> bytes:
    bc = model_image(a)
    if bc.media_type == "image/png":
        return bc.data
    with Image.open(io.BytesIO(bc.data)) as im:
        buf = io.BytesIO()
        im.save(buf, format="PNG")
        return buf.getvalue()


# --------------------------------------------------------------------------- linking


def link(ids: list[str], message_id: str) -> list[dict[str, Any]]:
    """Attach files to a message; returns their summaries for the message's metadata."""
    out = []
    with db.session() as s:
        for i in ids:
            a = s.get(Attachment, unref(i))
            if a is None:
                continue
            a.message_id = message_id
            s.add(a)
            out.append(a)
        s.commit()
        for a in out:
            s.refresh(a)
    return [summary(a) for a in out]


ARCHIVES = (".tar.gz", ".tgz", ".tar.bz2", ".tar.xz", ".tar", ".zip", ".7z")


def _stem(name: str) -> tuple[str, bool]:
    """(name without its archive extension, whether it's an archive)."""
    low = name.lower()
    for ext in ARCHIVES:
        if low.endswith(ext):
            return low[: -len(ext)], True
    return low, False


def made_by_job(job_id: str | None) -> list[Attachment]:
    """Files an agent made during this job that aren't on a message yet."""
    if not job_id:
        return []
    with db.session() as s:
        return list(s.exec(select(Attachment).where(Attachment.job_id == job_id,
                                                    Attachment.message_id == None)  # noqa: E711
                           .order_by(Attachment.created_at)).all())


async def link_outputs(runtime, job_id: str | None, message_id: str | None) -> list[dict[str, Any]]:
    """Put the files a job made on a message (its reply, or its delegation card)."""
    made = made_by_job(job_id)
    if not made or not message_id:
        return []
    from . import readme_check

    await asyncio.to_thread(readme_check.mark, made[0].thread_id, job_id)
    with db.session() as s:
        m = s.get(Message, message_id)
        have = list((m.meta or {}).get("attachments") or []) if m else []
    added = link([a.id for a in made], message_id)
    await runtime.update_message(message_id, attachments=have + added)
    return added


# --------------------------------------------------------------------------- history


def strip_images(messages: list[ModelMessage]) -> list[ModelMessage]:
    """Replace images in user prompts and tool returns with a short placeholder.

    The model saw them in this run; later turns get the placeholder and can look again.
    """
    def swap(content):
        if isinstance(content, BinaryContent) and content.is_image:
            name = content.identifier or "image"
            return f"[image {name} was shown here; call look_at_attachment to look again]"
        return content

    for m in messages:
        if not isinstance(m, ModelRequest):
            continue
        for p in m.parts:
            if isinstance(p, UserPromptPart) and not isinstance(p.content, str):
                p.content = [swap(c) for c in p.content]
            elif isinstance(p, ToolReturnPart) and isinstance(p.content, (list, BinaryContent)):
                p.content = ([swap(c) for c in p.content] if isinstance(p.content, list)
                             else swap(p.content))
    return messages


# --------------------------------------------------------------------------- workbench


_has_transfer: dict[str, bool] = {}


async def workbench_server(agent) -> Any:
    """The agent's workbench (a tool server offering ahq_put_file), or None."""
    return await _transfer_server(agent, desktop=False)


async def desktop_server(agent) -> Any:
    """The agent's desktop server that can take and give files, or None."""
    return await _transfer_server(agent, desktop=True)


async def _transfer_server(agent, *, desktop: bool) -> Any:
    from .runtime import agent_tool_servers, mcp_toolset

    for srv in agent_tool_servers(agent):
        if bool(srv.desktop) != desktop:
            continue
        if srv.id not in _has_transfer:
            try:
                ts = mcp_toolset(srv)
                async with ts:
                    names = {t.name for t in await ts.client.list_tools()}
                _has_transfer[srv.id] = "ahq_put_file" in names
            except Exception:
                continue  # unreachable right now; check again next time
        if _has_transfer[srv.id]:
            return srv
    return None


async def _call(srv, tool: str, args: dict, chat: str | None = None) -> dict:
    from .runtime import mcp_toolset

    ts = mcp_toolset(srv, chat)
    async with ts:
        result = await ts.client.call_tool(tool, args)
    if getattr(result, "isError", False) or getattr(result, "is_error", False):
        text = " ".join(getattr(p, "text", "") for p in result.content).strip()
        raise RuntimeError(text or f"{tool} failed")
    text = " ".join(getattr(p, "text", "") for p in result.content).strip()
    return json.loads(text) if text else {}


async def read_workbench_text(srv, path: str, chat: str | None = None) -> str:
    """A text file from a workbench, as its read_file tool gives it (that chat's folder,
    when chat is given)."""
    from .runtime import mcp_toolset

    ts = mcp_toolset(srv, chat)
    async with ts:
        result = await ts.client.call_tool("read_file", {"path": path}, raise_on_error=False)
    text = " ".join(getattr(p, "text", "") for p in result.content).strip()
    if getattr(result, "isError", False) or getattr(result, "is_error", False):
        raise RuntimeError(text or "read_file failed")
    return text


async def to_workbench(srv, a: Attachment, path: str, chat: str | None = None) -> dict:
    """Copy an attachment into the workbench: into that chat's folder when chat is given."""
    return await _call(srv, "ahq_put_file", {"path": path,
                                             "data_b64": base64.b64encode(a.data).decode()}, chat)


async def to_desktop(srv, a: Attachment) -> dict:
    return await _call(srv, "ahq_put_file", {"name": a.name,
                                             "data_b64": base64.b64encode(a.data).decode()})


async def list_desktop(srv, folder: str = "") -> list[dict]:
    return await _call(srv, "ahq_list_files", {"folder": folder})


async def fetch_file(srv, path: str, chat: str | None = None) -> tuple[str, bytes]:
    """A file from a workbench (that chat's folder, when chat is given) or desktop: (name, bytes)."""
    r = await _call(srv, "ahq_get_file", {"path": path, "max_bytes": settings.attachment_max_bytes}, chat)
    if r.get("error"):
        raise AttachmentError(r["error"])
    return r.get("name") or PurePosixPath(path).name, base64.b64decode(r["data_b64"])
