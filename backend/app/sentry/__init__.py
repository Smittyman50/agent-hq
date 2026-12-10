"""The sentry: an independent watcher that reports to you alone (docs/sentry.md).

It runs as its own process (`python -m app.sentry`): normally the `ahq-sentry` container
that Agent HQ starts and looks after once you start it on Reports → Sentry
(app/sentry/deploy.py). It reads Agent HQ's records with a read-only database role, applies
plain rules (app/sentry/rules.py), stores findings, and alerts you on a Telegram bot of its
own, not through Agent HQ's notification channels. It isn't an agent: no agent can see it, call
it, delegate to it or change it. It serves /healthz and /metrics so something outside Agent
HQ (Prometheus, Zabbix) can tell you when it goes quiet.
"""
