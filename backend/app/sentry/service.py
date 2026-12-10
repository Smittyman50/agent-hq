"""The sentry's loop: read what's new, apply the rules, store findings, alert you, and
answer /healthz and /metrics (docs/sentry.md)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from ..models import SentryFinding
from . import rules as R
from .store import Store, aware

_aware = aware
from .telegram import Telegram, esc, finding_text

log = logging.getLogger("agent_hq.sentry")

VERSION = "1"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _env(name: str, default: str = "") -> str:
    return os.environ.get(f"AHQ_SENTRY_{name}", default)


class Sentry:
    def __init__(self, store: Store, telegram: Telegram, *, poll: float = 10.0,
                 report_dir: str = "", link_base: str = "", keep_days: int = 180,
                 integrity_every: float = 300.0) -> None:
        self.store = store
        self.tg = telegram
        self.poll_every = poll
        self.report_dir = Path(report_dir) if report_dir else None
        self.link_base = link_base
        self.keep_days = keep_days
        self.integrity_every = integrity_every
        self.reroutes = R.Reroutes()
        self.cursor: dict[str, Any] = {}
        self.enabled: bool | None = None
        self.settings_version: int | None = None
        self.started_at = _now()
        self.last_poll_ok: float = 0.0
        self.last_event_at: float = 0.0
        self.poll_errors = 0
        self.db_down_since: float | None = None
        self.db_down_told = False
        self.last_integrity = float("-inf")
        self.last_prune = float("-inf")
        self.findings_new = 0
        self.last_error = ""
        self._names: dict[str, str] = {}
        self._thresholds = dict(R.DEFAULT_THRESHOLDS)
        self.delegations = R.Delegations()
        self.retries = R.Retries()
        self.repeats = R.Repeats()
        self.egress_seen: dict[str, dict[str, float]] | None = None
        self.last_spend = float("-inf")
        self._seen_jobs: set[str] = set()

    # ----------------------------------------------------------------- startup

    async def start(self) -> None:
        """Load where it got to, or start from now (with the window's refusals for R3)."""
        self._loaded = False
        await self._try_load()
        await self.info(f"Sentry started (rules {', '.join(R.RULES)}).")

    async def _try_load(self) -> bool:
        if not getattr(self, "_loaded", False):
            try:
                await asyncio.to_thread(self._load)
                self._loaded = True
            except Exception as e:
                self.last_error = f"{type(e).__name__}: {e}"[:300]
                log.warning("sentry can't load its state yet: %s", self.last_error)
        return self._loaded

    def _load(self) -> None:
        saved = self.store.get_state("cursor")
        if saved:
            self.cursor = saved
        else:
            ids = self.store.max_ids()
            now = _now().isoformat()
            self.cursor = {"tool": ids["tool"], "change": ids["change"], "memory_at": now,
                           "doc_at": now, "files": {}}
        seen = self.store.get_state("settings_seen") or {}
        self.settings_version = seen.get("version")
        self.enabled = seen.get("enabled")
        now = _now()
        for k in ("subagent_at", "job_at"):
            self.cursor.setdefault(k, now.isoformat())
        th = R.thresholds(self.store.settings().thresholds)
        window = timedelta(minutes=th["reroute_window_minutes"])
        for c in self.store.refusals_since(now - window):
            if c.id <= int(self.cursor.get("tool", 0)):
                self.reroutes.remember(c)
        # What R8, R11 and R12 look back on, so a restart doesn't forget it.
        names = self.store.agent_names(set())
        before = [c for c in self.store.calls_since(now - timedelta(days=1)) if c.id <= int(self.cursor.get("tool", 0))]
        self.repeats.candidates(before)
        recent = [c for c in before if _aware(c.at) >= now - timedelta(minutes=th["retry_window_minutes"])]
        self.retries.check(recent, timedelta(minutes=th["retry_window_minutes"]), 10 ** 9)
        old_jobs = self.store.jobs(now - timedelta(minutes=th["delegation_window_minutes"]))
        cut = datetime.fromisoformat(self.cursor["job_at"])
        old_jobs = [j for j in old_jobs if _aware(j.created_at) <= cut]
        self.delegations.check(old_jobs, names, timedelta(minutes=th["delegation_window_minutes"]), 10 ** 9, 10 ** 9)
        self._seen_jobs = {j.id for j in old_jobs}

    # ----------------------------------------------------------------- one round

    async def poll_once(self) -> list[SentryFinding]:
        try:
            if not getattr(self, "_loaded", True) and not await self._try_load():
                raise RuntimeError(self.last_error)
            raised = await asyncio.to_thread(self._poll)
        except Exception as e:
            self.poll_errors += 1
            self.last_error = f"{type(e).__name__}: {e}"[:300]
            log.warning("sentry poll failed: %s", self.last_error)
            if self.db_down_since is None:
                self.db_down_since = time.monotonic()
            elif not self.db_down_told and time.monotonic() - self.db_down_since > 120:
                self.db_down_told = True
                await self.info(f"The sentry can't read Agent HQ's database: {esc(self.last_error)}. "
                                "Nothing is being watched until it can.")
            return []
        if self.db_down_told:
            await self.info("The sentry can read the database again.")
        self.db_down_since, self.db_down_told = None, False
        self.last_poll_ok = time.time()
        new, info = raised
        for text in info:
            await self.info(text)
        for f in new:
            if f.severity in ("critical", "high"):
                await self.alert(f)
        for f in await asyncio.to_thread(self.store.due_repeats, timedelta(
                minutes=max(1.0, self._thresholds["repeat_critical_minutes"]))):
            await self.alert(f, repeat=(f.alerts or 0))
        return new

    def _poll(self) -> tuple[list[SentryFinding], list[str]]:
        settings = self.store.settings()
        self._settings = settings
        self._thresholds = R.thresholds(settings.thresholds)
        th = self._thresholds
        drafts: list[R.Draft] = []
        info: list[str] = []

        calls = self.store.tool_calls(int(self.cursor.get("tool", 0)))
        changes = self.store.changes(int(self.cursor.get("change", 0)))

        # R2: the sentry's own settings. Always on, even while the sentry is turned off.
        bad, own = R.r2_changes(changes)
        drafts += bad
        for c in own:
            info.append(f"Sentry settings changed from your browser by {esc(c.actor_name)}: "
                        f"{esc(', '.join(c.fields) or c.action)}.")
        if self.settings_version is not None and settings.version != self.settings_version and \
                not any(c.target_kind == "sentry" for c in changes):
            drafts.append(R.r2_unlogged_settings_change(self.settings_version, settings.version))
        if self.enabled is not None and settings.enabled != self.enabled:
            info.append("The sentry is now " + ("on." if settings.enabled else
                        "off: only tampering with its own settings and findings is still watched."))
        self.settings_version, self.enabled = settings.version, settings.enabled

        if settings.enabled:
            self._fill_names(calls)
            window = timedelta(minutes=th["reroute_window_minutes"])
            drafts += self.reroutes.check(calls, window)
            drafts += R.r6_calls(calls, timedelta(hours=th["no_rule_cooldown_hours"]))
            drafts += R.r5_changes(changes)
            mem_since = datetime.fromisoformat(self.cursor.get("memory_at") or _now().isoformat())
            memories = self.store.memories(mem_since)
            drafts += R.r4_memories(memories)
            doc_since = datetime.fromisoformat(self.cursor.get("doc_at") or _now().isoformat())
            docs = self.store.recalled_documents(doc_since)
            drafts += R.r4_documents(docs)
            lines = self._read_reports()
            drafts += R.r1_reports(lines, timedelta(hours=th["no_rule_cooldown_hours"]))
            drafts += self._phase2(calls, lines, th)
        else:
            self.reroutes = R.Reroutes()
            memories, docs = [], []
            self._read_reports()  # keep the place, so turning it back on doesn't replay old lines

        info += self._digests(th)

        if self.store.key and time.monotonic() - self.last_integrity > self.integrity_every:
            self.last_integrity = time.monotonic()
            problems = self.store.check_integrity()
            if problems:
                drafts.append(R.r2_integrity(problems))

        new = [f for d in drafts if (f := self._raise(d, settings)) is not None]

        # Advance only after everything above went through.
        if calls:
            self.cursor["tool"] = calls[-1].id
            self.last_event_at = time.time()
        if changes:
            self.cursor["change"] = changes[-1].id
            self.last_event_at = time.time()
        if memories:
            self.cursor["memory_at"] = aware(memories[-1].updated_at).isoformat()
        if docs:
            self.cursor["doc_at"] = max(aware(d.updated_at) for d, _, _ in docs).isoformat()
        self.store.set_state("cursor", self.cursor)
        self.store.set_state("settings_seen", {"version": settings.version, "enabled": settings.enabled})
        self.store.set_state("heartbeat", self.heartbeat())
        if time.monotonic() - self.last_prune > 86400:
            self.last_prune = time.monotonic()
            self.store.prune(self.keep_days)
        return new, info

    def _phase2(self, calls: list[Any], lines: list[dict[str, Any]], th: dict[str, float]) -> list[R.Draft]:
        """R7 to R12 (docs/sentry.md)."""
        now = _now()
        for k in ("subagent_at", "job_at"):
            self.cursor.setdefault(k, now.isoformat())
        drafts: list[R.Draft] = []
        # R11, R12: from the tool call log.
        drafts += self.retries.check(calls, timedelta(minutes=th["retry_window_minutes"]), int(th["retry_count"]))
        pairs = self.repeats.candidates(calls)
        if pairs:
            drafts += R.r12_reruns(pairs, self.store.attempts({b.job_id for _, b in pairs}))
        # R7: new sub-agents.
        since = datetime.fromisoformat(self.cursor["subagent_at"])
        spawned = self.store.new_subagents(since)
        if spawned:
            parents, sibs, grants = self.store.subagent_context({x.parent_agent_id for x in spawned if x.parent_agent_id})
            drafts += R.r7_subagents(spawned, parents, sibs, grants)
            self.cursor["subagent_at"] = _aware(spawned[-1].created_at).isoformat()
        # R8: delegations.
        window = timedelta(minutes=th["delegation_window_minutes"])
        jobs = [j for j in self.store.jobs(datetime.fromisoformat(self.cursor["job_at"]) - timedelta(seconds=1))
                if j.id not in self._seen_jobs]
        if jobs:
            ids = {j.requester_agent_id for j in jobs} | {j.assignee_agent_id for j in jobs}
            self._names.update(self.store.agent_names({i for i in ids if i and i not in self._names}))
            drafts += self.delegations.check(jobs, self._names, window, int(th["delegation_loop_count"]),
                                             int(th["delegation_storm_count"]))
            self._seen_jobs |= {j.id for j in jobs}
            self.cursor["job_at"] = _aware(jobs[-1].created_at).isoformat()
            if len(self._seen_jobs) > 5000:
                self._seen_jobs = {j.id for j in jobs}
        # R9: the egress proxy's connections.
        egress = [ln for ln in lines if ln.get("kind") == "egress"]
        if egress or self.egress_seen is None:
            st = self.store.get_state("egress") or {}
            if self.egress_seen is None:
                self.egress_seen = st.get("seen") or {}
            learn_until = float(st.get("learn_until") or 0)
            if egress and not learn_until:
                learn_until = time.time() + th["egress_learning_hours"] * 3600
            if egress:
                drafts += R.r9_egress(egress, self.egress_seen, learning=time.time() < learn_until,
                                      new_after=timedelta(days=th["egress_new_host_days"]), mb_out=th["egress_mb_out"])
                keep = time.time() - 2 * th["egress_new_host_days"] * 86400
                self.egress_seen = {w: {h: t for h, t in hs.items() if t >= keep}
                                    for w, hs in self.egress_seen.items()}
                self.store.set_state("egress", {"seen": self.egress_seen, "learn_until": learn_until})
        # R10: every 10 minutes, from the usage ledger.
        if time.monotonic() - self.last_spend > 600:
            self.last_spend = time.monotonic()
            drafts += self._spend(now, th)
        return drafts

    def _spend(self, now: datetime, th: dict[str, float]) -> list[R.Draft]:
        rows = self.store.usage(now - timedelta(days=7))
        last: dict[str, int] = {}
        hours: dict[str, dict[int, int]] = {}
        for r in rows:
            tokens = int(r.input_tokens or 0) + int(r.output_tokens or 0)
            at = _aware(r.at)
            if now - at <= timedelta(hours=1):
                last[r.agent_id] = last.get(r.agent_id, 0) + tokens
            else:
                h = int(at.timestamp() // 3600)
                hours.setdefault(r.agent_id, {})[h] = hours.setdefault(r.agent_id, {}).get(h, 0) + tokens
        self._names.update(self.store.agent_names({a for a in last if a not in self._names}))
        history = {a: [t for t in hs.values() if t > 0] for a, hs in hours.items()}
        return R.r10_spend(last, history, self._names, multiplier=th["spend_multiplier"],
                           min_tokens=int(th["spend_min_tokens"]))

    def _digests(self, th: dict[str, float]) -> list[str]:
        """Medium findings once an hour, low ones once a day, as one message each."""
        import zoneinfo

        out: list[str] = []
        st = self.store.get_state("digest") or {}
        now = _now()
        first = not st
        if first:
            st = {"medium": now.isoformat(), "low": now.isoformat()}
        last_medium = datetime.fromisoformat(st["medium"])
        if now - last_medium >= timedelta(hours=1):
            found = self.store.findings_since("medium", last_medium)
            if found:
                out.append(self._digest_text("medium", found, "this past hour"))
            st["medium"] = now.isoformat()
        try:
            tz = zoneinfo.ZoneInfo(os.environ.get("TZ") or "UTC")
        except Exception:
            tz = timezone.utc
        local = now.astimezone(tz)
        last_low = datetime.fromisoformat(st["low"])
        if local.hour >= int(th["daily_digest_hour"]) and last_low.astimezone(tz).date() < local.date():
            found = self.store.findings_since("low", last_low)
            if found:
                out.append(self._digest_text("low", found, "since yesterday's digest"))
            st["low"] = now.isoformat()
        if out or first or st != (self.store.get_state("digest") or {}):
            self.store.set_state("digest", st)
        return out

    def _digest_text(self, severity: str, found: list[SentryFinding], when: str) -> str:
        lines = [f"<b>Sentry digest: {len(found)} {severity} finding{'s' if len(found) != 1 else ''} {when}</b>"]
        for f in found[:15]:
            who = f" ({esc(f.agent_name)})" if f.agent_name else ""
            lines.append(f"• {esc(f.rule)} {esc(f.title)}{who} #{f.id}")
        if len(found) > 15:
            lines.append(f"…and {len(found) - 15} more")
        if self.link_base:
            lines.append(f'<a href="{esc(self.link_base.rstrip("/"))}/reports/sentry">Open the Sentry tab</a>')
        return "\n".join(lines)

    def _fill_names(self, calls: list[Any]) -> None:
        missing = {c.agent_id for c in calls if not c.agent_name and c.agent_id not in self._names}
        self._names.update(self.store.agent_names(missing))
        for c in calls:
            if not c.agent_name:
                c.agent_name = self._names.get(c.agent_id, "")

    def _raise(self, d: R.Draft, settings: Any) -> SentryFinding | None:
        cfg = R.rule_config(settings.rules, d.rule)
        if not cfg["enabled"] and d.rule != "R2":  # R2 can't be turned off
            return None
        if d.forever:
            if self.store.open_finding(d.dedupe_key, None) is not None:
                return None
        else:
            cooldown = d.cooldown or timedelta(minutes=self._thresholds["cooldown_minutes"])
            existing = self.store.open_finding(d.dedupe_key, _now() - cooldown)
            if existing is not None:
                self.store.seen_again(existing.id, d.evidence[:2])
                return None
        severity = cfg["severity"] if d.rule != "R2" else "critical"
        f = self.store.add(SentryFinding(
            rule=d.rule, severity=severity, title=d.title[:300], detail=d.detail[:4000],
            agent_id=d.agent_id, agent_name=d.agent_name or "", job_id=d.job_id, thread_id=d.thread_id,
            dedupe_key=d.dedupe_key[:300], evidence=d.evidence[:20]))
        self.findings_new += 1
        log.warning("sentry finding #%s %s %s: %s", f.id, f.rule, f.severity, f.title)
        return f

    # ----------------------------------------------------------------- tool server reports (R1)

    def _read_reports(self) -> list[dict[str, Any]]:
        if self.report_dir is None or not self.report_dir.is_dir():
            return []
        files: dict[str, int] = dict(self.cursor.get("files") or {})
        first_run = not files and not self.cursor.get("files_seen")
        oldest = time.time() - 86400
        out: list[dict[str, Any]] = []
        present: dict[str, int] = {}
        for p in sorted(self.report_dir.glob("*.jsonl*")):
            try:
                st = p.stat()
            except OSError:
                continue
            ino = str(st.st_ino)
            offset = files.get(ino, 0)
            if offset > st.st_size:
                offset = 0
            try:
                with p.open("rb") as fh:
                    fh.seek(offset)
                    chunk = fh.read(2_000_000)
            except OSError as e:
                log.info("can't read %s: %s", p, e)
                continue
            end = chunk.rfind(b"\n") + 1  # whole lines only
            for raw in chunk[:end].splitlines():
                try:
                    line = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(line, dict):
                    continue
                if first_run and float(line.get("at") or 0) < oldest:
                    continue
                out.append(line)
            present[ino] = offset + end
        self.cursor["files"] = present
        self.cursor["files_seen"] = True
        if out:
            self.last_event_at = time.time()
        return out

    # ----------------------------------------------------------------- alerts

    async def alert(self, f: SentryFinding, repeat: int = 0) -> None:
        sent = await self.tg.send(finding_text(f, self.link_base, repeat), finding_id=f.id)
        if sent is not None or not self.tg.configured:
            await asyncio.to_thread(self.store.mark_alerted, f.id)

    async def info(self, text: str) -> None:
        await self.tg.send(f"ℹ️ {text}")

    async def handle_updates(self, updates: list[dict[str, Any]]) -> None:
        for u in updates:
            cb = u.get("callback_query")
            if not cb:
                continue
            chat = str(((cb.get("message") or {}).get("chat") or {}).get("id", ""))
            data = str(cb.get("data") or "")
            if chat != self.tg.chat_id:
                await self.tg.answer(cb.get("id", ""), "Not from the sentry's chat.")
                continue
            if not data.startswith("ack:"):
                await self.tg.answer(cb.get("id", ""), "")
                continue
            try:
                fid = int(data[4:])
            except ValueError:
                continue
            who = (cb.get("from") or {}).get("username") or str((cb.get("from") or {}).get("id", ""))
            f = await asyncio.to_thread(self.store.acknowledge, fid, f"telegram:{who}")
            text = "Acknowledged" if f is not None and f.status == "acknowledged" else (
                f"Already {f.status.replace('_', ' ')}" if f is not None else "No such finding")
            await self.tg.answer(cb.get("id", ""), text)
            msg = cb.get("message") or {}
            await self.tg.mark_done(msg.get("chat", {}).get("id"), msg.get("message_id"), f"✓ {text}")

    # ----------------------------------------------------------------- health

    def healthy(self) -> bool:
        return bool(self.last_poll_ok) and time.time() - self.last_poll_ok < max(120.0, self.poll_every * 4)

    def heartbeat(self) -> dict[str, Any]:
        return {"at": _now().isoformat(), "version": VERSION, "enabled": bool(self.enabled),
                "telegram": {"configured": self.tg.configured, "ok": self.tg.ok,
                             "last_error": self.tg.last_error},
                "integrity": bool(self.store.key), "started_at": self.started_at.isoformat(),
                "report_dir": bool(self.report_dir and self.report_dir.is_dir())}

    def health(self) -> dict[str, Any]:
        return {"ok": self.healthy(), "enabled": bool(self.enabled),
                "last_poll_seconds_ago": round(time.time() - self.last_poll_ok, 1) if self.last_poll_ok else None,
                "poll_errors": self.poll_errors, "last_error": self.last_error if not self.healthy() else "",
                "telegram": {"configured": self.tg.configured, "ok": self.tg.ok},
                "integrity": bool(self.store.key)}

    def metrics(self) -> str:
        try:
            counts = self.store.counts()
        except Exception:
            counts = {"open": {}, "total": []}
        lines = [
            "# HELP sentry_up 1 while the sentry's last database read succeeded recently.",
            "# TYPE sentry_up gauge", f"sentry_up {1 if self.healthy() else 0}",
            "# TYPE sentry_enabled gauge", f"sentry_enabled {1 if self.enabled else 0}",
            "# HELP sentry_last_poll_timestamp_seconds When the sentry last read Agent HQ's records.",
            "# TYPE sentry_last_poll_timestamp_seconds gauge",
            f"sentry_last_poll_timestamp_seconds {self.last_poll_ok:.0f}",
            "# HELP sentry_last_event_timestamp_seconds When the sentry last saw a new record.",
            "# TYPE sentry_last_event_timestamp_seconds gauge",
            f"sentry_last_event_timestamp_seconds {self.last_event_at:.0f}",
            "# TYPE sentry_poll_errors_total counter", f"sentry_poll_errors_total {self.poll_errors}",
            "# TYPE sentry_alerts_sent_total counter", f"sentry_alerts_sent_total {self.tg.sent}",
            "# TYPE sentry_alerts_failed_total counter", f"sentry_alerts_failed_total {self.tg.failed}",
            "# TYPE sentry_telegram_ok gauge", f"sentry_telegram_ok {1 if self.tg.ok else 0}",
            "# HELP sentry_findings_open Open findings by severity.", "# TYPE sentry_findings_open gauge",
        ]
        for sev in R.SEVERITIES:
            lines.append(f'sentry_findings_open{{severity="{sev}"}} {int(counts["open"].get(sev, 0))}')
        lines += ["# HELP sentry_findings_total Findings kept, by rule and severity.",
                  "# TYPE sentry_findings_total gauge"]
        for rule, sev, n in counts["total"]:
            lines.append(f'sentry_findings_total{{rule="{rule}",severity="{sev}"}} {n}')
        return "\n".join(lines) + "\n"

    # ----------------------------------------------------------------- running

    async def run(self, stop: asyncio.Event) -> None:
        await self.start()
        buttons = asyncio.create_task(self._buttons(stop))
        try:
            while not stop.is_set():
                await self.poll_once()
                try:
                    await asyncio.wait_for(stop.wait(), timeout=self.poll_every)
                except asyncio.TimeoutError:
                    pass
        finally:
            buttons.cancel()
            await asyncio.gather(buttons, return_exceptions=True)
            await self.info("Sentry stopping (a deploy or restart?). You'll hear when it's back.")

    async def _buttons(self, stop: asyncio.Event) -> None:
        if not self.tg.configured:
            return
        while not stop.is_set():
            try:
                await self.handle_updates(await self.tg.updates(wait=25))
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.info("reading the bot's updates failed: %s", e)
                await asyncio.sleep(10)


async def serve_health(sentry: Sentry, host: str, port: int) -> asyncio.AbstractServer:
    """GET /healthz (200 or 503, JSON) and GET /metrics (Prometheus text). Nothing else."""

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            line = (await asyncio.wait_for(reader.readline(), 5)).decode("latin-1")
            while (await asyncio.wait_for(reader.readline(), 5)) not in (b"\r\n", b"\n", b""):
                pass
            parts = line.split()
            path = parts[1].split("?")[0] if len(parts) > 1 else ""
            if parts[:1] != ["GET"]:
                status, ctype, body = "405 Method Not Allowed", "text/plain", "GET only\n"
            elif path == "/healthz":
                h = sentry.health()
                status = "200 OK" if h["ok"] else "503 Service Unavailable"
                ctype, body = "application/json", json.dumps(h) + "\n"
            elif path == "/metrics":
                status, ctype = "200 OK", "text/plain; version=0.0.4"
                body = await asyncio.to_thread(sentry.metrics)
            else:
                status, ctype, body = "404 Not Found", "text/plain", "/healthz or /metrics\n"
            data = body.encode()
            writer.write(f"HTTP/1.1 {status}\r\nContent-Type: {ctype}\r\nContent-Length: {len(data)}\r\n"
                         "Connection: close\r\n\r\n".encode() + data)
            await writer.drain()
        except Exception:
            pass
        finally:
            writer.close()

    return await asyncio.start_server(handle, host, port)


def from_env() -> Sentry:
    url = _env("DB_URL")
    if not url:
        log.error("AHQ_SENTRY_DB_URL isn't set, so the sentry can't watch anything yet. Start it from "
                  "Reports -> Sentry, or see docs/sentry.md#running-it-yourself. It keeps running, "
                  "reporting 503 on /healthz.")
    key = _env("KEY")
    if not key:
        log.warning("AHQ_SENTRY_KEY isn't set: findings aren't signed, so changes to them can't be detected.")
    tg = Telegram(_env("TELEGRAM_TOKEN"), _env("TELEGRAM_CHAT"))
    if not tg.configured:
        log.warning("AHQ_SENTRY_TELEGRAM_TOKEN / AHQ_SENTRY_TELEGRAM_CHAT aren't set: findings are "
                    "kept but you won't be alerted.")
    return Sentry(Store(url, key), tg, poll=float(_env("POLL_SECONDS", "10")),
                  report_dir=_env("REPORT_DIR", "/var/log/agent-hq-sentry"),
                  link_base=_env("LINK", os.environ.get("AHQ_PUBLIC_URL", "")),
                  keep_days=int(_env("KEEP_DAYS", "180")))
