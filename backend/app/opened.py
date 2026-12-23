"""The web pages an agent opened, kept by Agent HQ itself.

Agents are told to list every page their findings rest on (WorkResult.sources), but a model
can forget. Seen 2026-12-17: a delegate reported attacks on utilities as "HNGN Dec 9 2026"
without the URL, its three steps had answered in plain text with no sources at all, and the
lead left the finding out of its reply. So each page that opens is recorded as its tool call
returns, whatever the agent or the model, and used in two places:

* A delegated result gets the pages it doesn't list, marked as what they are (unlisted), so
  the agent that asked for the work can match them to what it was told.
* Every answer in a chat gets the list of pages opened for it (for_answer), shown under it:
  the agent's own and those of everyone who worked on it, each with whether the answer links
  it. An agent that does all its work by itself, in one run, gets that too.

Only pages read for real count: an error, a refusal or an empty page doesn't, nor do search
results and pages on your own network opened in a desktop's browser (an app, not a source).
"""

from __future__ import annotations

import contextlib
import ipaddress
import json
import re
from typing import Any
from urllib.parse import urlsplit

from sqlmodel import col, select

from . import db, redact
from .models import AgentDef, Job

# What a source says when the agent opened the page but didn't list it.
NOT_LISTED = "opened, but not listed by the agent"
MAX = 30  # added to one result
MAX_SHOWN = 100  # kept for one job, and under one answer

# Tools that read one web page given its `url`: the web reader's fetch_page, and the names
# other tool servers use for the same thing (the official fetch server, Firecrawl, ...).
_READER = re.compile(r"(?:^|[_\-./])(?:(?:web_?)?(?:fetch|scrape|visit|browse)(?:_(?:page|url|webpage|website|html|"
                     r"markdown|content|txt|text))?|(?:read|open|get|extract)_(?:page|url|webpage|website))$", re.I)
_BROWSER = re.compile(r"(?:^|_)browser_(?:navigate|tabs|click)$")
_FAILED = re.compile(r"\s*(?:<error>|error\b|failed\b|refused\b|not allowed\b|unable to\b|http error\b)", re.I)
_LINK = re.compile(r"https?://[^\s<>\"'`\]|]+", re.I)

_BLOCKED = re.compile(r"access denied|just a moment|attention required|are you a robot|"
                      r"page not found|\b(403|404|429|50[0-4])\b", re.I)
_PAGE_URL = re.compile(r"^\s*-?\s*Page URL:\s*(\S+)", re.M)
_PAGE_TITLE = re.compile(r"^\s*-?\s*Page Title:[ \t]*(.*)$", re.M)


# A page that came back as a notice, or as its own scripts: nothing was read. Agent HQ's web
# reader says so itself; other servers' readers may not. A notice is short: an article about
# JavaScript isn't one.
_NOTICE = re.compile(r"javascript (?:is |has been )?(?:disabled|required|not enabled)|(?:enable|turn on|requires?) "
                     r"javascript|not a robot|you(?:'|’)?re (?:a )?human|you are (?:a )?human|checking your browser|"
                     r"just a moment|access denied|unusual traffic|captcha", re.I)
_CODE = re.compile(r"[{};]|=>|function\s*\(|\bvar \b|\bwindow\.|&&|\|\|")


def unreadable(text: str) -> bool:
    """Whether a page's text is only a notice to a browser, or script code, not something read."""
    text = text.strip()
    if len(text) < 700 and _NOTICE.search(text):
        return True
    start = text[:3000]
    return "function" in start and len(start) > 300 and len(_CODE.findall(start)) > len(start) / 40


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
        return _text(value.get("text") or value.get("content") or value.get("markdown") or "")
    return str(getattr(value, "text", "") or "")


def from_call(tool: str, args: dict | None, result: Any) -> dict | None:
    """The page a tool call opened, as a source, or None."""
    result = getattr(result, "return_value", result)
    asked = str((args or {}).get("url") or "").strip()
    if _READER.search(tool) and (asked or isinstance(result, dict)):
        if isinstance(result, str):
            with contextlib.suppress(ValueError):
                result = json.loads(result)
        about = result if isinstance(result, dict) else {}
        text = _text(result)
        if about.get("error") or "error" in about and not text or not text.strip() or _FAILED.match(text) \
                or unreadable(text):
            return None
        url, title = str(about.get("url") or asked), str(about.get("title") or "")
        date = str(about.get("published") or "")
    elif _BROWSER.search(tool):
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


# --------------------------------------------------------------------------- under an answer


def links(text: str) -> set[str]:
    """The pages a text links or names by URL, as keys."""
    out = set()
    for url in _LINK.findall(text or ""):
        while url and (url[-1] in ".,;:!?*_" or (url[-1] == ")" and url.count(")") > url.count("("))):
            url = url[:-1]
        out.add(key(url))
    return out


def keep(job_id: str | None, pages: list[dict], collected: set[str] | None = None) -> None:
    """Save what a job's agent opened with the job. `collected`: jobs from earlier whose
    results it asked for."""
    if not job_id or not (pages or collected):
        return
    with db.session() as s:
        job = s.get(Job, job_id)
        if job is None:
            return
        have = list((job.meta or {}).get("opened") or [])  # from an attempt before this one
        for p in pages:
            add(have, p)
        job.meta = {**(job.meta or {}), "opened": have[:MAX_SHOWN],
                    **({"collected": sorted(collected)} if collected else {})}
        s.add(job)
        s.commit()


def for_answer(job_id: str, answer: str) -> list[dict]:
    """The pages opened for an answer: by the agent that gives it, then by every agent whose
    work went into it. `by` names one that isn't the answering agent; `linked`: the answer
    links the page."""
    pages: list[dict] = []
    with db.session() as s:
        first = s.get(Job, job_id)
        if first is None:
            return []
        seen: set[str] = set()
        ask = [first]
        while ask:
            job = ask.pop(0)
            if job.id in seen:
                continue
            seen.add(job.id)
            by = None
            if job.assignee_agent_id != first.assignee_agent_id:
                who = s.get(AgentDef, job.assignee_agent_id)
                by = who.name if who else None
            for p in (job.meta or {}).get("opened") or []:
                add(pages, {**p, **({"by": by} if by else {})})
            meta = job.meta or {}
            # What it handed out, what it's reporting on, and what it waited for after all.
            more = [x for x in [meta.get("report_for"), *(meta.get("collected") or [])] if x]
            ask += s.exec(select(Job).where((Job.parent_job_id == job.id) | col(Job.id).in_(more))
                          .order_by(Job.created_at)).all()
    linked = links(answer)
    return [{"url": p["url"], "title": p.get("title", ""), "date": p.get("date_shown", ""),
             **({"by": p["by"]} if p.get("by") else {}),
             "linked": key(p["url"]) in linked or bool(p.get("asked")) and key(p["asked"]) in linked}
            for p in pages[:MAX_SHOWN]]
