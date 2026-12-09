"""Mask secrets before tool calls are stored or exported (audit B8).

Tool arguments and results go to three places that outlive the run: the job's saved trace
(Job.meta and JobTrace, kept for evals), approval requests (ToolApproval.args, shown on the
card and sent to your notification channels), and Phoenix spans. An agent that signs in on
a desktop, reads a lab system's config or sets a workbench environment variable can put a
password or token in any of them. This module masks:

* values under secret-looking keys (password, passwd, secret, token, api_key, apikey,
  authorization, cookie, credential, private_key, session, client_secret, ...), at any
  depth of a dict or list, and inside JSON text;
* well-known token shapes anywhere in text: "Bearer ...", OpenAI/Anthropic keys (sk-...),
  GitHub tokens (ghp_..., github_pat_...), Slack tokens (xox?-...), AWS access key IDs,
  Agent HQ API tokens (ahq_...), and JSON Web Tokens.

It errs on the side of masking: a field named "token_count" is masked too. Set
AHQ_TRACE_REDACT=0 to turn it off (not recommended).
"""

from __future__ import annotations

import json
import os
import re
from typing import Any

MASK = "[redacted]"

# Parts of a key name (split on _ . - and camelCase) that mark a secret...
_SECRET_PARTS = {"password", "passwd", "passphrase", "pwd", "pass", "secret", "secrets", "token",
                 "tokens", "apikey", "authorization", "auth", "cookie", "cookies", "credential",
                 "credentials", "otp", "totp", "pin", "bearer", "session", "sessionid", "jwt"}
# ...and pairs of parts that do (api_key, private_key, access_key...).
_SECRET_PAIRS = {("api", "key"), ("private", "key"), ("access", "key"), ("signing", "key"),
                 ("secret", "key"), ("client", "secret"), ("refresh", "token"), ("access", "token")}
# Keys that look like secrets but aren't (token counts, the tracing session id...).
_NOT_SECRET = {"tokens", "max_tokens", "max_output_tokens", "input_tokens", "output_tokens",
               "total_tokens", "token_count", "session.id", "session_id_hint", "auth_via"}
_COUNTS = ("_tokens", "_count", "_limit", "_at", "_ttl", "_days", "_minutes", "_seconds")


# Token shapes that are secrets wherever they appear.
_TOKEN_SHAPES = [
    re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(r"\bsk-(ant-|proj-)?[A-Za-z0-9_-]{16,}"),
    re.compile(r"\b(ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bahq_[A-Za-z0-9_-]{16,}"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),
]

# "key": "value" pairs inside JSON text (also when that JSON is itself escaped in a string:
# \"password\": \"...\"), and key=value / key: value in plain text.
_JSON_PAIR = re.compile(
    r'(?P<q>\\*")(?P<key>[^"\\]{1,64})(?P=q)(?P<sep>\s*:\s*)(?P=q)(?P<val>(?:[^"\\]|\\.)*?)(?P=q)')
_KV_PAIR = re.compile(r"(?P<key>\b[A-Za-z][A-Za-z0-9_.-]{1,40})(?P<sep>\s*[=:]\s*)(?P<val>[^\s,;&\"'}]{4,})")


def enabled() -> bool:
    return os.environ.get("AHQ_TRACE_REDACT", "1").lower() not in ("0", "false", "no", "off")


def secret_key(key: Any) -> bool:
    if not isinstance(key, str) or not key:
        return False
    k = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", key.strip()).lower().replace("-", "_").replace(" ", "_")
    if k in _NOT_SECRET or k.endswith(_COUNTS):
        return False
    parts = [p for p in re.split(r"[_.]+", k) if p]
    if any(p in _SECRET_PARTS for p in parts):
        return not (parts and parts[-1] in ("count", "tokens", "limit"))
    return any((a, b) in _SECRET_PAIRS for a, b in zip(parts, parts[1:]))


def text(s: str) -> str:
    """Mask secrets in a piece of text (which may be JSON, or contain it)."""
    if not s or not enabled():
        return s
    for shape in _TOKEN_SHAPES:
        s = shape.sub(MASK, s)

    def json_pair(m: re.Match) -> str:
        if not secret_key(m["key"]) or m["val"] in ("", MASK):
            return m[0]
        q = m["q"]
        return f'{q}{m["key"]}{q}{m["sep"]}{q}{MASK}{q}'

    s = _JSON_PAIR.sub(json_pair, s)

    def kv_pair(m: re.Match) -> str:
        if not secret_key(m["key"]) or m["val"] == MASK:
            return m[0]
        return f'{m["key"]}{m["sep"]}{MASK}'

    return _KV_PAIR.sub(kv_pair, s)


def value(v: Any, _depth: int = 0) -> Any:
    """A copy of v with secrets masked: dict values under secret keys, and secrets in text."""
    if not enabled() or _depth > 40:
        return v
    if isinstance(v, dict):
        return {k: (MASK if secret_key(k) and val not in (None, "", MASK) else value(val, _depth + 1))
                for k, val in v.items()}
    if isinstance(v, (list, tuple)):
        return type(v)(value(x, _depth + 1) for x in v)
    if isinstance(v, str):
        return text(v)
    return v


def json_text(s: str) -> str:
    """Mask a string that is probably JSON: parse, mask by key, dump; else mask as text."""
    if not s or not enabled():
        return s
    try:
        parsed = json.loads(s)
    except (ValueError, TypeError):
        return text(s)
    if isinstance(parsed, (dict, list)):
        return json.dumps(value(parsed), ensure_ascii=False)
    return text(s)
