"""Run the sentry, or set it up.

    python -m app.sentry                 run it (the sentry service in docker-compose.yml)
    python -m app.sentry chats           the chats that have messaged its bot: find your chat ID
    python -m app.sentry test-alert      send a test message to AHQ_SENTRY_TELEGRAM_CHAT
    python -m app.sentry check           read the database once and print what it can see
"""

from __future__ import annotations

import asyncio
import json
import logging
import signal
import sys

from .service import from_env, serve_health, _env


async def _run() -> int:
    sentry = from_env()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # Windows
            pass
    port = int(_env("HTTP_PORT", "9810"))
    server = await serve_health(sentry, _env("HTTP_HOST", "0.0.0.0"), port)
    logging.getLogger("agent_hq.sentry").info("sentry watching; /healthz and /metrics on port %s", port)
    try:
        await sentry.run(stop)
    finally:
        server.close()
        await sentry.tg.close()
    return 0


async def _chats() -> int:
    from .telegram import Telegram

    tg = Telegram(_env("TELEGRAM_TOKEN"), "x")
    if not tg.token:
        print("Set AHQ_SENTRY_TELEGRAM_TOKEN to the sentry bot's token first.")
        return 2
    chats = await tg.chats()
    await tg.close()
    if not chats:
        print("No chats yet: send any message to the bot in Telegram, then run this again.")
        return 1
    for c in chats:
        print(f"{c['id']}\t{c['type']}\t{c['name']}")
    print("\nPut your chat's ID in AHQ_SENTRY_TELEGRAM_CHAT.")
    return 0


async def _test_alert() -> int:
    sentry = from_env()
    if not sentry.tg.configured:
        print("Set AHQ_SENTRY_TELEGRAM_TOKEN and AHQ_SENTRY_TELEGRAM_CHAT first.")
        return 2
    await sentry.info("Test message from the sentry: its alerts will arrive here.")
    await sentry.tg.close()
    print("sent" if sentry.tg.ok else f"not sent: {sentry.tg.last_error}")
    return 0 if sentry.tg.ok else 1


async def _check() -> int:
    sentry = from_env()
    try:
        sentry.store.ping()
        ids = sentry.store.max_ids()
        st = sentry.store.settings()
        print(json.dumps({"database": "ok", "last_tool_call": ids["tool"], "last_config_change": ids["change"],
                          "enabled": st.enabled, "settings_version": st.version,
                          "integrity_problems": sentry.store.check_integrity(),
                          "telegram": sentry.tg.configured,
                          "report_dir": str(sentry.report_dir) if sentry.report_dir else None}, indent=2))
        return 0
    except Exception as e:
        print(f"can't read the database: {e}")
        return 1
    finally:
        await sentry.tg.close()


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    args = sys.argv[1:] if argv is None else argv
    cmd = args[0] if args else "run"
    fn = {"run": _run, "chats": _chats, "test-alert": _test_alert, "check": _check}.get(cmd)
    if fn is None:
        print(__doc__)
        return 2
    return asyncio.run(fn())


if __name__ == "__main__":
    sys.exit(main())
