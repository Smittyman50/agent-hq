"""The web pages an agent opened, kept by Agent HQ itself.

Agents are told to list every page their findings rest on (WorkResult.sources), but a model
can forget. Seen 2026-12-17: a delegate reported attacks on utilities as "HNGN Dec 9 2026"
without the URL, its three steps had answered in plain text with no sources at all, and the
lead left the finding out of its reply. So each page that opens is recorded as its tool call
returns, and the ones a result doesn't list are added to it, marked as what they are.

Only pages read for real count: an error, a refusal or an empty page doesn't, nor do search
results and pages on your own network opened in a desktop's browser (an app, not a source).
"""

from __future__ import annotations

import ipaddress
import json
import re
from typing import Any
from urllib.parse import urlsplit

from . import redact

# What a source says when the agent opened the page but didn't list it.
NOT_LISTED = "opened, but not listed by the agent"
MAX = 30  # added to one result

_BLOCKED = re.compile(r"access denied|just a moment|attention required|are you a robot|"
                      r"page not found|\b(403|404|429|50[0-4])\b", re.I)
_PAGE_URL = re.compile(r"^\s*-?\s*Page URL:\s*(\S+)", re.M)
_PAGE_TITLE = re.compile(r"^\s*-?\s*Page Title:[ \t]*(.*)$", re.M)


def key(url: str) -> str:
    """One page, however its address was written: no scheme, www, fragment or last slash."""
    u = re.sub(r"^https?://(www\.)?", "", (url or "").strip(), flags=re.I)
    return u.split("#", 1)[0].rstrip("/").lower()


def _public(url: str) -> bool:
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
    except ValueError:
        return False
    if parts.scheme not in ("http", "https") or parts.username or "." not in host:
        return False
    try:
        return ipaddress.ip_address(host).is_global
    except ValueError:
        return not host.endswith((".arpa", ".local", ".lan", ".internal", ".home", ".localhost", ".test"))


def _text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, (list, tuple)):
        return "\n".join(_text(x) for x in value)
    if isinstance(value, dict):
        return _text(value.get("text") or value.get("content") or "")
    return str(getattr(value, "text", "") or "")


def from_call(tool: str, args: dict | None, result: Any) -> dict | None:
    """The page a tool call opened, as a source, or None."""
    result = getattr(result, "return_value", result)
    asked = str((args or {}).get("url") or "").strip()
    if tool.endswith("fetch_page"):
        if isinstance(result, str):
            try:
                result = json.loads(result)
            except ValueError:
                return None
        if not isinstance(result, dict) or result.get("error") or not str(result.get("text") or "").strip():
            return None
        url, title = str(result.get("url") or asked), str(result.get("title") or "")
        date = str(result.get("published") or "")
    elif tool.endswith(("browser_navigate", "browser_tabs")) and asked:
        text = _text(result)
        found, named = _PAGE_URL.search(text), _PAGE_TITLE.search(text)
        url = found.group(1) if found else asked
        title, date = (named.group(1).strip() if named else ""), ""
        if not title or _BLOCKED.search(title) or urlsplit(url).path.rstrip("/").endswith("/search"):
            return None
    else:
        return None
    # An address with a secret in it isn't passed around.
    if not _public(url) or redact.text(url) != url:
        return None
    return {"url": url, "title": redact.text(title)[:200], "date_shown": date[:40],
            **({"asked": asked} if asked and key(asked) != key(url) else {})}


def add(into: list[dict], page: dict | None) -> None:
    """One entry per page, in the order they were first opened."""
    if page and all(key(p["url"]) != key(page["url"]) for p in into):
        into.append(page)


def unlisted(pages: list[dict], sources: list[dict]) -> list[dict]:
    """The pages nobody listed, as sources that say so."""
    have = {key(s.get("url") or "") for s in sources}
    left = [p for p in pages if key(p["url"]) not in have and key(p.get("asked") or p["url"]) not in have]
    return [{"url": p["url"], "title": p.get("title", ""), "date_shown": p.get("date_shown", ""),
             "supports": NOT_LISTED} for p in left[:MAX]]
